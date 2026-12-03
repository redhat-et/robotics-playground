import asyncio
import hashlib
import json
import time
from copy import deepcopy
from threading import Event
from unittest.mock import AsyncMock

import certifi
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from robotics_playground import main
from robotics_playground.config import PlaygroundConfig
from robotics_playground.discovery import PolicyCatalog
from robotics_playground.registry import RegistryLookup


def test_discovery_does_not_serve_catalog_or_viewer_to_anonymous_browser(monkeypatch):
    monkeypatch.setattr(
        main,
        "config",
        PlaygroundConfig.model_validate(
            {
                "discovery": {
                    "workspace_namespace": "workspace",
                    "workspace_deployment": "playground",
                    "origin": "https://playground.example.test",
                    "projects": ["team-models"],
                    "profile": {
                        "template": "openpi-root-v1",
                        "runtime_spec_sha256": "a" * 64,
                    },
                }
            }
        ),
    )
    monkeypatch.setenv("RERUN_VIEWER_URL", "https://viewer.example.test")
    browser = TestClient(main.app)
    assert browser.get("/api/models").status_code == 401
    assert browser.get("/api/config").json()["rerunViewerUrl"] == ""


@pytest.fixture
def trial(monkeypatch):
    runtime_spec = {"containers": [{"name": "kserve-container", "image": "approved-openpi"}]}
    profile_hash = hashlib.sha256(
        json.dumps(runtime_spec, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()
    monkeypatch.setattr(
        main,
        "config",
        PlaygroundConfig.model_validate(
            {
                "discovery": {
                    "workspace_namespace": "workspace",
                    "workspace_deployment": "playground",
                    "origin": "https://playground.example.test",
                    "projects": ["team-models"],
                    "profile": {"template": "openpi-root-v1", "runtime_spec_sha256": profile_hash},
                    "forwarded_token_header": "X-Forwarded-Access-Token",
                    "additional_profiles": [
                        {
                            "template": "lerobot-root-v1",
                            "runtime_spec_sha256": profile_hash,
                            "backend": "LeRobot",
                        }
                    ],
                    "registry": {
                        "url": "https://registry.example.test/model-registry",
                        "namespaces": {"my-registry": "registry-project"},
                    },
                    "predictor_ca_file": certifi.where(),
                },
                "policy": {
                    "embodiment": {
                        "joint_names": ["j1"],
                        "training_order": ["j1"],
                        "camera_mapping": {"wrist": "wrist_image"},
                    }
                },
            }
        ),
    )
    owner = {
        "apiVersion": "serving.kserve.io/v1beta1",
        "kind": "InferenceService",
        "controller": True,
        "name": "root-policy",
        "uid": "deployment-uid",
    }
    service = {
        "metadata": {"uid": "service-uid", "ownerReferences": [owner]},
        "spec": {
            "clusterIP": "192.0.2.15",
            "selector": {"app": "root-policy-predictor"},
            "ports": [{"name": "https", "port": 8443, "targetPort": "https"}],
        },
    }
    workload = {
        "metadata": {"generation": 3, "ownerReferences": [owner]},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "root-policy-predictor"}},
            "template": {
                "spec": {
                    "containers": [
                        *runtime_spec["containers"],
                        {"name": "kube-rbac-proxy", "image": "proxy"},
                    ]
                }
            },
        },
        "status": {
            "observedGeneration": 3,
            "replicas": 1,
            "updatedReplicas": 1,
            "availableReplicas": 1,
        },
    }
    model = {
        "metadata": {
            "name": "root-policy",
            "uid": "deployment-uid",
            "annotations": {
                "serving.kserve.io/deploymentMode": "RawDeployment",
                "security.opendatahub.io/enable-auth": "true",
                "openshift.io/display-name": "Approved root policy",
            },
        },
        "spec": {"predictor": {"model": {"runtime": "root-runtime"}}},
        "status": {
            "address": {"url": "https://root-policy-predictor.team-models.svc.cluster.local:8443"},
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    open_owner = {**owner, "name": "synthetic-open", "uid": "open-deployment-uid"}
    open_model = {
        "metadata": {
            "name": "synthetic-open",
            "uid": "open-deployment-uid",
            "annotations": {
                "serving.kserve.io/deploymentMode": "RawDeployment",
                "openshift.io/display-name": "Open synthetic policy",
            },
        },
        "spec": {"predictor": {"model": {"runtime": "root-runtime"}}},
        "status": {
            "address": {"url": "http://synthetic-open-predictor.team-models.svc.cluster.local"},
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    open_service = {
        "metadata": {"uid": "open-service-uid", "ownerReferences": [open_owner]},
        "spec": {
            "clusterIP": "192.0.2.16",
            "selector": {"app": "synthetic-open-predictor"},
            "ports": [{"name": "http", "port": 80, "targetPort": 8080}],
        },
    }
    open_workload = {
        "metadata": {"generation": 3, "ownerReferences": [open_owner]},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "synthetic-open-predictor"}},
            # No kube-rbac-proxy: unauthenticated deployments have no injected proxy.
            "template": {"spec": {"containers": [*runtime_spec["containers"]]}},
        },
        "status": {
            "observedGeneration": 3,
            "replicas": 1,
            "updatedReplicas": 1,
            "availableReplicas": 1,
        },
    }
    state = {
        "model": model,
        "workload": workload,
        "service": service,
        "bearers": [],
        "observations": [],
        "change_on_connect": False,
        "fail_next_inference": False,
        "extra_models": [],
        "include_open": False,
        "open_model": open_model,
        "open_workload": open_workload,
        "open_service": open_service,
        "registry_visible": True,
        "registry_model_id": "27",
    }
    observed = Event()

    def kube(request):
        path = request.url.path
        if path.endswith("/selfsubjectaccessreviews"):
            principal = request.headers["authorization"]
            rules = json.loads(request.content)["spec"]["resourceAttributes"]
            allowed = principal == "Bearer operator" or (
                principal == "Bearer teammate" and rules["namespace"] == "workspace"
            )
            return httpx.Response(201, json={"status": {"allowed": allowed}})
        assert request.headers["authorization"] == "Bearer reader"
        if path.endswith("/inferenceservices"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        model,
                        *([open_model] if state["include_open"] else []),
                        *state["extra_models"],
                    ]
                },
            )
        if state["include_open"] and path.endswith("/deployments/synthetic-open-predictor"):
            return httpx.Response(200, json=open_workload)
        if state["include_open"] and path.endswith("/services/synthetic-open-predictor"):
            return httpx.Response(200, json=open_service)
        runtime_path = (
            "/apis/serving.kserve.io/v1alpha1/namespaces/team-models/servingruntimes/root-runtime"
        )
        if path in (runtime_path, runtime_path.replace("root-runtime", "lerobot-runtime")):
            template = "openpi-root-v1" if path == runtime_path else "lerobot-root-v1"
            return httpx.Response(
                200,
                json={
                    "metadata": {
                        "uid": "runtime-uid",
                        "annotations": {"opendatahub.io/template-name": template},
                    },
                    "spec": runtime_spec,
                },
            )
        if path.endswith("/deployments/root-policy-predictor"):
            return httpx.Response(200, json=workload)
        if path.endswith("/services/root-policy-predictor"):
            return httpx.Response(200, json=service)
        if any(
            path.endswith(f"/deployments/{entry['metadata']['name']}-predictor")
            for entry in state["extra_models"]
        ):
            return httpx.Response(404)
        pytest.fail(f"Unexpected request: {path}")

    def registry(request):
        assert request.headers["authorization"] == "Bearer operator"
        assert request.url.host == "registry.example.test"
        assert request.url.params["namespace"] == "registry-project"
        if not state["registry_visible"]:
            return httpx.Response(403, json={"name": "Do not display"})
        prefix = "/model-registry/api/v1/model_registry/my-registry"
        if request.url.path == f"{prefix}/registered_models/27":
            return httpx.Response(200, json={"id": "27", "name": "Pi policy"})
        if request.url.path == f"{prefix}/model_versions/41":
            return httpx.Response(
                200,
                json={
                    "id": "41",
                    "registeredModelId": state["registry_model_id"],
                    "name": "2.0",
                },
            )
        pytest.fail(f"Unexpected Registry request: {request.url.path}")

    def catalog(settings):
        api = httpx.AsyncClient(
            base_url="https://kubernetes.example.test", transport=httpx.MockTransport(kube)
        )
        lookup = RegistryLookup(
            settings.registry, httpx.AsyncClient(transport=httpx.MockTransport(registry))
        )
        return PolicyCatalog(settings, api, lambda: "reader", lookup)

    class Predictor:
        def __init__(self, endpoint, bearer, tls):
            if endpoint.startswith("wss://"):
                assert endpoint == "wss://root-policy-predictor.team-models.svc:8443/"
                assert bearer == "Bearer operator"
                assert tls is not None
            else:
                assert endpoint == "ws://synthetic-open-predictor.team-models.svc/"
                assert bearer is None
                assert tls is None
            state["bearers"].append(bearer)

        async def connect(self):
            if state["change_on_connect"]:
                service["metadata"]["uid"] = "replacement-service-uid"

        async def infer(self, obs):
            if state["fail_next_inference"]:
                state["fail_next_inference"] = False
                raise TimeoutError
            state["observations"].append(obs)
            observed.set()
            return {"actions": np.zeros((1, 2))}

        async def close(self):
            pass

    monkeypatch.setattr(main, "in_cluster_catalog", catalog)
    monkeypatch.setattr(main, "ProtectedOpenPI", Predictor)
    with TestClient(main.app) as browser:
        yield browser, state, observed


