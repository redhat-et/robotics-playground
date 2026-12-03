from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import json
import logging
import os
import ssl
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect

from robotics_playground.bridges import create_bridge
from robotics_playground.config import load_config
from robotics_playground.discovery import CatalogUnavailable, WorkspaceDenied, in_cluster_catalog
from robotics_playground.policy.protected_openpi import ProtectedOpenPI
from robotics_playground.rerun_logger import RerunLogger
from robotics_playground.session import Session

config = load_config()
logging.basicConfig(level=getattr(logging, config.server.log_level.upper(), logging.INFO))
logger = logging.getLogger(__name__)
faulthandler.enable()


class _SimState:
    """Tracks sim physics state based on commands sent."""

    def __init__(self):
        self.state = "idle"

    def on_command(self, action: str) -> None:
        if action == "play":
            self.state = "running"
        elif action == "pause":
            self.state = "paused"
        elif action in ("stop", "reset"):
            self.state = "idle"


class _ObservationStreamer:
    """Manages always-on observation streaming to Rerun."""

    def __init__(self, bridge, rerun_logger: RerunLogger):
        self.bridge = bridge
        self.rerun_logger = rerun_logger
        self.obs_step = 0
        self.logging_active = False

    def _log_obs(self, obs):
        wallclock_time = time.monotonic()
        self.rerun_logger.log_observation(obs, self.obs_step, wallclock_time=wallclock_time)
        self.obs_step += 1

    def reset(self):
        """Reset the observation step counter and wallclock time."""
        self.obs_step = 0
        self.rerun_logger.clear()

    async def run(self, stop_event: asyncio.Event):
        """Run the observation streaming loop."""
        try:
            while not stop_event.is_set():
                bridge_ok = self.bridge.bridge_status == "connected"

                if bridge_ok and not self.logging_active:
                    self.bridge.add_observation_listener(self._log_obs)
                    self.logging_active = True
                    logger.info("Observation streaming started")
                elif not bridge_ok and self.logging_active:
                    self.bridge.remove_observation_listener(self._log_obs)
                    self.logging_active = False
                    logger.info("Observation streaming paused (bridge disconnected)")

                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass
        finally:
            if self.logging_active:
                self.bridge.remove_observation_listener(self._log_obs)


async def _heartbeat(bridge, session: Session, stop_event: asyncio.Event):
    while not stop_event.is_set():
        try:
            await asyncio.sleep(60)
            logger.info(
                "Heartbeat: event_loop=alive, threads=%d, sim=%s, bridge=%s, policy=%s",
                threading.active_count(),
                session.sim_state,
                bridge.bridge_status,
                session.policy_status,
            )
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Heartbeat error")


def _extract_origin(url: str) -> str:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        return ""
    origin = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        origin += f":{parsed.port}"
    return origin


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    if config.discovery is not None:
        if config.bridge.type != "mock":
            raise RuntimeError(
                "The discovery trial requires a synthetic simulator (bridge.type: mock)"
            )
        catalog = in_cluster_catalog(config.discovery)
        try:
            app.state.catalog = catalog
            app.state.predictor_tls = ssl.create_default_context(
                cafile=config.discovery.predictor_ca_file
            )
            app.state.run_lock = asyncio.Lock()
            yield
        finally:
            await catalog.close()
        return

    rerun_viewer_url = os.environ.get("RERUN_VIEWER_URL", "")
    cors_origin = _extract_origin(rerun_viewer_url) if rerun_viewer_url else ""
    cors_origins = [cors_origin] if cors_origin else None
    rerun_logger = RerunLogger(
        port=config.rerun.grpc_port,
        camera_names=list(config.ros2.cameras.keys()) or None,
        cors_allow_origin=cors_origins,
        recording_dir=config.rerun.recording_dir,
    )
    async with AsyncExitStack() as resources:
        resources.callback(rerun_logger.shutdown)
        rerun_logger.start()
        bridge = create_bridge(config)
        resources.push_async_callback(bridge.close)
        await bridge.start()
        logger.info("Bridge started: %s", bridge.bridge_status)

        sim_state = _SimState()
        session = Session(
            bridge=bridge,
            policy_config=config.policy,
            rerun_logger=rerun_logger,
        )
        resources.push_async_callback(session.shutdown)
        await session.start_loop()

        stop_event = asyncio.Event()
        obs_streamer = _ObservationStreamer(bridge, rerun_logger)
        obs_task = asyncio.create_task(obs_streamer.run(stop_event))
        heartbeat_task = asyncio.create_task(_heartbeat(bridge, session, stop_event))

        app.state.bridge = bridge
        app.state.rerun_logger = rerun_logger
        app.state.session = session
        app.state.sim_state = sim_state
        app.state.obs_streamer = obs_streamer
        try:
            yield
        finally:
            stop_event.set()
            obs_task.cancel()
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await obs_task
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task


