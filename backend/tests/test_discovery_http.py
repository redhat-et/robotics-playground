import hashlib
import json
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
    state = {
        "model": model,
        "workload": workload,
        "service": service,
        "bearers": [],
        "observations": [],
        "change_on_connect": False,
        "fail_next_inference": False,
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
            return httpx.Response(200, json={"items": [model]})
        runtime_path = (
            "/apis/serving.kserve.io/v1alpha1/namespaces/team-models/servingruntimes/root-runtime"
        )
        if path == runtime_path:
            return httpx.Response(
                200,
                json={
                    "metadata": {
                        "uid": "runtime-uid",
                        "annotations": {"opendatahub.io/template-name": "openpi-root-v1"},
                    },
                    "spec": runtime_spec,
                },
            )
        if path.endswith("/deployments/root-policy-predictor"):
            return httpx.Response(200, json=workload)
        if path.endswith("/services/root-policy-predictor"):
            return httpx.Response(200, json=service)
        pytest.fail(f"Unexpected request: {path}")

    def catalog(settings):
        api = httpx.AsyncClient(
            base_url="https://kubernetes.example.test", transport=httpx.MockTransport(kube)
        )
        return PolicyCatalog(settings, api, lambda: "reader")

    class Predictor:
        def __init__(self, endpoint, bearer, tls):
            assert endpoint == "wss://root-policy-predictor.team-models.svc:8443/"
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

    assert browser.get("/api/models", headers=_headers("teammate")).json() == {"models": []}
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

    assert browser.get("/api/models", headers=_headers("operator")).json() == {"models": []}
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
    assert browser.get("/api/models", headers=_headers("operator")).json() == {"models": []}
    assert state["bearers"] == []