def _headers(principal):
    return {"Authorization": f"Bearer {principal}", "Origin": "https://playground.example.test"}


@pytest.mark.parametrize("kserve_defaults", [False, True], ids=["omitted", "admitted"])
def test_only_authorized_operator_can_select_and_send_synthetic_observation(trial, kserve_defaults):
    browser, state, observed = trial
    if kserve_defaults:
        predictor = state["model"]["spec"]["predictor"]
        predictor["automountServiceAccountToken"] = False
        predictor["model"]["name"] = ""
    result = browser.get("/api/models", headers=_headers("operator"))
    assert result.headers["Cache-Control"] == "private, no-store"
    [policy] = result.json()["models"]
    handle = policy["id"]
    assert policy == {"id": handle, "name": "Approved root policy", "type": "robotics"}
    assert state["bearers"] == []

    assert browser.get("/api/models", headers=_headers("teammate")).json()["models"] == []
    with browser.websocket_connect("/ws/sessions/default", headers=_headers("teammate")) as ws:
        assert not ws.receive_json()["model_id"]
        ws.send_json({"type": "select_model", "model_id": handle})
        assert ws.receive_json()["policy_error"] == "policy_unavailable"
    assert state["bearers"] == []

    with browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")) as ws:
        assert not ws.receive_json()["model_id"]
        ws.send_json({"type": "select_model", "model_id": handle})
        assert ws.receive_json()["policy_status"] == "connected"
        ws.send_json({"type": "sim_control", "action": "play"})
        ws.send_json({"type": "instruction", "text": "synthetic trial"})
        assert observed.wait(3)
        assert state["observations"][0]["prompt"] == "synthetic trial"
        assert "wrist_image" in state["observations"][0]
        assert state["bearers"] == ["Bearer operator"]