app = FastAPI(title="Robotics Playground", lifespan=lifespan)


@app.get("/api/health")
def health():
    bridge = getattr(app.state, "bridge", None)
    bridge_status = bridge.bridge_status if bridge else "unknown"
    if bridge and bridge_status != "connected":
        return {"status": "degraded", "bridge": bridge_status}
    return {"status": "ok"}


@app.get("/api/config")
def get_config():
    if config.discovery is not None:
        # Keep the browser on the authenticated same-origin route. Rerun isn't served in the trial.
        return dict.fromkeys(("wsUrl", "rerunViewerUrl", "rerunGrpcUrl", "rerunAssetsUrl"), "")
    return {
        "wsUrl": os.environ.get("WS_EXTERNAL_URL", ""),
        "rerunViewerUrl": os.environ.get("RERUN_VIEWER_URL", ""),
        "rerunGrpcUrl": os.environ.get("RERUN_GRPC_URL", ""),
        "rerunAssetsUrl": os.environ.get("RERUN_ASSETS_URL", ""),
    }


def _caller_bearer(headers) -> str | None:
    """The caller's bearer from Authorization, or the trusted proxy's forwarded token."""
    settings = config.discovery
    bearer = headers.get("authorization")
    if bearer or settings is None:
        return bearer
    forwarded = headers.get(settings.forwarded_token_header or "")
    if not forwarded:
        return None
    if forwarded.lower().startswith("bearer "):
        return forwarded
    return f"Bearer {forwarded}"


@app.get("/api/models")
async def list_models(request: Request, response: Response, type: str = Query(default="robotics")):
    if config.discovery is not None:
        response.headers["Cache-Control"] = "private, no-store"
        try:
            bearer = _caller_bearer(request.headers)
            if not bearer:
                raise WorkspaceDenied(401)
            catalog = app.state.catalog
            principal = await catalog.authorize_workspace(bearer)
            entries = await catalog.list_policies(principal) if type == "robotics" else []
        except WorkspaceDenied as exc:
            raise HTTPException(exc.status, "Workspace access required") from None
        except CatalogUnavailable:
            raise HTTPException(503, "Policy discovery unavailable") from None
        return {"models": [entry.summary() for entry in entries], "refreshMs": 5000}
    if config.policy.models:
        models = [
            {"id": model_id, "name": mc.name or model_id, "type": "robotics"}
            for model_id, mc in config.policy.models.items()
        ]
    else:
        models = [{"id": "mock-v1", "name": "Mock", "type": "robotics"}]
    return {"models": [m for m in models if m["type"] == type]}


@app.websocket("/ws/sessions/{session_id}")
async def websocket_session(websocket: WebSocket, session_id: str):
    if config.discovery is not None:
        await _discovery_session(websocket)
        return
    await _serve_session(
        websocket, app.state.session, app.state.sim_state, app.state.bridge, app.state.obs_streamer
    )


