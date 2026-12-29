from __future__ import annotations

import asyncio
import hmac
import json
import math
import time
from collections import deque
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from shazamio.exceptions import RateLimited

from app.audio import AudioFormatError, pcm16_to_wav
from app.config import ALLOWED_GRIDS, Settings
from app.imaging import (
    MAX_COVER_BYTES,
    CoverCache,
    CoverError,
    ProcessedCover,
    extract_cover_url,
    fetch_cover,
    process_cover,
)
from app.recognizer import recognize_audio


MIN_AUDIO_BYTES = 1024
SHAZAM_TIMEOUT_SECONDS = 20


class AudioTooLarge(Exception):
    pass


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._requests: deque[float] = deque()

    def allow(self) -> bool:
        now = time.monotonic()
        while self._requests and self._requests[0] <= now - self.window_seconds:
            self._requests.popleft()
        if len(self._requests) >= self.limit:
            return False
        self._requests.append(now)
        return True


async def require_auth(request: Request) -> None:
    settings: Settings = request.app.state.settings
    if settings.allow_unauth:
        return
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
    expected = settings.api_token
    if not expected or not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="unauthorized")


async def _read_limited_body(request: Request, max_bytes: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise AudioTooLarge
        body.extend(chunk)
    return bytes(body)


def _error(status_code: int, error: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error}, status_code=status_code)


def _parse_grid(value: str | None, default: int) -> int:
    try:
        grid = default if value is None else int(value)
    except ValueError as exc:
        raise ValueError("invalid_grid") from exc
    if grid not in ALLOWED_GRIDS:
        raise ValueError("invalid_grid")
    return grid


def _parse_adjustment(value: str | None, default: float) -> float:
    try:
        adjustment = default if value is None else float(value)
    except ValueError as exc:
        raise ValueError("invalid_adjustment") from exc
    if not math.isfinite(adjustment):
        raise ValueError("invalid_adjustment")
    return min(2.0, max(0.5, adjustment))


def _is_upstream_rate_limited(error: Exception) -> bool:
    if isinstance(error, RateLimited):
        return True
    status = getattr(error, "status", None) or getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    response_status = getattr(response, "status_code", None)
    return status == 429 or response_status == 429


def _track_from_result(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    track = result.get("track")
    if not isinstance(track, dict) or not track:
        return None
    return track


def _metadata(
    track_id: str,
    title: str,
    artist: str,
    cover_url: str,
    grid: int,
    processed: ProcessedCover,
    processing_ms: int,
) -> dict[str, Any]:
    return {
        "ok": True,
        "trackId": track_id,
        "title": title,
        "artist": artist,
        "coverUrl": cover_url,
        "grid": grid,
        "encoding": "rgb565be",
        "pixelBytes": len(processed.pixels_rgb565),
        "theme": processed.theme,
        "processingMs": processing_ms,
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="Pixel Cover API", docs_url=None, redoc_url=None)
    app.state.settings = settings or Settings.from_env()
    app.state.recognizer = recognize_audio
    app.state.cover_fetcher = fetch_cover
    app.state.cover_cache = CoverCache(app.state.settings.cover_cache_ttl_seconds)
    app.state.rate_limiter = SlidingWindowLimiter(
        app.state.settings.rate_limit_per_min
    )

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"ok": True, "service": "pixel-cover-api"}

    @app.post("/debug/upload")
    async def debug_upload(
        request: Request, _: None = Depends(require_auth)
    ) -> JSONResponse:
        started = time.monotonic()
        try:
            body = await _read_limited_body(
                request, request.app.state.settings.max_audio_bytes
            )
        except AudioTooLarge:
            return _error(413, "audio_too_large")
        transfer_encoding = request.headers.get("transfer-encoding", "").lower()
        return JSONResponse(
            {
                "ok": True,
                "bytesReceived": len(body),
                "durationMs": round((time.monotonic() - started) * 1000),
                "chunked": "chunked" in transfer_encoding,
                "httpVersion": str(request.scope.get("http_version", "1.1")),
            }
        )

    @app.post("/identify")
    async def identify(
        request: Request, _: None = Depends(require_auth)
    ) -> Response:
        started = time.monotonic()
        params = request.query_params
        audio_format = params.get("format", "pcm16").lower()
        response_mode = params.get("response", "binary").lower()
        if audio_format not in {"pcm16", "auto"}:
            return _error(400, "invalid_format")
        if response_mode not in {"binary", "json", "png"}:
            return _error(400, "invalid_response")
        try:
            grid = _parse_grid(
                params.get("grid"), request.app.state.settings.default_grid
            )
            saturation = _parse_adjustment(params.get("saturation"), 1.15)
            contrast = _parse_adjustment(params.get("contrast"), 1.08)
        except ValueError as exc:
            return _error(400, str(exc))

        try:
            audio_data = await _read_limited_body(
                request, request.app.state.settings.max_audio_bytes
            )
        except AudioTooLarge:
            return _error(413, "audio_too_large")
        if len(audio_data) < MIN_AUDIO_BYTES:
            return _error(400, "audio_too_small")
        if audio_format == "pcm16":
            try:
                audio_data = pcm16_to_wav(audio_data)
            except AudioFormatError:
                return _error(400, "invalid_pcm16")

        if not request.app.state.rate_limiter.allow():
            return _error(429, "rate_limited")

        try:
            result = await asyncio.wait_for(
                request.app.state.recognizer(
                    audio_data, proxy=request.app.state.settings.shazam_proxy
                ),
                timeout=SHAZAM_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return _error(504, "upstream_timeout")
        except Exception as exc:
            if _is_upstream_rate_limited(exc):
                return _error(429, "rate_limited")
            return _error(502, "upstream_failure")

        track = _track_from_result(result)
        if track is None:
            return _error(404, "no_match")

        track_id = str(track.get("key") or track.get("id") or "")
        title = track.get("title")
        artist = track.get("subtitle") or track.get("artist")
        cover_url = extract_cover_url(track)
        if not track_id or not isinstance(title, str) or not isinstance(artist, str):
            return _error(404, "no_match")
        if not cover_url:
            return _error(502, "cover_unavailable")

        cache_key = (track_id, grid, saturation, contrast)
        processed = request.app.state.cover_cache.get(cache_key)
        if processed is None:
            try:
                cover_data = await request.app.state.cover_fetcher(
                    cover_url, max_bytes=MAX_COVER_BYTES
                )
                processed = await asyncio.to_thread(
                    process_cover, cover_data, grid, saturation, contrast
                )
            except CoverError:
                return _error(502, "cover_unavailable")
            except Exception:
                return _error(502, "cover_processing_failed")
            request.app.state.cover_cache.put(cache_key, processed)

        processing_ms = round((time.monotonic() - started) * 1000)
        metadata = _metadata(
            track_id, title, artist, cover_url, grid, processed, processing_ms
        )
        if response_mode == "json":
            return JSONResponse(metadata)
        if response_mode == "png":
            return Response(processed.preview_png, media_type="image/png")

        metadata_bytes = json.dumps(
            metadata, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if len(metadata_bytes) > 0xFFFFFFFF:
            return _error(502, "metadata_too_large")
        framed_payload = (
            b"PXCV"
            + b"\x01"
            + len(metadata_bytes).to_bytes(4, "big")
            + metadata_bytes
            + processed.pixels_rgb565
        )
        return Response(framed_payload, media_type="application/octet-stream")

    return app


app = create_app()
