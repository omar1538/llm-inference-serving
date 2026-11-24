from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from app.config import Settings
from app.main import create_app

CHAT = "/v1/chat/completions"


def body(**extra):
    return {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 5, **extra}


def sample(app, name, labels=None):
    value = app.state.metrics.registry.get_sample_value(name, labels or {})
    return value or 0.0


def wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def sse_events(text):
    return [line[6:] for line in text.splitlines() if line.startswith("data: ")]


# --- configuration ----------------------------------------------------------


def test_refuses_to_start_without_keys():
    with pytest.raises(ValueError):
        Settings()
    assert Settings(allow_anonymous=True).api_keys == ()


# --- authentication ---------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "test-key"},
        {"Authorization": "Basic test-key"},
    ],
)
def test_rejects_missing_or_wrong_key(stack, headers):
    url, mock, gateway = stack()
    r = httpx.post(url + CHAT, json=body(), headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"
    assert mock.state.last_payload is None, "unauthorized request must not reach the model"
    assert sample(gateway, "gateway_requests_total", {"outcome": "unauthorized"}) == 1


def test_anonymous_mode_needs_no_key(stack):
    url, _, _ = stack(api_keys=(), allow_anonymous=True)
    assert httpx.post(url + CHAT, json=body()).status_code == 200


# --- request validation -----------------------------------------------------


def test_invalid_json_is_400(stack, auth):
    url, _, gateway = stack()
    r = httpx.post(url + CHAT, content=b"{not json", headers=auth)
    assert r.status_code == 400
    r = httpx.post(url + CHAT, content=b"[1, 2]", headers=auth)
    assert r.status_code == 400
    assert sample(gateway, "gateway_requests_total", {"outcome": "bad_request"}) == 2


def test_oversized_body_is_413(stack, auth):
    url, mock, _ = stack(max_body_bytes=200)
    r = httpx.post(url + CHAT, json=body(padding="x" * 500), headers=auth)
    assert r.status_code == 413
    assert mock.state.last_payload is None


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ({"max_tokens": 5}, 5),
        ({"max_tokens": 10_000}, 50),
        ({"max_tokens": None}, 20),
        ({"max_tokens": -3}, 20),
        ({"max_tokens": "many"}, 20),
        ({"max_completion_tokens": 30}, 30),
        ({"max_completion_tokens": 999, "max_tokens": 5}, 50),
    ],
)
def test_max_tokens_is_clamped(stack, auth, sent, expected):
    url, mock, _ = stack(max_tokens_cap=50, default_max_tokens=20)
    payload = {"messages": [{"role": "user", "content": "hi"}], **sent}
    assert httpx.post(url + CHAT, json=payload, headers=auth).status_code == 200
    assert mock.state.last_payload["max_tokens"] == expected
    assert "max_completion_tokens" not in mock.state.last_payload


# --- non-streaming ----------------------------------------------------------


def test_non_streaming_roundtrip_and_token_metrics(stack, auth):
    url, _, gateway = stack()
    r = httpx.post(url + CHAT, json=body(), headers=auth)
    assert r.status_code == 200
    data = r.json()
    assert data["choices"][0]["message"]["content"].startswith("tok0")
    assert data["usage"]["completion_tokens"] == 5

    assert sample(gateway, "gateway_requests_total", {"outcome": "ok"}) == 1
    assert sample(gateway, "gateway_completion_tokens_total") == 5
    assert sample(gateway, "gateway_prompt_tokens_total") == 12
    assert sample(gateway, "gateway_request_duration_seconds_count", {"outcome": "ok"}) == 1
    assert sample(gateway, "gateway_inflight_requests") == 0


# --- streaming --------------------------------------------------------------


def test_streaming_passthrough_hides_injected_usage(stack, auth):
    url, mock, gateway = stack()
    r = httpx.post(url + CHAT, json=body(stream=True), headers=auth)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")

    events = sse_events(r.text)
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
    assert text == "tok0 tok1 tok2 tok3 tok4 "
    # The client did not ask for usage, so it must not see the usage chunk...
    assert all("usage" not in c for c in chunks)
    assert all(c["choices"] for c in chunks)
    assert "\n\n\n" not in r.text, "dropping the usage event must not leave a stray blank line"
    # ...but the gateway asked the backend for it and counted the tokens.
    assert mock.state.last_payload["stream_options"]["include_usage"] is True
    assert sample(gateway, "gateway_completion_tokens_total") == 5
    assert sample(gateway, "gateway_ttft_seconds_count") == 1
    assert sample(gateway, "gateway_generation_tokens_per_second_count") == 1
    assert sample(gateway, "gateway_requests_total", {"outcome": "ok"}) == 1


def test_streaming_keeps_usage_when_client_asks(stack, auth):
    url, _, _ = stack()
    payload = body(stream=True, stream_options={"include_usage": True})
    r = httpx.post(url + CHAT, json=payload, headers=auth)
    chunks = [json.loads(e) for e in sse_events(r.text)[:-1]]
    assert chunks[-1]["usage"]["completion_tokens"] == 5
    assert chunks[-1]["choices"] == []