async def _discovery_session(websocket: WebSocket) -> None:
    settings = config.discovery
    assert settings is not None
    if websocket.headers.get("origin") != settings.origin:
        await websocket.close(code=1008)
        return
    catalog = app.state.catalog
    try:
        bearer = await catalog.authorize_workspace(_caller_bearer(websocket.headers))
    except (WorkspaceDenied, CatalogUnavailable):
        await websocket.close(code=1008)
        return
    # First slice: one browser owns the synthetic run. No output is shared or recorded.
    lock = app.state.run_lock
    if lock.locked():
        await websocket.close(code=1008)
        return
    async with lock, AsyncExitStack() as resources:
        bridge = create_bridge(config)
        resources.push_async_callback(bridge.close)
        await bridge.start()
        session = Session(bridge, config.policy, rerun_logger=None)
        resources.push_async_callback(session.shutdown)
        await session.start_loop()

        async def select(handle: str) -> str:
            try:
                await catalog.authorize_workspace(bearer)
                target = await catalog.resolve(bearer, handle)
                if target is None or target.profile is None:
                    return "policy_unavailable"
                policy = ProtectedOpenPI(
                    target.endpoint,
                    bearer if target.authenticated else None,
                    app.state.predictor_tls if target.authenticated else None,
                )
                attached = False
                try:
                    await policy.connect()
                    await catalog.authorize_workspace(bearer)
                    if await catalog.resolve(bearer, handle) != target:
                        return "policy_unavailable"
                    await session.attach_discovered(
                        handle,
                        policy,
                        action_type=target.profile.action_type,
                        action_horizon=target.profile.action_horizon,
                    )
                    attached = True
                    return ""
                finally:
                    if not attached:
                        await policy.close()
            except (WorkspaceDenied, CatalogUnavailable):
                return "policy_unavailable"
            except Exception:
                return "connection_failed"

        await _serve_session(websocket, session, _SimState(), bridge, select=select)


async def _serve_session(websocket, session, sim_state, bridge, obs_streamer=None, *, select=None):
    await websocket.accept()
    send_lock = asyncio.Lock()
    selection_error = ""

    async def send_status():
        try:
            while True:
                async with send_lock:
                    await websocket.send_json(
                        {
                            "type": "status",
                            "sim_status": bridge.bridge_status,
                            "sim_state": sim_state.state,
                            "policy_status": "error" if selection_error else session.policy_status,
                            "policy_error": selection_error or session.policy_error,
                            "model_id": session.model_id,
                            "instruction": session.instruction,
                            "step": session.step,
                        }
                    )
                await asyncio.sleep(1)
        except (WebSocketDisconnect, ConnectionError):
            pass

    send_task = asyncio.create_task(send_status())

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            msg_type = msg.get("type")

            if msg_type == "instruction":
                text = msg.get("text", "")
                session.set_instruction(text)
                async with send_lock:
                    await websocket.send_json(
                        {"type": "instruction_ack", "status": "received", "text": text}
                    )

            elif msg_type == "clear_instruction":
                session.clear_instruction()
                async with send_lock:
                    await websocket.send_json(
                        {"type": "instruction_ack", "status": "cleared", "text": ""}
                    )

            elif msg_type == "sim_control":
                action = msg.get("action", "")
                speed = msg.get("speed")
                try:
                    await bridge.sim_control(action, speed=speed)
                except Exception:
                    logger.exception("sim_control failed: %s", action)
                else:
                    sim_state.on_command(action)
                    session.sim_state = sim_state.state
                    if action == "reset":
                        if obs_streamer is not None:
                            obs_streamer.reset()
                        session.clear_instruction()

            elif msg_type == "select_model":
                model_id = msg.get("model_id", "")
                if not isinstance(model_id, str):
                    continue
                if select is None:
                    await session.select_model(model_id)
                elif model_id and (not session.model_id or session.policy_status == "error"):
                    selection_error = await select(model_id)

    except WebSocketDisconnect:
        pass
    finally:
        send_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await send_task
