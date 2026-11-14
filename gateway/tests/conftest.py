"""Test fixtures.

The gateway and the mock backend are started as real HTTP servers on local
ports. Streaming, time-to-first-token and client disconnects only behave
realistically over real sockets, so the tests do not use an in-process
transport.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time

import pytest
import uvicorn

from app.config import Settings
from app.main import create_app
from tests.mock_backend import create_mock

API_KEY = "test-key"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def serve(app):
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def stack():
    """Factory: stack(max_inflight=2, token_delay=0.05) -> (gateway_url, mock_app, gateway_app)."""
    with contextlib.ExitStack() as exits:

        def start(*, token_delay=0.0, slots=4, first_token_delay=0.0, **settings):
            mock_app = create_mock(
                token_delay=token_delay, slots=slots, first_token_delay=first_token_delay
            )
            upstream_url = exits.enter_context(serve(mock_app))
            settings.setdefault("upstream_url", upstream_url)
            settings.setdefault("api_keys", (API_KEY,))
            gateway_app = create_app(Settings(**settings))
            gateway_url = exits.enter_context(serve(gateway_app))
            return gateway_url, mock_app, gateway_app

        yield start


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {API_KEY}"}
