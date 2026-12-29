from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from shazamio.exceptions import RateLimited

from app.audio import AudioFormatError, decode_audio_chunk, pcm16_to_wav
from app.config import ALLOWED_GRIDS, Settings
from app.imaging import (
    MAX_COVER_BYTES,
    CoverCache,
    CoverCacheEntry,
    CoverDecodeError,
    CoverFetchError,
    FetchedCover,
    ProcessedCover,
    fetch_cover,
    process_cover,
    safe_cover_host,
)
from app.recognizer import (
    CoverCandidate,
    ItunesSearchError,
    extract_cover_candidates,
    recognize_audio,
    search_itunes_covers,
)


MIN_AUDIO_BYTES = 1024
SHAZAM_TIMEOUT_SECONDS = 20
MAX_CHUNK_SEQUENCE = 128
CHUNK_SESSION_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
RESULT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
RESULT_PAGE_BYTES = 12_288
AUTO_PAGE_THRESHOLD_BYTES = 24_576
logger = logging.getLogger(__name__)


class AudioTooLarge(Exception):
    pass


@dataclass
class ChunkSession:
    codec: str
    sample_rate: int
    updated_at: float
    chunks: dict[int, bytes] = field(default_factory=dict)


class ChunkSessionStore:
    def __init__(
        self,
        ttl_seconds: int,
        max_sessions: int,
        clock=time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._clock = clock
        self._sessions: dict[str, ChunkSession] = {}

    def prune(self) -> None:
        cutoff = self._clock() - self.ttl_seconds
        expired = [
            session_id
            for session_id, session in self._sessions.items()
            if session.updated_at <= cutoff
        ]
        for session_id in expired:
            del self._sessions[session_id]

    def get(self, session_id: str) -> ChunkSession | None:
        return self._sessions.get(session_id)

    def create(self, session_id: str, codec: str, sample_rate: int) -> ChunkSession:
        session = ChunkSession(codec, sample_rate, self._clock())
        self._sessions[session_id] = session
        return session

    def touch(self, session: ChunkSession) -> None:
        session.updated_at = self._clock()

    def pop(self, session_id: str) -> ChunkSession | None:
        return self._sessions.pop(session_id, None)

    def __len__(self) -> int:
        return len(self._sessions)


@dataclass(frozen=True)
class PendingResult:
    payload: bytes
    content_type: str
    created_at: float
    expires_at: float


class PendingResultStore:
    def __init__(
        self,
        ttl_seconds: int,
        max_results: int,
        clock=time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_results = max_results
        self._clock = clock
        self._results: dict[str, PendingResult] = {}

    def prune(self) -> None:
        now = self._clock()
        expired = [
            result_id
            for result_id, result in self._results.items()
            if result.expires_at <= now
        ]
        for result_id in expired:
            del self._results[result_id]

    def put(self, payload: bytes, content_type: str) -> str | None:
        self.prune()
        if len(self._results) >= self.max_results:
            return None
        now = self._clock()
        result_id = secrets.token_urlsafe(16)
        while result_id in self._results:
            result_id = secrets.token_urlsafe(16)
        self._results[result_id] = PendingResult(
            payload=payload,
            content_type=content_type,
            created_at=now,
            expires_at=now + self.ttl_seconds,
        )
        return result_id

    def get(self, result_id: str) -> PendingResult | None:
        self.prune()
        return self._results.get(result_id)

    def __len__(self) -> int:
        return len(self._results)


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


def _error(
    status_code: int,
    error: str,
    reason: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {"ok": False, "error": error}
    if reason is not None:
        body["reason"] = reason
    return JSONResponse(body, status_code=status_code, headers=headers)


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
    cover_source: str,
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
        "coverSource": cover_source,
        "grid": grid,
        "encoding": "rgb565be",
        "pixelBytes": len(processed.pixels_rgb565),
        "theme": processed.theme,
        "processingMs": processing_ms,
    }


async def _identify_audio(
    request: Request,
    audio_data: bytes,
    grid: int,
    saturation: float,
    contrast: float,
    response_mode: str,
    started: float,
) -> Response:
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
    shazam_candidates, album_title = extract_cover_candidates(track)
    if not track_id or not isinstance(title, str) or not isinstance(artist, str):
        return _error(404, "no_match")

    cache_key = (track_id, grid, saturation, contrast)
    selected = request.app.state.cover_cache.get(cache_key)
    if selected is None:
        last_failure: tuple[str, str] | None = None
        last_solid: CoverCacheEntry | None = None

        async def process_candidate(
            candidate: CoverCandidate,
        ) -> CoverCacheEntry | None:
            nonlocal last_failure, last_solid
            try:
                fetched_cover = await request.app.state.cover_fetcher(
                    candidate.url, max_bytes=MAX_COVER_BYTES
                )
            except CoverFetchError as exc:
                logger.warning(
                    "cover candidate skipped source=%s host=%s "
                    "status=%s exception=%s content_type=%s reason=fetch_failed",
                    candidate.source,
                    exc.host,
                    exc.status_code if exc.status_code is not None else "-",
                    exc.exception_class or "-",
                    exc.content_type,
                )
                last_failure = ("fetch", exc.reason)
                return None
            except Exception as exc:
                logger.warning(
                    "cover candidate skipped source=%s host=%s "
                    "status=- exception=%s reason=fetch_failed",
                    candidate.source,
                    safe_cover_host(candidate.url),
                    type(exc).__name__,
                )
                last_failure = ("fetch", "fetch_error")
                return None

            if isinstance(fetched_cover, bytes):
                fetched_cover = FetchedCover(
                    data=fetched_cover,
                    final_url=candidate.url,
                    content_type="unknown",
                    status_code=200,
                )
            if not isinstance(fetched_cover, FetchedCover):
                logger.warning(
                    "cover candidate skipped source=%s host=%s "
                    "status=- exception=TypeError reason=fetch_failed",
                    candidate.source,
                    safe_cover_host(candidate.url),
                )
                last_failure = ("fetch", "invalid_fetch_result")
                return None

            try:
                processed = await asyncio.to_thread(
                    process_cover,
                    fetched_cover.data,
                    grid,
                    saturation,
                    contrast,
                )
            except CoverDecodeError as exc:
                logger.warning(
                    "cover candidate skipped source=%s host=%s "
                    "status=%s exception=%s content_type=%s reason=decode_failed",
                    candidate.source,
                    safe_cover_host(fetched_cover.final_url),
                    fetched_cover.status_code,
                    exc.exception_class or "-",
                    fetched_cover.content_type,
                )
                last_failure = ("decode", exc.reason)
                return None
            except Exception as exc:
                logger.warning(
                    "cover candidate skipped source=%s host=%s "
                    "status=%s exception=%s content_type=%s reason=decode_failed",
                    candidate.source,
                    safe_cover_host(fetched_cover.final_url),
                    fetched_cover.status_code,
                    type(exc).__name__,
                    fetched_cover.content_type,
                )
                last_failure = ("decode", "processing_error")
                return None

            entry = CoverCacheEntry(
                processed=processed,
                cover_url=fetched_cover.final_url,
                cover_source=candidate.source,
            )
            if processed.blank_or_solid:
                logger.warning(
                    "cover candidate skipped source=%s host=%s "
                    "status=%s reason=blank_solid",
                    candidate.source,
                    safe_cover_host(fetched_cover.final_url),
                    fetched_cover.status_code,
                )
                last_solid = entry
                return None
            return entry

        for candidate in shazam_candidates:
            selected = await process_candidate(candidate)
            if selected is not None:
                break

        if selected is None:
            try:
                itunes_candidates = await request.app.state.itunes_searcher(
                    artist, title, album_title
                )
            except ItunesSearchError as exc:
                logger.warning(
                    "itunes search failed host=itunes.apple.com "
                    "exception=%s reason=%s",
                    exc.exception_class or "-",
                    exc.reason,
                )
                if last_failure is None:
                    last_failure = ("fetch", f"itunes_{exc.reason}")
                itunes_candidates = []
            except Exception as exc:
                logger.warning(
                    "itunes search failed host=itunes.apple.com "
                    "exception=%s reason=search_failed",
                    type(exc).__name__,
                )
                if last_failure is None:
                    last_failure = ("fetch", "itunes_search_failed")
                itunes_candidates = []

            for candidate in itunes_candidates:
                selected = await process_candidate(candidate)
                if selected is not None:
                    logger.info(
                        "itunes fallback selected host=%s",
                        safe_cover_host(candidate.url),
                    )
                    break

        if selected is None and last_solid is not None:
            selected = CoverCacheEntry(
                processed=last_solid.processed,
                cover_url=last_solid.cover_url,
                cover_source="shazam_fallback",
            )
            logger.warning(
                "solid cover fallback selected host=%s",
                safe_cover_host(last_solid.cover_url),
            )

        if selected is None:
            if last_failure is None:
                return _error(502, "cover_fetch_failed", "missing_cover_url")
            error, reason = last_failure
            return _error(
                502,
                "cover_decode_failed" if error == "decode" else "cover_fetch_failed",
                reason,
            )

        request.app.state.cover_cache.put(cache_key, selected)

    processed = selected.processed
    metadata = _metadata(
        track_id,
        title,
        artist,
        selected.cover_url,
        selected.cover_source,
        grid,
        processed,
        round((time.monotonic() - started) * 1000),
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


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="Pixel Cover API", docs_url=None, redoc_url=None)
    app.state.settings = settings or Settings.from_env()
    app.state.recognizer = recognize_audio
    app.state.cover_fetcher = fetch_cover
    app.state.itunes_searcher = search_itunes_covers
    app.state.cover_cache = CoverCache(app.state.settings.cover_cache_ttl_seconds)
    app.state.rate_limiter = SlidingWindowLimiter(
        app.state.settings.rate_limit_per_min
    )
    app.state.chunk_rate_limiter = SlidingWindowLimiter(120)
    app.state.result_rate_limiter = SlidingWindowLimiter(120)
    app.state.chunk_sessions = ChunkSessionStore(
        app.state.settings.chunk_session_ttl_seconds,
        app.state.settings.max_active_sessions,
    )
    app.state.pending_results = PendingResultStore(
        app.state.settings.result_ttl_seconds,
        app.state.settings.max_pending_results,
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

        return await _identify_audio(
            request,
            audio_data,
            grid,
            saturation,
            contrast,
            response_mode,
            started,
        )

    @app.post("/identify/chunk")
    async def identify_chunk(
        request: Request, _: None = Depends(require_auth)
    ) -> Response:
        headers = {"Connection": "close"}
        sessions: ChunkSessionStore = request.app.state.chunk_sessions
        sessions.prune()
        params = request.query_params
        session_id = params.get("session", "")
        if not CHUNK_SESSION_PATTERN.fullmatch(session_id):
            return _error(400, "invalid_session", headers=headers)

        try:
            seq = int(params["seq"])
            sample_rate = int(params.get("sampleRate", "16000"))
            final_value = int(params.get("final", "0"))
            total_value = params.get("total")
            total = int(total_value) if total_value is not None else None
            samples_value = params.get("samples")
            sample_count = int(samples_value) if samples_value is not None else None
        except (KeyError, ValueError):
            return _error(400, "invalid_chunk_params", headers=headers)

        if not 0 <= seq < MAX_CHUNK_SEQUENCE:
            return _error(400, "invalid_seq", headers=headers)
        if not 8_000 <= sample_rate <= 48_000:
            return _error(400, "invalid_sample_rate", headers=headers)
        if final_value not in {0, 1}:
            return _error(400, "invalid_final", headers=headers)
        is_final = final_value == 1
        if total is not None and not 1 <= total <= MAX_CHUNK_SEQUENCE:
            return _error(400, "invalid_total", headers=headers)
        if is_final:
            total = seq + 1 if total is None else total
            if seq >= total:
                return _error(400, "invalid_total", headers=headers)
        if sample_count is not None and not 1 <= sample_count <= (
            request.app.state.settings.max_audio_bytes // 2
        ):
            return _error(400, "invalid_samples", headers=headers)

        codec = params.get("codec", "ima_adpcm").lower()
        if codec not in {"ima_adpcm", "pcm16", "mulaw"}:
            return _error(400, "invalid_codec", headers=headers)
        response_mode = params.get("response", "binary").lower()
        if response_mode not in {"binary", "json", "png"}:
            return _error(400, "invalid_response", headers=headers)
        delivery = params.get("delivery", "inline").lower()
        if delivery not in {"inline", "paged", "auto"}:
            return _error(400, "invalid_delivery", headers=headers)
        try:
            grid = _parse_grid(
                params.get("grid"), request.app.state.settings.default_grid
            )
            saturation = _parse_adjustment(params.get("saturation"), 1.15)
            contrast = _parse_adjustment(params.get("contrast"), 1.08)
        except ValueError as exc:
            return _error(400, str(exc), headers=headers)

        current = sessions.get(session_id)
        if current is not None and (
            current.codec != codec or current.sample_rate != sample_rate
        ):
            return _error(400, "session_config_mismatch", headers=headers)
        if current is None and len(sessions) >= sessions.max_sessions:
            return _error(429, "too_many_sessions", headers=headers)
        if not request.app.state.chunk_rate_limiter.allow():
            return _error(429, "chunk_rate_limited", headers=headers)

        try:
            body = await _read_limited_body(
                request, request.app.state.settings.max_chunk_bytes
            )
        except AudioTooLarge:
            return _error(413, "chunk_too_large", headers=headers)
        try:
            decoded_chunk = decode_audio_chunk(body, codec, sample_count)
        except AudioFormatError:
            return _error(400, "invalid_audio_chunk", headers=headers)

        current = sessions.get(session_id)
        if current is not None and (
            current.codec != codec or current.sample_rate != sample_rate
        ):
            return _error(400, "session_config_mismatch", headers=headers)
        if current is None and len(sessions) >= sessions.max_sessions:
            return _error(429, "too_many_sessions", headers=headers)
        existing_size = (
            sum(
                len(chunk)
                for existing_seq, chunk in current.chunks.items()
                if existing_seq != seq
            )
            if current is not None
            else 0
        )
        if existing_size + len(decoded_chunk) > request.app.state.settings.max_audio_bytes:
            return _error(413, "audio_too_large", headers=headers)

        session = current or sessions.create(session_id, codec, sample_rate)
        session.chunks[seq] = decoded_chunk
        sessions.touch(session)

        if not is_final:
            return JSONResponse(
                {
                    "ok": True,
                    "session": session_id,
                    "seq": seq,
                    "receivedChunks": len(session.chunks),
                    "chunkBytes": len(body),
                },
                headers=headers,
            )

        assert total is not None
        if any(existing_seq >= total for existing_seq in session.chunks):
            return _error(400, "invalid_total", headers=headers)
        missing = [missing_seq for missing_seq in range(total) if missing_seq not in session.chunks]
        if missing:
            return JSONResponse(
                {"ok": False, "error": "missing_chunks", "missingSeqs": missing},
                status_code=400,
                headers=headers,
            )

        pcm_data = b"".join(session.chunks[index] for index in range(total))
        sessions.pop(session_id)
        try:
            wav_data = pcm16_to_wav(pcm_data, sample_rate)
        except AudioFormatError:
            return _error(400, "invalid_pcm16", headers=headers)
        response = await _identify_audio(
            request,
            wav_data,
            grid,
            saturation,
            contrast,
            response_mode,
            time.monotonic(),
        )
        if response.status_code == 200:
            payload = response.body
            content_type = response.headers.get(
                "content-type", "application/octet-stream"
            )
            should_page = delivery == "paged" or (
                delivery == "auto"
                and len(payload) > AUTO_PAGE_THRESHOLD_BYTES
            )
            if should_page:
                if len(payload) > request.app.state.settings.max_result_bytes:
                    return _error(413, "result_too_large", headers=headers)
                result_id = request.app.state.pending_results.put(
                    payload, content_type
                )
                if result_id is None:
                    return _error(503, "too_many_pending_results", headers=headers)
                return JSONResponse(
                    {
                        "ok": True,
                        "mode": "paged",
                        "resultId": result_id,
                        "totalBytes": len(payload),
                        "contentType": content_type,
                        "chunkBytes": RESULT_PAGE_BYTES,
                        "expiresIn": request.app.state.pending_results.ttl_seconds,
                    },
                    headers=headers,
                )
        response.headers["Connection"] = "close"
        return response

    @app.get("/identify/result")
    async def identify_result(
        request: Request, _: None = Depends(require_auth)
    ) -> Response:
        headers = {"Connection": "close"}
        params = request.query_params
        result_id = params.get("id", "")
        if not RESULT_ID_PATTERN.fullmatch(result_id):
            return _error(400, "invalid_result_id", headers=headers)
        try:
            offset = int(params["offset"])
            limit = int(params.get("limit", str(RESULT_PAGE_BYTES)))
        except (KeyError, ValueError):
            return _error(400, "invalid_result_params", headers=headers)
        if offset < 0:
            return _error(400, "invalid_offset", headers=headers)
        if not 1 <= limit <= request.app.state.settings.max_result_chunk_bytes:
            return _error(400, "invalid_limit", headers=headers)
        if not request.app.state.result_rate_limiter.allow():
            return _error(429, "result_rate_limited", headers=headers)

        result = request.app.state.pending_results.get(result_id)
        if result is None:
            return _error(404, "result_not_found", headers=headers)
        total_bytes = len(result.payload)
        if offset >= total_bytes:
            return _error(400, "invalid_offset", headers=headers)
        chunk = result.payload[offset : offset + limit]
        return Response(
            chunk,
            media_type="application/octet-stream",
            headers={
                **headers,
                "X-Total-Bytes": str(total_bytes),
                "X-Offset": str(offset),
                "X-Bytes": str(len(chunk)),
                "X-Done": "1" if offset + len(chunk) >= total_bytes else "0",
                "X-Original-Content-Type": result.content_type,
            },
        )

    return app


app = create_app()
