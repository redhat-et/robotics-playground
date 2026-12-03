import shutil
import ssl
import subprocess

import numpy as np
import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from robotics_playground.policy.protected_openpi import ProtectedOpenPI
from robotics_playground.vendored import msgpack_numpy


@pytest.fixture
def tls_contexts(tmp_path):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is needed to generate the local predictor certificate")
    cert = tmp_path / "localhost.crt"
    key = tmp_path / "localhost.key"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
            "-days",
            "1",
        ],
        check=True,
        capture_output=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    return server, ssl.create_default_context(cafile=str(cert))


@pytest.mark.anyio
async def test_protected_predictor_accepts_operator_bearer_and_synthetic_data(tls_contexts):
    server_tls, client_tls = tls_contexts
    packer = msgpack_numpy.make_packer(msgpack_numpy.OPENPI)

    async def predictor(connection):
        assert connection.request.path == "/"
        assert connection.request.headers["Authorization"] == "Bearer test-operator"
        await connection.send(packer.pack({"runtime": "test"}))
        assert msgpack_numpy.unpackb(await connection.recv())["prompt"] == "synthetic"
        await connection.send(packer.pack({"actions": np.array([[0.1, 0.2]], dtype=np.float32)}))

    async with serve(predictor, "127.0.0.1", 0, ssl=server_tls) as server:
        port = server.sockets[0].getsockname()[1]
        client = ProtectedOpenPI(f"wss://localhost:{port}/", "Bearer test-operator", client_tls)
        await client.connect()
        try:
            result = await client.infer({"prompt": "synthetic"})
            np.testing.assert_allclose(result["actions"], [[0.1, 0.2]])
        finally:
            await client.close()


@pytest.mark.anyio
async def test_unauthenticated_predictor_receives_no_credentials():
    packer = msgpack_numpy.make_packer(msgpack_numpy.OPENPI)

    async def predictor(connection):
        assert "authorization" not in {k.lower() for k in connection.request.headers}
        await connection.send(packer.pack({"runtime": "test"}))
        assert msgpack_numpy.unpackb(await connection.recv())["prompt"] == "plain"
        await connection.send(packer.pack({"actions": np.array([[0.1]], dtype=np.float32)}))

    async with serve(predictor, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = ProtectedOpenPI(f"ws://localhost:{port}/", None, None)
        await client.connect()
        try:
            result = await client.infer({"prompt": "plain"})
            np.testing.assert_allclose(result["actions"], [[0.1]])
        finally:
            await client.close()


@pytest.mark.anyio
async def test_protected_predictor_does_not_follow_redirects(tls_contexts):
    server_tls, client_tls = tls_contexts
    paths = []

    def redirect(connection, request):
        paths.append(request.path)
        response = connection.respond(302, "Redirect")
        response.headers["Location"] = "/do-not-follow"
        return response

    async def predictor(_):
        pytest.fail("No WebSocket should be established")

    async with serve(predictor, "127.0.0.1", 0, ssl=server_tls, process_request=redirect) as server:
        port = server.sockets[0].getsockname()[1]
        client = ProtectedOpenPI(f"wss://localhost:{port}/", "Bearer test-operator", client_tls)
        with pytest.raises(InvalidStatus):
            await client.connect()
        assert paths == ["/"]
