from __future__ import annotations

import asyncio
import ssl

from websockets.asyncio.client import ClientConnection, connect

from robotics_playground.policy.openpi_client import CONNECT_TIMEOUT, RECV_TIMEOUT
from robotics_playground.vendored import msgpack_numpy


class _DirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # A redirect must not send an operator credential to a different endpoint.
        return exc


class ProtectedOpenPI:
    """Connect once. A lost socket requires a new authorized selection.

    Protected deployments are dialed with the operator's bearer over TLS;
    unauthenticated deployments are dialed without credentials.
    """

    def __init__(self, endpoint: str, bearer: str | None, tls: ssl.SSLContext | None):
        self._endpoint = endpoint
        self._bearer = bearer
        self._tls = tls
        self._connection: ClientConnection | None = None
        self._packer = msgpack_numpy.make_packer(msgpack_numpy.OPENPI)

    async def connect(self) -> None:
        headers = {"Authorization": self._bearer} if self._bearer else None
        self._connection = await _DirectConnect(
            self._endpoint,
            ssl=self._tls,
            additional_headers=headers,
            proxy=None,
            compression=None,
            open_timeout=CONNECT_TIMEOUT,
        )
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                metadata = await self._connection.recv()
            wire_format = msgpack_numpy.detect_wire_format(metadata, endpoint_hint=self._endpoint)
            self._packer = msgpack_numpy.make_packer(wire_format)
            if not isinstance(msgpack_numpy.unpackb(metadata), dict):
                raise ValueError("Invalid policy metadata")
        except BaseException:
            await self.close()
            raise

    async def infer(self, obs: dict) -> dict:
        if self._connection is None:
            raise RuntimeError("Not connected")
        await self._connection.send(self._packer.pack(obs))
        async with asyncio.timeout(RECV_TIMEOUT):
            response = await self._connection.recv()
        if isinstance(response, str):
            raise RuntimeError("Policy inference failed")
        return msgpack_numpy.unpackb(response)

    async def reset(self) -> None:
        pass

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
