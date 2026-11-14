"""Gateway settings, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _split(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    # Where llama-server (or any OpenAI-compatible backend) lives.
    upstream_url: str = "http://llama:8080"
    # Accepted client keys. Empty is only allowed with allow_anonymous=True.
    api_keys: tuple[str, ...] = field(default_factory=tuple)
    allow_anonymous: bool = False
    # Requests accepted at the same time (running + queued in the backend).
    # Anything above this gets a 429 instead of piling up without bound.
    max_inflight: int = 24
    # Upper bound and default for max_tokens, so one client cannot hold a
    # generation slot for minutes.
    max_tokens_cap: int = 512
    default_max_tokens: int = 256
    max_body_bytes: int = 64 * 1024
    # Longest silence tolerated from the backend, in seconds.
    upstream_read_timeout: float = 120.0

    def __post_init__(self) -> None:
        if not self.api_keys and not self.allow_anonymous:
            raise ValueError(
                "API_KEYS is empty. Set API_KEYS, or ALLOW_ANONYMOUS=true for local use."
            )
        if self.max_inflight < 1:
            raise ValueError("MAX_INFLIGHT must be >= 1")
        if self.default_max_tokens > self.max_tokens_cap:
            raise ValueError("DEFAULT_MAX_TOKENS cannot exceed MAX_TOKENS_CAP")

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            upstream_url=env.get("UPSTREAM_URL", cls.upstream_url).rstrip("/"),
            api_keys=_split(env.get("API_KEYS", "")),
            allow_anonymous=env.get("ALLOW_ANONYMOUS", "false").lower() == "true",
            max_inflight=int(env.get("MAX_INFLIGHT", cls.max_inflight)),
            max_tokens_cap=int(env.get("MAX_TOKENS_CAP", cls.max_tokens_cap)),
            default_max_tokens=int(env.get("DEFAULT_MAX_TOKENS", cls.default_max_tokens)),
            max_body_bytes=int(env.get("MAX_BODY_BYTES", cls.max_body_bytes)),
            upstream_read_timeout=float(
                env.get("UPSTREAM_READ_TIMEOUT", cls.upstream_read_timeout)
            ),
        )
