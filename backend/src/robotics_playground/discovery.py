"""The opt-in catalog for one approved, protected KServe root-path profile."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import ssl
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from robotics_playground.config import DNS_LABEL, DiscoveryConfig, RootPolicyProfile
from robotics_playground.registry import LABEL_PREFIX, RegistryLookup, registry_lookup

_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_KSERVE = "serving.kserve.io"
_AUTH = "security.opendatahub.io/enable-auth"
_PROXY_PORT = 8443
# One shared budget for Registry name lookups per inventory request, and how many
# may run at once. Unfinished lookups fall back to deployment display names.
_ENRICHMENT_BUDGET = 2.0
_ENRICHMENT_CONCURRENCY = 4


class CatalogUnavailable(Exception):
    """Discovery cannot establish trustworthy inventory or access."""


class WorkspaceDenied(Exception):
    def __init__(self, status: int):
        self.status = status


@dataclass(frozen=True)
class Selection:
    handle: str
    name: str
    endpoint: str = field(default="", repr=False)
    availability: str = "ready"
    deployment: str = ""
    namespace: str = ""
    profile: RootPolicyProfile | None = field(default=None, repr=False)
    labels: dict = field(default_factory=dict, repr=False)
    artifact: str | None = None
    authenticated: bool = True

    def summary(self) -> dict[str, str]:
        summary = {"id": self.handle, "name": self.name, "type": "robotics"}
        if not self.endpoint:
            summary["availability"] = self.availability
        return summary


def _digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _display_label(registry_label: str | None, entry: Selection) -> str:
    name = registry_label or entry.name
    return f"{name} · {entry.artifact}" if entry.artifact else name


def _distinguish(entries: list[Selection]) -> list[Selection]:
    backends: dict[str, set[str]] = {}
    for entry in entries:
        if entry.profile:
            backends.setdefault(entry.name, set()).add(entry.profile.backend)
    result = [
        replace(e, name=f"{e.name} · {e.profile.backend}")
        if e.profile and len(backends[e.name]) > 1
        else e
        for e in entries
    ]
    names = Counter(e.name for e in result)
    result = [
        replace(e, name=f"{e.name} · {e.deployment}") if names[e.name] > 1 else e for e in result
    ]
    names = Counter(e.name for e in result)
    return [
        replace(e, name=f"{e.name} ({e.namespace})") if names[e.name] > 1 else e for e in result
    ]


def _artifact_label(uri: str) -> str | None:
    digest = re.fullmatch(r"oci://[^\s?#]+@(sha256:[0-9a-f]{64})", uri)
    if digest:
        return digest[1]
    try:
        location = urlsplit(uri)
    except ValueError:
        return None
    # KServe's HTTP initializer fetches the whole URL. Don't parse version-like
    # parameters from s3:// paths, which the S3 initializer interprets differently.
    if (
        location.scheme == "https"
        and re.fullmatch(
            r"(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com", location.hostname or ""
        )
        and location.path not in ("", "/")
    ):
        versions = parse_qs(location.query, keep_blank_values=True).get("versionId", [])
        if (
            len(versions) == 1
            and versions[0] != "null"
            and re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,1024}", versions[0])
        ):
            return f"S3 version {versions[0]}"
    return None


def _controlled_by(resource: dict, isvc_name: str, uid: str) -> bool:
    meta = resource["metadata"]
    return not meta.get("deletionTimestamp") and any(
        ref.get("controller") is True
        and ref.get("apiVersion") == f"{_KSERVE}/v1beta1"
        and ref.get("kind") == "InferenceService"
        and ref.get("name") == isvc_name
        and ref.get("uid") == uid
        for ref in meta.get("ownerReferences", [])
    )


def _matches_runtime(runtime_spec: dict, template: dict) -> bool:
    approved = {c["name"]: c for c in runtime_spec.get("containers", [])}
    deployed = {c["name"]: c for c in template["spec"].get("containers", [])}
    # The controller injects the auth proxy for protected deployments and may inject
    # storage environment variables. Compare the executable fields of the approved
    # predictor rather than pod defaults; the proxy may or may not be present.
    return (
        bool(approved)
        and all(
            name in deployed
            and all(
                container.get(key) == deployed[name].get(key)
                for key in ("image", "command", "args")
            )
            for name, container in approved.items()
        )
        and deployed.keys() - approved.keys() <= {"kube-rbac-proxy"}
    )


def in_cluster_catalog(settings: DiscoveryConfig) -> PolicyCatalog:
    tls = ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT / "ca.crt"))
    registry = registry_lookup(settings.registry) if settings.registry else None
    api = httpx.AsyncClient(
        base_url="https://kubernetes.default.svc",
        verify=tls,
        timeout=5,
        trust_env=False,
    )
    return PolicyCatalog(
        settings, api, lambda: (_SERVICE_ACCOUNT / "token").read_text().strip(), registry
    )


class PolicyCatalog:
    def __init__(
        self,
        settings: DiscoveryConfig,
        api: httpx.AsyncClient,
        reader_token: Callable[[], str],
        registry: RegistryLookup | None = None,
    ):
        self.settings = settings
        self._api = api
        self._reader_token = reader_token
        self._registry = registry
        self._profiles = {p.template: p for p in (settings.profile, *settings.additional_profiles)}
        self._key = secrets.token_bytes(32)

    async def close(self) -> None:
        await self._api.aclose()
        if self._registry is not None:
            await self._registry.close()

    async def _request(self, method: str, path: str, bearer: str, **kwargs) -> httpx.Response:
        try:
            return await self._api.request(
                method, path, headers={"Authorization": bearer}, follow_redirects=False, **kwargs
            )
        except (httpx.HTTPError, OSError):
            raise CatalogUnavailable from None

    async def _allowed(self, bearer: str, **attributes: str) -> bool:
        result = await self._request(
            "POST",
            "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
            bearer,
            json={
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SelfSubjectAccessReview",
                "spec": {"resourceAttributes": attributes},
            },
        )
        if result.status_code in (401, 403):
            raise WorkspaceDenied(result.status_code)
        if result.status_code != 201:
            raise CatalogUnavailable
        return result.json().get("status", {}).get("allowed") is True

    async def authorize_workspace(self, bearer: str | None) -> str:
        if not bearer or not re.fullmatch(r"Bearer [A-Za-z0-9._~+/-]+=*", bearer, re.IGNORECASE):
            raise WorkspaceDenied(401)
        if not await self._allowed(
            bearer,
            group="apps",
            resource="deployments",
            verb="get",
            namespace=self.settings.workspace_namespace,
            name=self.settings.workspace_deployment,
        ):
            raise WorkspaceDenied(403)
        return bearer

    async def _read(self, path: str, **kwargs) -> dict | None:
        try:
            token = self._reader_token()
        except OSError:
            raise CatalogUnavailable from None
        result = await self._request("GET", path, f"Bearer {token}", **kwargs)
        if result.status_code == 404:
            return None
        if result.status_code != 200:
            raise CatalogUnavailable
        return result.json()

    async def list_policies(self, bearer: str) -> list[Selection]:
        entries = await self._enrich(await self._inventory(bearer), bearer)
        return sorted(_distinguish(entries), key=lambda entry: (entry.name, entry.handle))

    async def _enrich(self, entries: list[Selection], bearer: str) -> list[Selection]:
        labeled = (
            [e for e in entries if any(k.startswith(LABEL_PREFIX) for k in e.labels)]
            if self._registry is not None
            else []
        )
        by_handle: dict[str, str] = {}
        if labeled:
            deadline = time.monotonic() + _ENRICHMENT_BUDGET
            semaphore = asyncio.Semaphore(_ENRICHMENT_CONCURRENCY)

            async def lookup(entry: Selection) -> str | None:
                async with semaphore:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    try:
                        return await asyncio.wait_for(
                            self._registry.label(entry.labels, bearer), timeout=remaining
                        )
                    except TimeoutError:
                        return None

            results = await asyncio.gather(*(lookup(entry) for entry in labeled))
            by_handle = {
                entry.handle: label
                for entry, label in zip(labeled, results, strict=True)
                if label is not None
            }
        return [replace(e, name=_display_label(by_handle.get(e.handle), e)) for e in entries]

    async def _inventory(self, bearer: str) -> list[Selection]:
        selections = []
        for namespace in self.settings.projects:
            if not await self._allowed(
                bearer,
                group=_KSERVE,
                resource="inferenceservices",
                verb="list",
                namespace=namespace,
            ):
                continue
            path = f"/apis/{_KSERVE}/v1beta1/namespaces/{namespace}/inferenceservices"
            cursor = ""
            while True:
                page = await self._read(path, params={"limit": 100, "continue": cursor})
                if page is None:
                    raise CatalogUnavailable
                for item in page["items"]:
                    name = item["metadata"]["name"]
                    if not re.fullmatch(DNS_LABEL, name) or not await self._allowed(
                        bearer,
                        group=_KSERVE,
                        resource="inferenceservices",
                        verb="get",
                        namespace=namespace,
                        name=name,
                    ):
                        continue
                    target = await self._target(item, namespace)
                    if target is not None:
                        uri = item["spec"]["predictor"]["model"].get("storageUri") or ""
                        target = replace(
                            target,
                            labels=item["metadata"].get("labels", {}),
                            artifact=_artifact_label(uri),
                        )
                        selections.append(target)
                cursor = page.get("metadata", {}).get("continue")
                if not cursor:
                    break
        return selections

    async def resolve(self, bearer: str, handle: str) -> Selection | None:
        return next(
            (
                target
                for target in await self._inventory(bearer)
                if target.endpoint and target.handle == handle
            ),
            None,
        )

    async def _target(self, item: dict, namespace: str) -> Selection | None:
        meta, spec = item["metadata"], item["spec"]
        name, uid = meta["name"], meta["uid"]
        annotations = meta.get("annotations", {})
        # The deployer states the model's exposure: token-authenticated (kube-rbac-proxy,
        # HTTPS on the proxy port, dialed with the operator's bearer) or plain
        # cluster-local HTTP, dialed without credentials.
        authenticated = annotations.get(_AUTH) == "true"
        if (
            meta.get("deletionTimestamp")
            or annotations.get("serving.kserve.io/deploymentMode")
            not in ("RawDeployment", "Standard")
            or spec.keys() != {"predictor"}
        ):
            return None
        predictor = spec["predictor"]
        model = predictor.get("model", {})
        runtime_name = model.get("runtime", "")
        if not re.fullmatch(DNS_LABEL, runtime_name):
            return None
        runtime = await self._read(
            f"/apis/{_KSERVE}/v1alpha1/namespaces/{namespace}/servingruntimes/{runtime_name}"
        )
        if not runtime or runtime["metadata"].get("deletionTimestamp"):
            return None
        marker = runtime["metadata"].get("annotations", {}).get("opendatahub.io/template-name")
        profile = self._profiles.get(marker)
        if profile is None:
            return None
        display = annotations.get("openshift.io/display-name") or name
        pending_handle = hmac.digest(self._key, f"disabled:{namespace}:{uid}".encode(), "sha256")
        starting = Selection(
            pending_handle.hex(),
            display,
            availability="starting",
            deployment=name,
            namespace=namespace,
            profile=profile,
        )
        incompatible = replace(starting, availability="incompatible")
        # HF deployments remain disabled until their effective pin can be verified (#161).
        if (model.get("storageUri") or "").startswith("hf://"):
            return replace(starting, availability="revision_unknown")
        if _digest(runtime["spec"]) != profile.runtime_spec_sha256:
            return incompatible
        # Admission can materialize these defaults. Allow their exact values only.
        if predictor.get("automountServiceAccountToken", False) is not False:
            return incompatible
        if model.get("name", "") != "":
            return incompatible
        if predictor.keys() - {
            "model",
            "minReplicas",
            "maxReplicas",
            "scaleTarget",
            "scaleMetric",
            "automountServiceAccountToken",
        }:
            return incompatible
        if model.keys() - {
            "runtime",
            "name",
            "modelFormat",
            "protocolVersion",
            "resources",
            "storage",
            "storageUri",
        }:
            return incompatible
        status = item.get("status", {})
        predictor_name = f"{name}-predictor"
        workload = await self._read(
            f"/apis/apps/v1/namespaces/{namespace}/deployments/{predictor_name}"
        )
        if workload is None:
            return starting
        if not _controlled_by(workload, name, uid):
            return None
        pod = workload["spec"]["template"]
        replicas = workload["spec"].get("replicas", 1)
        if not _matches_runtime(runtime["spec"], pod):
            return incompatible
        if replicas == 0:
            return replace(starting, availability="scaled_to_zero")
        if not any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in status.get("conditions", [])
        ):
            return starting
        host = f"{predictor_name}.{namespace}.svc"
        if not status.get("address", {}).get("url"):
            return starting
        try:
            address = urlsplit(status.get("address", {}).get("url", ""))
            port = address.port
        except ValueError:
            return None
        if (
            address.hostname not in (host, f"{host}.cluster.local")
            or address.username is not None
            or address.path not in ("", "/")
            or address.query
            or address.fragment
        ):
            return None
        if authenticated:
            if address.scheme != "https" or port != _PROXY_PORT:
                return None
        elif address.scheme != "http" or port not in (None, 80):
            return None
        service = await self._read(f"/api/v1/namespaces/{namespace}/services/{predictor_name}")
        if not service:
            return starting
        if not _controlled_by(service, name, uid):
            return None
        progress = workload.get("status", {})
        selector = service["spec"].get("selector", {})
        service_port = (
            {"name": "https", "port": _PROXY_PORT}
            if authenticated
            else {
                "name": "http",
                "port": 80,
            }
        )
        if (
            replicas < 1
            or progress.get("observedGeneration") != workload["metadata"].get("generation")
            or progress.get("updatedReplicas") != replicas
            or progress.get("availableReplicas") != replicas
            or progress.get("replicas") != replicas
        ):
            return starting
        if (
            service["spec"].get("type", "ClusterIP") != "ClusterIP"
            or not service["spec"].get("clusterIP")
            or service["spec"]["clusterIP"] == "None"
            or service["spec"].get("publishNotReadyAddresses") is True
            or not selector
            or selector != workload["spec"]["selector"].get("matchLabels")
            or not any(
                p.get("name") == service_port["name"] and p.get("port") == service_port["port"]
                for p in service["spec"].get("ports", [])
            )
        ):
            return None
        identity = _digest(
            {
                "namespace": namespace,
                "uid": uid,
                "spec": spec,
                "runtime": runtime["metadata"]["uid"],
                "pod": pod,
                "service": service["metadata"]["uid"],
                "port": port,
                "authenticated": authenticated,
            }
        )
        handle = hmac.digest(self._key, identity.encode(), "sha256").hex()
        path = "/v1/realtime/robot/openpi" if profile.backend == "vLLM-Omni" else "/"
        endpoint = f"wss://{host}:{_PROXY_PORT}{path}" if authenticated else f"ws://{host}{path}"
        return replace(
            starting,
            handle=handle,
            endpoint=endpoint,
            availability="ready",
            authenticated=authenticated,
        )
