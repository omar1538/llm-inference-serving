"""OpenAI-compatible gateway that sits in front of llama-server.

What it adds on top of the raw model server:
  * API-key authentication
  * admission control: a hard cap on in-flight requests, 429 above it
  * a ceiling on max_tokens
  * request-level metrics (latency, time to first token, tokens/s, in-flight)

The in-flight gauge is also the signal the autoscaler uses to add replicas.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .config import Settings
from .metrics import Metrics

log = logging.getLogger("gateway")

CHAT_PATH = "/v1/chat/completions"


def _error(status: int, message: str, kind: str, headers: dict[str, str] | None = None):
    """Error body in the same shape the OpenAI API uses."""
    return JSONResponse(
        {"error": {"message": message, "type": kind, "code": status}},
        status_code=status,
        headers=headers,
    )


class RequestTracker:
    """Book-keeping for one admitted request. finish() is safe to call twice."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._metrics: Metrics = app.state.metrics
        self._started = time.perf_counter()
        self._first_token_at: float | None = None
        self._done = False
        self.usage: dict[str, Any] | None = None

        app.state.inflight += 1
        self._metrics.inflight.inc()

    def mark_first_token(self) -> None:
        if self._first_token_at is None:
            self._first_token_at = time.perf_counter()
            self._metrics.ttft.observe(self._first_token_at - self._started)

    def finish(self, outcome: str) -> None:
        if self._done:
            return
        self._done = True
        now = time.perf_counter()

        self._app.state.inflight -= 1
        self._metrics.inflight.dec()
        self._metrics.requests.labels(outcome).inc()
        self._metrics.duration.labels(outcome).observe(now - self._started)

        if not self.usage:
            return
        prompt = int(self.usage.get("prompt_tokens") or 0)
        completion = int(self.usage.get("completion_tokens") or 0)
        self._metrics.prompt_tokens.inc(prompt)
        self._metrics.completion_tokens.inc(completion)
        if self._first_token_at is not None and completion > 1:
            generating_for = now - self._first_token_at
            if generating_for > 0:
                self._metrics.generation_speed.observe((completion - 1) / generating_for)


def _has_generated_text(chunk: dict[str, Any]) -> bool:
    for choice in chunk.get("choices") or ():
        delta = choice.get("delta") or {}
        if delta.get("content") or delta.get("reasoning_content"):
            return True
    return False


