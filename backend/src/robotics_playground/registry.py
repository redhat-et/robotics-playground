"""Caller-scoped display names from the OpenShift AI Model Registry BFF."""

from __future__ import annotations

import re
import ssl

import httpx

from robotics_playground.config import RegistryLookupConfig

_LABEL_PREFIX = "modelregistry.opendatahub.io/"


class RegistryLookup:
    def __init__(self, config: RegistryLookupConfig, client: httpx.AsyncClient):
        self._config = config
        self._client = client

    async def close(self) -> None:
        await self._client.aclose()

    async def label(self, labels: dict, bearer: str) -> str | None:
        registry = labels.get(_LABEL_PREFIX + "name")
        namespace = self._config.namespaces.get(registry)
        model_id = labels.get(_LABEL_PREFIX + "registered-model-id", "")
        version_id = labels.get(_LABEL_PREFIX + "model-version-id", "")
        if not namespace or not all(
            re.fullmatch(r"[A-Za-z0-9_-]{1,63}", v) for v in (model_id, version_id)
        ):
            return None
        path = f"{self._config.url.rstrip('/')}/api/v1/model_registry/{registry}"
        try:
            model = await self._get(f"{path}/registered_models/{model_id}", namespace, bearer)
            if model is None or model.get("id") != model_id:
                return None
            version = await self._get(f"{path}/model_versions/{version_id}", namespace, bearer)
            if (
                version is None
                or version.get("id") != version_id
                or version.get("registeredModelId") != model_id
            ):
                return None
            names = (model.get("name"), version.get("name"))
            if all(isinstance(name, str) and name.strip() for name in names):
                return " · ".join(names)
        except (httpx.HTTPError, ValueError):
            pass  # Metadata is optional; don't expose Registry errors or identifiers.
        return None

    async def _get(self, url: str, namespace: str, bearer: str) -> dict | None:
        result = await self._client.get(
            url,
            params={"namespace": namespace},
            headers={"Authorization": bearer},
            follow_redirects=False,
        )
        if result.status_code != 200:
            return None
        data = result.json()
        return data if isinstance(data, dict) else None


def registry_lookup(config: RegistryLookupConfig) -> RegistryLookup:
    tls = ssl.create_default_context(cafile=config.ca_file)
    return RegistryLookup(config, httpx.AsyncClient(verify=tls, timeout=2, trust_env=False))
