from __future__ import annotations

import os
from dataclasses import dataclass


ALLOWED_GRIDS = frozenset({24, 32, 40, 48, 60, 80, 120, 240})


def _read_int(name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    try:
        value = default if raw is None else int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} is outside its allowed range")
    return value


@dataclass(frozen=True)
class Settings:
    port: int = 8000
    api_token: str = ""
    allow_unauth: bool = False
    shazam_proxy: str | None = None
    max_audio_bytes: int = 1_048_576
    rate_limit_per_min: int = 12
    default_grid: int = 48
    cover_cache_ttl_seconds: int = 3600
    max_chunk_bytes: int = 24_576
    chunk_session_ttl_seconds: int = 60
    max_active_sessions: int = 16
    result_ttl_seconds: int = 90
    max_pending_results: int = 16
    max_result_chunk_bytes: int = 24_576
    max_result_bytes: int = 512_000

    @classmethod
    def from_env(cls) -> Settings:
        default_grid = _read_int("DEFAULT_GRID", 48, 1)
        if default_grid not in ALLOWED_GRIDS:
            raise ValueError("DEFAULT_GRID must be one of the supported grid sizes")
        proxy = os.getenv("SHAZAM_PROXY", "").strip()
        return cls(
            port=_read_int("PORT", 8000, 1, 65535),
            api_token=os.getenv("API_TOKEN", ""),
            allow_unauth=os.getenv("ALLOW_UNAUTH") == "1",
            shazam_proxy=proxy or None,
            max_audio_bytes=_read_int("MAX_AUDIO_BYTES", 1_048_576, 1),
            rate_limit_per_min=_read_int("RATE_LIMIT_PER_MIN", 12, 1),
            default_grid=default_grid,
            cover_cache_ttl_seconds=_read_int("COVER_CACHE_TTL_SECONDS", 3600, 1),
            max_chunk_bytes=_read_int("MAX_CHUNK_BYTES", 24_576, 4),
            chunk_session_ttl_seconds=_read_int(
                "CHUNK_SESSION_TTL_SECONDS", 60, 1
            ),
            max_active_sessions=_read_int("MAX_ACTIVE_SESSIONS", 16, 1),
            result_ttl_seconds=_read_int("RESULT_TTL_SECONDS", 90, 1),
            max_pending_results=_read_int("MAX_PENDING_RESULTS", 16, 1),
            max_result_chunk_bytes=_read_int(
                "MAX_RESULT_CHUNK_BYTES", 24_576, 12_288
            ),
            max_result_bytes=_read_int("MAX_RESULT_BYTES", 512_000, 1),
        )
