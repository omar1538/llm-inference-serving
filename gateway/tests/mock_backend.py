"""A stand-in for llama-server, used by the tests and for dry-run load tests.

It speaks the same subset of the API the gateway relies on (chat completions
with SSE streaming, /health, /metrics) and has a fixed number of generation
slots like `llama-server -np N`, so queueing behaves the same way. No model
is involved: "tokens" are produced on a timer.

Run it standalone with:
    MOCK_TOKEN_DELAY=0.05 uvicorn tests.mock_backend:app --port 8080
"""

from __future__ import annotations

import asyncio
import json
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse


def create_mock(
    token_delay: float | None = None,
    slots: int | None = None,
    first_token_delay: float | None = None,
) -> FastAPI:
    token_delay = (
        float(os.environ.get("MOCK_TOKEN_DELAY", 0.02)) if token_delay is None else token_delay
    )
    slots = int(os.environ.get("MOCK_SLOTS", 4)) if slots is None else slots
    first_token_delay = (
        float(os.environ.get("MOCK_FIRST_TOKEN_DELAY", 0.05))
        if first_token_delay is None
        else first_token_delay
    )

    app = FastAPI()
    app.state.healthy = True
    app.state.processing = 0
    app.state.deferred = 0
    app.state.cancelled = 0
    app.state.tokens_total = 0
    app.state.last_payload = None
    app.state.slot_lock = asyncio.Semaphore(slots)

    @app.get("/health")
    async def health():
        if not app.state.healthy:
            return JSONResponse({"error": {"code": 503, "message": "Loading model"}}, 503)
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics():
        s = app.state
        return PlainTextResponse(
            f"llamacpp:requests_processing {s.processing}\n"
            f"llamacpp:requests_deferred {s.deferred}\n"
            f"llamacpp:tokens_predicted_total {s.tokens_total}\n"
        )

    @app.get("/_state")
    async def state():
        s = app.state
        return {
            "processing": s.processing,
            "deferred": s.deferred,
            "cancelled": s.cancelled,
            "last_payload": s.last_payload,
        }

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        payload = await request.json()
        app.state.last_payload = payload
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return JSONResponse(
                {
                    "error": {
                        "code": 400,
                        "message": "Expected 'messages' to be an array",
                        "type": "invalid_request_error",
                    }
                },
                400,
            )

        n_tokens = int(payload.get("max_tokens", 16))
        include_usage = bool((payload.get("stream_options") or {}).get("include_usage"))
        usage = {"prompt_tokens": 12, "completion_tokens": n_tokens, "total_tokens": 12 + n_tokens}
        base = {"id": "chatcmpl-mock", "model": "mock", "created": int(time.time())}

        async def generate():
            """Yields one token at a time once a slot is free."""
            app.state.deferred += 1
            waiting = True
            try:
                async with app.state.slot_lock:
                    app.state.deferred -= 1
                    waiting = False
                    app.state.processing += 1
                    try:
                        await asyncio.sleep(first_token_delay)
                        for i in range(n_tokens):
                            if i:
                                await asyncio.sleep(token_delay)
                            app.state.tokens_total += 1
                            yield f"tok{i} "
                    finally:
                        app.state.processing -= 1
            except (asyncio.CancelledError, GeneratorExit):
                app.state.cancelled += 1
                raise
            finally:
                if waiting:
                    app.state.deferred -= 1

        if not payload.get("stream"):
            text = "".join([tok async for tok in generate()])
            return {
                **base,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": text},
                    }
                ],
                "usage": usage,
            }

        async def sse():
            def event(obj) -> str:
                return f"data: {json.dumps(obj)}\n\n"

            chunk = {**base, "object": "chat.completion.chunk"}
            yield event(
                {
                    **chunk,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": None,
                            "delta": {"role": "assistant", "content": None},
                        }
                    ],
                }
            )
            async for tok in generate():
                yield event(
                    {
                        **chunk,
                        "choices": [{"index": 0, "finish_reason": None, "delta": {"content": tok}}],
                    }
                )
            yield event(
                {**chunk, "choices": [{"index": 0, "finish_reason": "length", "delta": {}}]}
            )
            if include_usage:
                yield event({**chunk, "choices": [], "usage": usage})
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream")

    return app


app = create_mock()