async def _relay_stream(upstream: httpx.Response, tracker: RequestTracker, wants_usage: bool):
    """Forward the backend's SSE stream line by line while measuring it.

    The gateway always asks the backend for a usage chunk so it can count
    tokens. If the client did not ask for one, that chunk is removed again
    so the client sees exactly the stream it requested.
    """
    # Stays "client_disconnect" unless the loop below runs to completion:
    # when the client goes away the server cancels this generator mid-await.
    outcome = "client_disconnect"
    saw_done = False
    drop_next_blank = False
    try:
        async for line in upstream.aiter_lines():
            if drop_next_blank and line == "":
                drop_next_blank = False
                continue
            drop_next_blank = False

            if line == "data: [DONE]":
                saw_done = True
            elif line.startswith("data: "):
                try:
                    chunk = json.loads(line[6:])
                except ValueError:
                    chunk = None
                if isinstance(chunk, dict):
                    if chunk.get("usage"):
                        tracker.usage = chunk["usage"]
                        if not wants_usage and not chunk.get("choices"):
                            drop_next_blank = True
                            continue
                    if _has_generated_text(chunk):
                        tracker.mark_first_token()

            yield line + "\n"
        outcome = "ok" if saw_done else "upstream_error"
    except httpx.HTTPError as exc:
        log.warning("backend stream broke: %r", exc)
        outcome = "upstream_error"
    finally:
        # Closing the backend connection is what frees the generation slot
        # when a client leaves early. Shielded so it still runs while this
        # task is being cancelled.
        with anyio.CancelScope(shield=True):
            await upstream.aclose()
        tracker.finish(outcome)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.client = httpx.AsyncClient(
            base_url=settings.upstream_url,
            timeout=httpx.Timeout(
                connect=5.0, read=settings.upstream_read_timeout, write=10.0, pool=5.0
            ),
            # No keep-alive on purpose. A Kubernetes Service balances per TCP
            # connection, so pooled connections would stay glued to the old
            # pods and a freshly scaled-up replica would get no traffic. One
            # connection per request costs ~1 ms against seconds of generation.
            limits=httpx.Limits(
                max_keepalive_connections=0, max_connections=settings.max_inflight + 8
            ),
        )
        try:
            yield
        finally:
            await app.state.client.aclose()

    app = FastAPI(title="llm-gateway", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.metrics = Metrics()
    app.state.inflight = 0

    def authorized(request: Request) -> bool:
        if settings.allow_anonymous and not settings.api_keys:
            return True
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        supplied = token.strip().encode()
        # compare_digest keeps the comparison constant-time.
        return any(hmac.compare_digest(supplied, key.encode()) for key in settings.api_keys)

    async def read_json_body(request: Request) -> dict[str, Any] | Response:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > settings.max_body_bytes:
            return _error(413, "Request body too large.", "invalid_request_error")
        body = bytearray()
        async for part in request.stream():
            body.extend(part)
            if len(body) > settings.max_body_bytes:
                return _error(413, "Request body too large.", "invalid_request_error")
        try:
            payload = json.loads(body)
        except ValueError:
            return _error(400, "Body is not valid JSON.", "invalid_request_error")
        if not isinstance(payload, dict):
            return _error(400, "Body must be a JSON object.", "invalid_request_error")
        return payload

    def clamp_max_tokens(payload: dict[str, Any]) -> None:
        requested = payload.pop("max_completion_tokens", None)
        if requested is None:
            requested = payload.get("max_tokens")
        if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
            requested = settings.default_max_tokens
        payload["max_tokens"] = min(requested, settings.max_tokens_cap)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        try:
            upstream = await app.state.client.get("/health", timeout=2.0)
        except httpx.HTTPError:
            return _error(503, "Backend unreachable.", "unavailable_error")
        if upstream.status_code != 200:
            return _error(503, "Backend not ready.", "unavailable_error")
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(app.state.metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post(CHAT_PATH)
    async def chat_completions(request: Request):
        m: Metrics = app.state.metrics

        if not authorized(request):
            m.requests.labels("unauthorized").inc()
            return _error(
                401,
                "Missing or invalid API key.",
                "authentication_error",
                headers={"WWW-Authenticate": "Bearer"},
            )

        payload = await read_json_body(request)
        if isinstance(payload, Response):
            m.requests.labels("bad_request").inc()
            return payload

        clamp_max_tokens(payload)
        stream = payload.get("stream") is True
        wants_usage = False
        if stream:
            options = payload.get("stream_options")
            options = dict(options) if isinstance(options, dict) else {}
            wants_usage = options.get("include_usage") is True
            options["include_usage"] = True
            payload["stream_options"] = options

        # Admission control. Past this point the request holds a slot until
        # tracker.finish() runs.
        if app.state.inflight >= settings.max_inflight:
            m.requests.labels("rejected").inc()
            return _error(
                429,
                "Server is at capacity, retry shortly.",
                "rate_limit_error",
                headers={"Retry-After": "1"},
            )
        tracker = RequestTracker(app)

        client: httpx.AsyncClient = app.state.client
        try:
            upstream = await client.send(
                client.build_request("POST", CHAT_PATH, json=payload), stream=True
            )
        except httpx.HTTPError as exc:
            log.warning("backend unreachable: %r", exc)
            tracker.finish("upstream_unavailable")
            return _error(502, "Model backend is unreachable.", "upstream_error")
        except BaseException:
            tracker.finish("client_disconnect")
            raise

        if upstream.status_code != 200:
            # Pass backend errors (bad parameters, context overflow...) through.
            try:
                body = await upstream.aread()
            except httpx.HTTPError:
                body = b""
            finally:
                await upstream.aclose()
                # 4xx is the client's mistake, 5xx is the backend's.
                tracker.finish("bad_request" if upstream.status_code < 500 else "upstream_error")
            if not body:
                return _error(502, "Model backend returned an error.", "upstream_error")
            return Response(
                body,
                status_code=upstream.status_code,
                media_type=upstream.headers.get("content-type", "application/json"),
            )

        if stream:
            return StreamingResponse(
                _relay_stream(upstream, tracker, wants_usage),
                media_type="text/event-stream",
                # X-Accel-Buffering stops reverse proxies from buffering SSE.
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        outcome = "client_disconnect"
        try:
            body = await upstream.aread()
            try:
                usage = json.loads(body).get("usage")
            except (ValueError, AttributeError):
                usage = None
            if isinstance(usage, dict):
                tracker.usage = usage
            outcome = "ok"
        except httpx.HTTPError as exc:
            log.warning("backend response broke: %r", exc)
            outcome = "upstream_error"
        finally:
            with anyio.CancelScope(shield=True):
                await upstream.aclose()
            tracker.finish(outcome)
        if outcome != "ok":
            return _error(502, "Model backend failed mid-response.", "upstream_error")
        return Response(body, media_type="application/json")

    return app


def app_from_env() -> FastAPI:
    """Factory used by uvicorn: `uvicorn app.main:app_from_env --factory`."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return create_app(Settings.from_env())