def test_discovery_rejects_websocket_without_expected_origin(trial):
    browser, _, _ = trial
    with (
        pytest.raises(WebSocketDisconnect),
        browser.websocket_connect(
            "/ws/sessions/default", headers={"Authorization": "Bearer operator"}
        ),
    ):
        pass


def test_discovery_session_closes_bridge_if_start_fails(trial, monkeypatch):
    browser, _, _ = trial
    bridge = AsyncMock()
    bridge.start.side_effect = RuntimeError("bridge failed to start")
    monkeypatch.setattr(main, "create_bridge", lambda _: bridge)

    with (
        pytest.raises(RuntimeError, match="bridge failed to start"),
        browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")),
    ):
        pytest.fail("startup failure should prevent a session")

    bridge.close.assert_awaited_once()


def test_explicit_reselection_recovers_failed_inference(trial):
    browser, state, observed = trial
    [policy] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    select = {"type": "select_model", "model_id": policy["id"]}
    state["fail_next_inference"] = True
    with browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")) as ws:
        assert ws.receive_json()["model_id"] == ""
        ws.send_json(select)
        assert ws.receive_json()["policy_status"] == "connected"
        ws.send_json({"type": "sim_control", "action": "play"})
        ws.send_json({"type": "instruction", "text": "synthetic trial"})
        assert ws.receive_json()["type"] == "instruction_ack"
        assert ws.receive_json()["policy_status"] == "error"
        assert state["bearers"] == ["Bearer operator"]  # No automatic dial.

        ws.send_json(select)
        assert ws.receive_json()["policy_status"] == "connected"
        assert observed.wait(3)
        assert state["bearers"] == ["Bearer operator", "Bearer operator"]


def test_forwarded_proxy_header_authorizes_catalog_and_session(trial):
    browser, state, observed = trial
    forwarded = {
        "X-Forwarded-Access-Token": "operator",
        "Origin": "https://playground.example.test",
    }
    result = browser.get("/api/models", headers=forwarded)
    [policy] = result.json()["models"]
    assert policy["name"] == "Approved root policy"
    assert (
        browser.get(
            "/api/models",
            headers={
                "X-Forwarded-Access-Token": "teammate",
                "Origin": "https://playground.example.test",
            },
        ).json()["models"]
        == []
    )

    with browser.websocket_connect("/ws/sessions/default", headers=forwarded) as ws:
        assert ws.receive_json()["model_id"] == ""
        ws.send_json({"type": "select_model", "model_id": policy["id"]})
        assert ws.receive_json()["policy_status"] == "connected"
        ws.send_json({"type": "sim_control", "action": "play"})
        ws.send_json({"type": "instruction", "text": "forwarded trial"})
        assert observed.wait(3)
    assert state["bearers"] == ["Bearer operator"]


