"""Load test for the chat endpoint.

Each simulated user sends a streaming chat request, reads the answer token by
token, pauses, and repeats. Two numbers are recorded per request:

  * "chat: time to first token"  how long before text starts to appear
  * "chat: full response"        how long until the answer is complete

A 429 from the gateway (server at capacity) is recorded under its own name,
"chat: rejected (429)", as a failure. Keeping it apart means the latency numbers
above only describe requests that got an answer; a rejection takes a few
milliseconds and would otherwise pull the percentiles down.

Fixed number of users:
    LLM_API_KEY=... locust -f loadtest/locustfile.py --host http://localhost:8000 \
        --headless -u 8 -r 2 -t 2m

Stepped ramp (to trigger the autoscaler): see loadtest/ramp.py
"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path

from locust import HttpUser, between, events, task

API_KEY = os.environ.get("LLM_API_KEY", "")
MODEL = os.environ.get("LLM_MODEL", "qwen2.5-1.5b-instruct")
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "128"))
SUMMARY_FILE = os.environ.get("SUMMARY_FILE", "loadtest/results/summary.json")

# Different prompts so the server's prompt cache does not make every request
# after the first one unrealistically cheap.
PROMPTS = [
    "Explain what a load balancer does in three sentences.",
    "Give me four tips for writing readable Python code.",
    "What is the difference between a process and a thread?",
    "Summarize how HTTPS keeps a connection private.",
    "Write a short product description for a reusable water bottle.",
    "Explain what a database index is to a beginner.",
    "List three causes of high latency in a web service and how to spot each.",
    "Describe how a hash table works.",
    "What does a container image contain?",
    "Explain the idea behind gradient descent without formulas.",
]

totals = {
    "completion_tokens": 0,
    "prompt_tokens": 0,
    "completed": 0,
    "rejected": 0,
    "started_at": 0.0,
}


class ChatUser(HttpUser):
    wait_time = between(1, 3)

    @task
    def chat(self) -> None:
        payload = {
            "model": MODEL,
            "messages": [{"role": "user", "content": random.choice(PROMPTS)}],
            "max_tokens": MAX_TOKENS,
            "temperature": 0.7,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}

        started = time.perf_counter()
        first_token_at = None
        usage = None
        finished = False

        with self.client.post(
            "/v1/chat/completions",
            json=payload,
            headers=headers,
            stream=True,
            catch_response=True,
            name="chat: full response",
        ) as response:
            if response.status_code == 429:
                totals["rejected"] += 1
                response.request_meta["name"] = "chat: rejected (429)"
                response.failure("429: server at capacity")
                return
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}")
                return

            for raw in response.iter_lines():
                if not raw.startswith(b"data: "):
                    continue
                data = raw[6:]
                if data == b"[DONE]":
                    finished = True
                    break
                chunk = json.loads(data)
                if chunk.get("usage"):
                    usage = chunk["usage"]
                if first_token_at is None and any(
                    (choice.get("delta") or {}).get("content")
                    for choice in chunk.get("choices") or ()
                ):
                    first_token_at = time.perf_counter()

            ended = time.perf_counter()
            if not finished:
                response.failure("stream ended before [DONE]")
                return

            # With stream=True Locust stops its own timer when the headers
            # arrive. Replace it with the time until the stream was complete.
            response.request_meta["response_time"] = (ended - started) * 1000
            response.success()

        if first_token_at is not None:
            events.request.fire(
                request_type="POST",
                name="chat: time to first token",
                response_time=(first_token_at - started) * 1000,
                response_length=0,
                exception=None,
                context={},
            )
        totals["completed"] += 1
        if usage:
            totals["completion_tokens"] += usage.get("completion_tokens", 0)
            totals["prompt_tokens"] += usage.get("prompt_tokens", 0)


@events.test_start.add_listener
def _on_start(environment, **_kwargs) -> None:
    totals.update(completion_tokens=0, prompt_tokens=0, completed=0, rejected=0)
    totals["started_at"] = time.time()


@events.test_stop.add_listener
def _on_stop(environment, **_kwargs) -> None:
    elapsed = max(time.time() - totals["started_at"], 1e-9)
    stats = environment.stats
    full = stats.get("chat: full response", "POST")
    ttft = stats.get("chat: time to first token", "POST")
    summary = {
        "duration_s": round(elapsed, 1),
        "requests_completed": totals["completed"],
        "requests_rejected_429": totals["rejected"],
        # Failures other than 429 (errors, broken streams).
        "requests_failed_other": full.num_failures,
        "completion_tokens": totals["completion_tokens"],
        "tokens_per_second": round(totals["completion_tokens"] / elapsed, 1),
        "ttft_ms": {
            "p50": ttft.get_response_time_percentile(0.5),
            "p95": ttft.get_response_time_percentile(0.95),
        },
        "full_response_ms": {
            "p50": full.get_response_time_percentile(0.5),
            "p95": full.get_response_time_percentile(0.95),
        },
    }
    print("\n=== summary ===")
    print(json.dumps(summary, indent=2))
    if SUMMARY_FILE:
        path = Path(SUMMARY_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, indent=2) + "\n")
