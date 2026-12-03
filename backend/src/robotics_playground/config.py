from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"


class RerunConfig(BaseModel):
    grpc_port: int = 9876
    recording_dir: str = ""


class BridgeConfig(BaseModel):
    type: str = "mock"
    watchdog_timeout: float = 10.0
    reconnect_delay: float = 2.0
    max_reconnect_delay: float = 30.0


class ROS2Config(BaseModel):
    domain_id: int = 0
    discovery_server: str | None = None
    cameras: dict[str, str] = {}
    joint_state_topic: str = "/joint_states"
    joint_command_topic: str = "/joint_commands"
    state_msg_type: str = "JointState"
    physics_decimation: int = 10
    default_joint_positions: list[float] = []


class EmbodimentConfig(BaseModel):
    joint_names: list[str] = []
    training_order: list[str] = []
    joint_limits: dict[str, list[float]] = {}
    gripper_joint: str = ""
    gripper_limits: list[float] = [0.0, 0.04]
    camera_mapping: dict[str, str] = {}


class ModelConfig(BaseModel):
    name: str = ""
    endpoint: str
    action_horizon: int = Field(default=4, gt=0)
    action_type: str = "absolute"
    camera_mapping: dict[str, str] | None = None


class PolicyConfig(BaseModel):
    type: str = "mock"
    default_model: str = ""
    models: dict[str, ModelConfig] = {}
    embodiment: EmbodimentConfig = EmbodimentConfig()

    @model_validator(mode="after")
    def _validate_default_model(self) -> PolicyConfig:
        if self.models and self.default_model and self.default_model not in self.models:
            raise ValueError(
                f"default_model '{self.default_model}' not found in models: "
                f"{list(self.models.keys())}"
            )
        return self


DNS_LABEL = r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"


class RootPolicyProfile(BaseModel):
    template: str = Field(min_length=1)
    runtime_spec_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    action_horizon: int = Field(default=4, gt=0)
    action_type: Literal["absolute", "velocity", "cartesian_delta"] = "absolute"
    backend: Literal["OpenPI", "LeRobot", "vLLM-Omni"] = "OpenPI"


class RegistryLookupConfig(BaseModel):
    # Base URL of a trusted, caller-authorizing Registry BFF (optional path prefix).
    url: str = Field(pattern=r"^https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[a-zA-Z0-9_-]+)*/?$")
    namespaces: dict[str, str]
    ca_file: str | None = None

    @field_validator("namespaces")
    @classmethod
    def validate_registry_names(cls, entries: dict[str, str]) -> dict[str, str]:
        if any(not re.fullmatch(DNS_LABEL, part) for entry in entries.items() for part in entry):
            raise ValueError("registry keys and namespaces must be DNS labels")
        return entries


class DiscoveryConfig(BaseModel):
    workspace_namespace: str = Field(pattern=DNS_LABEL)
    workspace_deployment: str = Field(pattern=DNS_LABEL)
    origin: str = Field(pattern=r"^https://[a-zA-Z0-9.-]+(?::[0-9]+)?$")
    projects: list[str] = Field(min_length=1)
    profile: RootPolicyProfile
    additional_profiles: list[RootPolicyProfile] = Field(default_factory=list)
    registry: RegistryLookupConfig | None = None
    # Header carrying the caller's token from a trusted login proxy (raw token or
    # "Bearer <token>"). Only set this when the backend is reachable solely through
    # that proxy; Authorization is always accepted as well.
    forwarded_token_header: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]+$")
    predictor_ca_file: str = "/etc/playground/service-ca/service-ca.crt"

    @model_validator(mode="after")
    def validate_profile_templates(self) -> DiscoveryConfig:
        templates = [p.template for p in (self.profile, *self.additional_profiles)]
        if len(templates) != len(set(templates)):
            raise ValueError("discovery profile template names must be unique")
        return self

    @field_validator("projects")
    @classmethod
    def validate_projects(cls, projects: list[str]) -> list[str]:
        if any(not re.fullmatch(DNS_LABEL, name) for name in projects):
            raise ValueError("discovery projects must be namespace names")
        return list(dict.fromkeys(projects))


class PlaygroundConfig(BaseModel):
    server: ServerConfig = ServerConfig()
    rerun: RerunConfig = RerunConfig()
    bridge: BridgeConfig = BridgeConfig()
    ros2: ROS2Config = ROS2Config()
    policy: PolicyConfig = PolicyConfig()
    discovery: DiscoveryConfig | None = None


def load_config(path: str | None = None) -> PlaygroundConfig:
    if path is None:
        path = os.environ.get("PLAYGROUND_CONFIG")
    if path and Path(path).is_file():
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        return PlaygroundConfig(**data)
    return PlaygroundConfig()