def test_unauthenticated_model_is_listed_and_dialed_without_credentials(trial):
    browser, state, observed = trial
    state["include_open"] = True
    entries = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    by_name = {entry["name"]: entry for entry in entries}
    assert set(by_name) == {"Approved root policy", "Open synthetic policy"}

    with browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")) as ws:
        assert ws.receive_json()["model_id"] == ""
        ws.send_json({"type": "select_model", "model_id": by_name["Open synthetic policy"]["id"]})
        assert ws.receive_json()["policy_status"] == "connected"
        ws.send_json({"type": "sim_control", "action": "play"})
        ws.send_json({"type": "instruction", "text": "open trial"})
        assert observed.wait(3)
        assert state["observations"][-1]["prompt"] == "open trial"
    assert state["bearers"][-1] is None


@pytest.mark.parametrize(
    ("include_key", "url"),
    [
        pytest.param(
            True,
            "https://synthetic-open-predictor.team-models.svc.cluster.local:8443",
            id="open-model-with-https-address",
        ),
        pytest.param(
            False,
            "http://root-policy-predictor.team-models.svc.cluster.local",
            id="protected-model-with-http-address",
        ),
    ],
)
def test_models_with_mismatched_auth_shapes_are_hidden(trial, include_key, url):
    browser, state, _ = trial
    state["include_open"] = True
    if include_key:
        state["open_model"]["status"]["address"]["url"] = url
    else:
        state["model"]["status"]["address"]["url"] = url
    names = {
        entry["name"]
        for entry in browser.get("/api/models", headers=_headers("operator")).json()["models"]
    }
    if include_key:
        assert names == {"Approved root policy"}
    else:
        assert names == {"Open synthetic policy"}


def test_catalog_revalidates_target_before_sending_observations(trial):
    browser, state, _ = trial
    [policy] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    state["change_on_connect"] = True
    with browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")) as ws:
        assert ws.receive_json()["model_id"] == ""
        ws.send_json({"type": "sim_control", "action": "play"})
        ws.send_json({"type": "instruction", "text": "must not be forwarded"})
        assert ws.receive_json()["type"] == "instruction_ack"
        ws.send_json({"type": "select_model", "model_id": policy["id"]})
        status = ws.receive_json()
        assert status["model_id"] == ""
        assert status["policy_error"] == "policy_unavailable"
    assert state["bearers"] == ["Bearer operator"]
    assert state["observations"] == []


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        pytest.param("predictor", "automountServiceAccountToken", True, id="token-enabled"),
        pytest.param("predictor", "automountServiceAccountToken", 0, id="not-a-bool"),
        pytest.param("predictor", "automountServiceAccountToken", None, id="token-null"),
        pytest.param("model", "name", "custom-name", id="nonempty-name"),
        pytest.param("model", "name", None, id="name-null"),
    ],
)
def test_catalog_rejects_nondefault_kserve_values(trial, section, field, value):
    browser, state, _ = trial
    [policy] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    predictor = state["model"]["spec"]["predictor"]
    target = predictor if section == "predictor" else predictor["model"]
    target[field] = value

    [entry] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    assert entry["availability"] == "incompatible"
    with browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")) as ws:
        assert ws.receive_json()["model_id"] == ""
        ws.send_json({"type": "select_model", "model_id": policy["id"]})
        assert ws.receive_json()["policy_error"] == "policy_unavailable"
    assert state["bearers"] == []


@pytest.mark.parametrize(
    "change", ["empty-rollout", "external-address", "unowned-service", "unapproved-container"]
)
def test_catalog_excludes_targets_that_are_not_ready_and_trusted(trial, change):
    browser, state, _ = trial
    if change == "empty-rollout":
        state["workload"]["spec"]["replicas"] = 0
    elif change == "external-address":
        state["model"]["status"]["address"]["url"] = "https://elsewhere.example.test:8443/"
    elif change == "unowned-service":
        state["service"]["metadata"]["ownerReferences"] = []
    else:
        state["workload"]["spec"]["template"]["spec"]["containers"][0] = {
            "name": "kserve-container",
            "image": "different-image",
        }
    entries = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    if change in {"empty-rollout", "unapproved-container"}:
        [entry] = entries
        expected = "scaled_to_zero" if change == "empty-rollout" else "incompatible"
        assert entry["availability"] == expected
        with browser.websocket_connect("/ws/sessions/default", headers=_headers("operator")) as ws:
            assert ws.receive_json()["model_id"] == ""
            ws.send_json({"type": "select_model", "model_id": entry["id"]})
            assert ws.receive_json()["policy_error"] == "policy_unavailable"
    else:
        assert entries == []
    assert state["bearers"] == []