def test_tokens_arrive_incrementally_not_buffered(stack, auth):
    url, _, _ = stack(token_delay=0.1)
    arrival = []
    # Build the client before starting the clock: creating one loads the SSL
    # certificate store, which takes ~0.5 s on Windows and is not gateway time.
    with httpx.Client() as client:
        start = time.perf_counter()
        with client.stream(
            "POST", url + CHAT, json=body(stream=True, max_tokens=6), headers=auth
        ) as r:
            for line in r.iter_lines():
                if line.startswith("data: ") and '"content": "tok' in line:
                    arrival.append(time.perf_counter() - start)
    assert len(arrival) == 6
    # 6 tokens at 0.1 s spacing: the first must show up long before the last.
    assert arrival[0] < 0.3
    assert arrival[-1] - arrival[0] > 0.35


def test_ttft_metric_tracks_first_token_not_total_time(stack, auth):
    url, _, gateway = stack(first_token_delay=0.3, token_delay=0.1)
    httpx.post(url + CHAT, json=body(stream=True, max_tokens=8), headers=auth)
    ttft = sample(gateway, "gateway_ttft_seconds_sum")
    total = sample(gateway, "gateway_request_duration_seconds_sum", {"outcome": "ok"})
    assert 0.25 < ttft < 0.6
    assert total > ttft + 0.5


# --- failure handling -------------------------------------------------------


def test_backend_error_is_passed_through(stack, auth):
    url, _, gateway = stack()
    r = httpx.post(url + CHAT, json={"messages": "not-a-list"}, headers=auth)
    assert r.status_code == 400
    assert "messages" in r.json()["error"]["message"]
    assert sample(gateway, "gateway_requests_total", {"outcome": "bad_request"}) == 1
    assert sample(gateway, "gateway_inflight_requests") == 0


def test_backend_down_is_502(stack, auth):
    url, _, gateway = stack(upstream_url="http://127.0.0.1:9")
    r = httpx.post(url + CHAT, json=body(), headers=auth)
    assert r.status_code == 502
    assert sample(gateway, "gateway_requests_total", {"outcome": "upstream_unavailable"}) == 1
    assert sample(gateway, "gateway_inflight_requests") == 0


def test_client_disconnect_frees_the_slot(stack, auth):
    url, mock, gateway = stack(token_delay=0.05)
    with httpx.stream(
        "POST", url + CHAT, json=body(stream=True, max_tokens=400), headers=auth
    ) as r:
        for line in r.iter_lines():
            if '"content": "tok' in line:
                break  # leave after the first token, ~20 s before the end
    assert wait_until(lambda: sample(gateway, "gateway_inflight_requests") == 0)
    assert wait_until(lambda: mock.state.cancelled == 1), "backend kept generating for nobody"
    assert mock.state.processing == 0
    assert sample(gateway, "gateway_requests_total", {"outcome": "client_disconnect"}) == 1


def test_backpressure_returns_429_above_max_inflight(stack, auth):
    url, _, gateway = stack(max_inflight=2, token_delay=0.05)

    async def fire():
        async with httpx.AsyncClient(timeout=30) as client:
            calls = [
                client.post(url + CHAT, json=body(max_tokens=10), headers=auth) for _ in range(6)
            ]
            return await asyncio.gather(*calls)

    responses = asyncio.run(fire())
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 200, 429, 429, 429, 429]
    rejected = next(r for r in responses if r.status_code == 429)
    assert rejected.headers["retry-after"] == "1"
    assert rejected.json()["error"]["type"] == "rate_limit_error"
    assert sample(gateway, "gateway_requests_total", {"outcome": "rejected"}) == 4
    assert sample(gateway, "gateway_inflight_requests") == 0
    # Capacity is released: the next request goes through.
    assert httpx.post(url + CHAT, json=body(), headers=auth).status_code == 200


def test_inflight_gauge_counts_running_and_queued(stack, auth):
    # 1 backend slot, 3 concurrent requests: 1 runs, 2 wait in the backend.
    url, mock, gateway = stack(slots=1, token_delay=0.05)

    async def scenario():
        async with httpx.AsyncClient(timeout=30) as client:
            calls = [
                asyncio.create_task(client.post(url + CHAT, json=body(max_tokens=10), headers=auth))
                for _ in range(3)
            ]
            await asyncio.sleep(0.25)
            seen = sample(gateway, "gateway_inflight_requests")
            snapshot = (mock.state.processing, mock.state.deferred)
            await asyncio.gather(*calls)
            return seen, snapshot

    seen, (processing, deferred) = asyncio.run(scenario())
    assert seen == 3
    assert (processing, deferred) == (1, 2)


# --- operational endpoints --------------------------------------------------


def test_health_ready_and_metrics_endpoints(stack, auth):
    url, mock, _ = stack()
    httpx.post(url + CHAT, json=body(stream=True), headers=auth)
    assert httpx.get(url + "/healthz").status_code == 200
    assert httpx.get(url + "/readyz").status_code == 200

    mock.state.healthy = False  # model still loading
    assert httpx.get(url + "/readyz").status_code == 503
    assert httpx.get(url + "/healthz").status_code == 200, "liveness must not depend on the model"

    exposition = httpx.get(url + "/metrics").text
    for name in (
        "gateway_requests_total",
        "gateway_inflight_requests",
        "gateway_request_duration_seconds_bucket",
        "gateway_ttft_seconds_bucket",
        "gateway_completion_tokens_total",
    ):
        assert name in exposition


def test_readyz_when_backend_is_down():
    app = create_app(Settings(upstream_url="http://127.0.0.1:9", allow_anonymous=True))
    from tests.conftest import serve

    with serve(app) as url:
        assert httpx.get(url + "/readyz").status_code == 503
