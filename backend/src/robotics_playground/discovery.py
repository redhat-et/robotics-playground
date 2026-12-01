"""The opt-in catalog for one approved, protected KServe root-path profile."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from robotics_playground.config import DNS_LABEL, DiscoveryConfig

_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_KSERVE = "serving.kserve.io"
_AUTH = "security.opendatahub.io/enable-auth"
_PROXY_PORT = 8443


class CatalogUnavailable(Exception):
    """Discovery cannot establish trustworthy inventory or access."""


class WorkspaceDenied(Exception):
    def __init__(self, status: int):
        self.status = status


@dataclass(frozen=True)
class Selection:
    handle: str
    name: str
    endpoint: str = field(repr=False)

    def summary(self) -> dict[str, str]:
        return {"id": self.handle, "name": self.name, "type": "robotics"}


def _digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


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
    # The controller injects the auth proxy and may inject storage environment variables.
    # Compare the executable fields of the approved predictor rather than pod defaults.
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
        and deployed.keys() - approved.keys() == {"kube-rbac-proxy"}
    )


def in_cluster_catalog(settings: DiscoveryConfig) -> PolicyCatalog:
    tls = ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT / "ca.crt"))
    api = httpx.AsyncClient(
        base_url="https://kubernetes.default.svc",
        verify=tls,
        timeout=5,
        trust_env=False,
    )
    return PolicyCatalog(settings, api, lambda: (_SERVICE_ACCOUNT / "token").read_text().strip())


class PolicyCatalog:
    def __init__(
        self, settings: DiscoveryConfig, api: httpx.AsyncClient, reader_token: Callable[[], str]
    ):
        self.settings = settings
        self._api = api
        self._reader_token = reader_token
        self._key = secrets.token_bytes(32)

    async def close(self) -> None:
        await self._api.aclose()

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

    async def list_ready(self, bearer: str) -> list[Selection]:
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
                        selections.append(target)
                cursor = page.get("metadata", {}).get("continue")
                if not cursor:
                    break
        return sorted(selections, key=lambda entry: (entry.name, entry.handle))

    async def resolve(self, bearer: str, handle: str) -> Selection | None:
        return next(
            (target for target in await self.list_ready(bearer) if target.handle == handle), None
        )

    async def _target(self, item: dict, namespace: str) -> Selection | None:
        meta, spec = item["metadata"], item["spec"]
        name, uid = meta["name"], meta["uid"]
        annotations = meta.get("annotations", {})
        if (
            meta.get("deletionTimestamp")
            or annotations.get("serving.kserve.io/deploymentMode")
            not in ("RawDeployment", "Standard")
            or annotations.get(_AUTH) != "true"
            or spec.keys() != {"predictor"}
        ):
            return None
        predictor = spec["predictor"]
        model = predictor.get("model", {})
        # Catalog-based HF deployments need verified pinning before they can be offered.
        if (model.get("storageUri") or "").startswith("hf://"):
            return None
        # Admission can materialize these defaults. Allow their exact values only.
        if predictor.get("automountServiceAccountToken", False) is not False:
            return None
        if model.get("name", "") != "":
            return None
        if predictor.keys() - {
            "model",
            "minReplicas",
            "maxReplicas",
            "scaleTarget",
            "scaleMetric",
            "automountServiceAccountToken",
        }:
            return None
        if model.keys() - {
            "runtime",
            "name",
            "modelFormat",
            "protocolVersion",
            "resources",
            "storage",
            "storageUri",
        }:
            return None
        runtime_name = model.get("runtime", "")
        if not re.fullmatch(DNS_LABEL, runtime_name):
            return None
        status = item.get("status", {})
        if not any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in status.get("conditions", [])
        ):
            return None
        runtime = await self._read(
            f"/apis/{_KSERVE}/v1alpha1/namespaces/{namespace}/servingruntimes/{runtime_name}"
        )
        profile = self.settings.profile
        if (
            not runtime
            or runtime["metadata"].get("deletionTimestamp")
            or runtime["metadata"].get("annotations", {}).get("opendatahub.io/template-name")
            != profile.template
            or _digest(runtime["spec"]) != profile.runtime_spec_sha256
        ):
            return None
        predictor_name = f"{name}-predictor"
        host = f"{predictor_name}.{namespace}.svc"
        try:
            address = urlsplit(status.get("address", {}).get("url", ""))
            port = address.port
        except ValueError:
            return None
        if (
            address.scheme != "https"
            or address.hostname not in (host, f"{host}.cluster.local")
            or port != _PROXY_PORT
            or address.username is not None
            or address.path not in ("", "/")
            or address.query
            or address.fragment
        ):
            return None
        workload = await self._read(
            f"/apis/apps/v1/namespaces/{namespace}/deployments/{predictor_name}"
        )
        service = await self._read(f"/api/v1/namespaces/{namespace}/services/{predictor_name}")
        if not (
            workload
            and service
            and _controlled_by(workload, name, uid)
            and _controlled_by(service, name, uid)
        ):
            return None
        pod = workload["spec"]["template"]
        replicas = workload["spec"].get("replicas", 1)
        progress = workload.get("status", {})
        selector = service["spec"].get("selector", {})
        if (
            not _matches_runtime(runtime["spec"], pod)
            or replicas < 1
            or progress.get("observedGeneration") != workload["metadata"].get("generation")
            or progress.get("updatedReplicas") != replicas
            or progress.get("availableReplicas") != replicas
            or progress.get("replicas") != replicas
            or service["spec"].get("type", "ClusterIP") != "ClusterIP"
            or not service["spec"].get("clusterIP")
            or service["spec"]["clusterIP"] == "None"
            or service["spec"].get("publishNotReadyAddresses") is True
            or not selector
            or selector != workload["spec"]["selector"].get("matchLabels")
            or not any(
                p.get("name") == "https"
                and p.get("port") == port
                and p.get("targetPort") == "https"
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
            }
        )
        handle = hmac.digest(self._key, identity.encode(), "sha256").hex()
        return Selection(
            handle, annotations.get("openshift.io/display-name") or name, f"wss://{host}:{port}/"
        )