def test_catalog_lists_an_approved_starting_policy_without_contacting_predictor(trial):
    browser, state, _ = trial
    state["model"]["status"] = {}
    [entry] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    assert entry["availability"] == "starting"
    assert state["bearers"] == []


def test_registry_enrichment_shares_one_deadline_and_keeps_completed_labels(trial, monkeypatch):
    browser, state, _ = trial
    model = state["model"]
    model["metadata"]["labels"] = {
        "modelregistry.opendatahub.io/name": "my-registry",
        "modelregistry.opendatahub.io/registered-model-id": "27",
        "modelregistry.opendatahub.io/model-version-id": "41",
    }
    for name in ("slow-a", "slow-b"):
        slow = deepcopy(model)
        slow["metadata"].update(name=name, uid=name)
        slow["metadata"]["labels"]["modelregistry.opendatahub.io/model-version-id"] = "42"
        state["extra_models"].append(slow)

    async def slow_label(self, labels, bearer):
        assert bearer == "Bearer operator"
        if labels["modelregistry.opendatahub.io/model-version-id"] == "41":
            return "Fast · 1.0"
        await asyncio.sleep(5)
        return "Slow · 2.0"

    monkeypatch.setattr(RegistryLookup, "label", slow_label)
    monkeypatch.setattr("robotics_playground.discovery._ENRICHMENT_BUDGET", 0.3)
    started = time.monotonic()
    entries = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    assert time.monotonic() - started < 3
    assert {e["name"] for e in entries} == {
        "Fast · 1.0",
        "Approved root policy · slow-a",
        "Approved root policy · slow-b",
    }


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        (
            "https://bucket.s3.us-east-1.amazonaws.com/model.zip?versionId=abc123",
            " · S3 version abc123",
        ),
        ("https://bucket.s3.us-east-1.amazonaws.com/model.zip?versionId=null", ""),
        ("s3://bucket/model.zip?versionId=abc123", ""),
        ("https://example.test/model.zip?versionId=abc123", ""),
    ],
)
def test_catalog_only_shows_supported_immutable_object_versions(trial, location, expected):
    browser, state, _ = trial
    state["model"]["spec"]["predictor"]["model"]["storageUri"] = location
    [entry] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    assert entry["name"] == f"Approved root policy{expected}"


def test_catalog_shows_authorized_registry_versions_and_only_disambiguates_duplicates(trial):
    browser, state, _ = trial
    model = state["model"]
    model["metadata"]["labels"] = {
        "modelregistry.opendatahub.io/name": "my-registry",
        "modelregistry.opendatahub.io/registered-model-id": "27",
        "modelregistry.opendatahub.io/model-version-id": "41",
    }
    digest = "sha256:" + "a" * 64
    model["spec"]["predictor"]["model"]["storageUri"] = f"oci://quay.io/team/weights@{digest}"
    label = f"Pi policy · 2.0 · {digest}"
    [entry] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    assert entry["name"] == label

    for name, runtime in (("root-other", "root-runtime"), ("lerobot-test", "lerobot-runtime")):
        other = deepcopy(model)
        other["metadata"].update(name=name, uid=name)
        other["spec"]["predictor"]["model"]["runtime"] = runtime
        state["extra_models"].append(other)
    entries = browser.get("/api/models", headers=_headers("operator")).json()["models"]
    assert len({e["id"] for e in entries}) == 3
    assert {e["name"] for e in entries} == {
        f"{label} · OpenPI · root-policy",
        f"{label} · OpenPI · root-other",
        f"{label} · LeRobot",
    }
    assert browser.get("/api/models", headers=_headers("teammate")).json()["models"] == []

    state["extra_models"].clear()
    for visible, model_id in ((False, "27"), (True, "another-model")):
        state.update(registry_visible=visible, registry_model_id=model_id)
        [entry] = browser.get("/api/models", headers=_headers("operator")).json()["models"]
        assert entry["name"] == f"Approved root policy · {digest}"
        assert "quay.io" not in json.dumps(entry)
