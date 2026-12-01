"""Runs the real Streamable HTTP app on a free localhost port for each test that asks."""

import json
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import create_app  # noqa: E402

# The handshake-era protocol: what gateways and the Agent Manager probe speak,
# and the only one where logging/setLevel and resources/subscribe exist.
LEGACY_PROTOCOL = "2025-06-18"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@contextmanager
def serve(**app_options) -> Iterator[str]:
    """Serve create_app(**app_options) and yield its base URL."""
    config = uvicorn.Config(create_app(**app_options), host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("server did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def base_url() -> Iterator[str]:
    with serve() as url:
        yield url


def rpc_payload(response: httpx.Response) -> dict:
    """The JSON-RPC message in a response, whether sent as JSON or as an event stream."""
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data: ") and line[6:].strip():
                return json.loads(line[6:])
        raise AssertionError(f"no data event in {response.text!r}")
    return response.json()


class LegacySession:
    """A minimal 2025-06-18 client: initialize, then requests on the session."""

    HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

    def __init__(self, base_url: str) -> None:
        self.url = f"{base_url}/mcp"
        self.http = httpx.Client(timeout=10)
        self.next_id = 1
        response = self.post(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": LEGACY_PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "legacy-test", "version": "1.0"},
                },
            },
            session=False,
        )
        response.raise_for_status()
        self.initialize_result = rpc_payload(response)["result"]
        self.session_id = response.headers["mcp-session-id"]
        self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()

    def post(self, message: dict, *, session: bool = True) -> httpx.Response:
        headers = dict(self.HEADERS)
        if session:
            headers["mcp-session-id"] = self.session_id
            headers["mcp-protocol-version"] = LEGACY_PROTOCOL
        return self.http.post(self.url, json=message, headers=headers)

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        return rpc_payload(self.post(message))

    def close(self) -> None:
        self.http.close()


@pytest.fixture
def legacy(base_url: str) -> Iterator[LegacySession]:
    session = LegacySession(base_url)
    yield session
    session.close()
