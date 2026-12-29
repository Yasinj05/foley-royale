from __future__ import annotations

import asyncio
import io
import json
import wave
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

import app.main as main_module
from app.config import Settings
from app.imaging import FetchedCover
from app.main import create_app


TOKEN = "chunk-test-token"


def _settings(**overrides) -> Settings:
    values = {
        "api_token": TOKEN,
        "max_audio_bytes": 1_048_576,
        "rate_limit_per_min": 12,
        "default_grid": 24,
        "max_chunk_bytes": 24_576,
        "chunk_session_ttl_seconds": 60,
        "max_active_sessions": 16,
    }
    values.update(overrides)
    return Settings(**values)


def test_chunk_settings_are_read_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("MAX_CHUNK_BYTES", "8192")
    monkeypatch.setenv("CHUNK_SESSION_TTL_SECONDS", "45")
    monkeypatch.setenv("MAX_ACTIVE_SESSIONS", "8")
    monkeypatch.setenv("RESULT_TTL_SECONDS", "75")
    monkeypatch.setenv("MAX_PENDING_RESULTS", "9")
    monkeypatch.setenv("MAX_RESULT_CHUNK_BYTES", "16384")
    monkeypatch.setenv("MAX_RESULT_BYTES", "400000")

    settings = Settings.from_env()

    assert settings.max_chunk_bytes == 8192
    assert settings.chunk_session_ttl_seconds == 45
    assert settings.max_active_sessions == 8
    assert settings.result_ttl_seconds == 75
    assert settings.max_pending_results == 9
    assert settings.max_result_chunk_bytes == 16384
    assert settings.max_result_bytes == 400000


def _app(settings: Settings | None = None, expected_rate: int = 16_000):
    app = create_app(settings or _settings())
    app.state.pcm_received = []

    async def recognizer(audio_data: bytes, proxy: str | None = None):
        with wave.open(io.BytesIO(audio_data), "rb") as wav_file:
            assert wav_file.getnchannels() == 1
            assert wav_file.getsampwidth() == 2
            assert wav_file.getframerate() == expected_rate
            app.state.pcm_received.append(wav_file.readframes(wav_file.getnframes()))
        return {
            "track": {
                "key": "chunk-track",
                "title": "Chunk Track",
                "subtitle": "Test Artist",
                "images": {"coverarthq": "https://art.example/cover.png"},
            }
        }

    image = Image.new("RGB", (24, 24))
    for y in range(24):
        for x in range(24):
            image.putpixel((x, y), (220, 30, 40) if x < 12 else (20, 50, 220))
    output = io.BytesIO()
    image.save(output, format="PNG")

    async def fetcher(url: str, max_bytes: int):
        return FetchedCover(output.getvalue(), url, "image/png", 200)

    async def no_itunes(artist: str, title: str, album: str | None = None):
        return []

    app.state.recognizer = recognizer
    app.state.cover_fetcher = fetcher
    app.state.itunes_searcher = no_itunes
    return app


def _headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _chunk_params(
    session: str,
    seq: int,
    *,
    final: int = 0,
    total: int | None = None,
    codec: str = "pcm16",
    sample_rate: int = 16_000,
    samples: int | None = None,
    response: str = "binary",
    grid: int = 24,
    delivery: str | None = None,
) -> dict[str, str]:
    params = {
        "session": session,
        "seq": str(seq),
        "codec": codec,
        "sampleRate": str(sample_rate),
        "final": str(final),
        "response": response,
        "grid": str(grid),
    }
    if total is not None:
        params["total"] = str(total)
    if samples is not None:
        params["samples"] = str(samples)
    if delivery is not None:
        params["delivery"] = delivery
    return params


@pytest.mark.asyncio
async def test_auto_pages_large_binary_result_and_matches_inline() -> None:
    app = _app()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        main_module, "time", SimpleNamespace(monotonic=lambda: 100.0)
    )
    pcm = b"\x10\x00" * 512

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            inline = await client.post(
                "/identify/chunk",
                params=_chunk_params(
                    "inline-result",
                    0,
                    final=1,
                    total=1,
                    grid=120,
                ),
                content=pcm,
                headers=_headers(),
            )
            paged = await client.post(
                "/identify/chunk",
                params=_chunk_params(
                    "paged-result",
                    0,
                    final=1,
                    total=1,
                    grid=120,
                    delivery="auto",
                ),
                content=pcm,
                headers=_headers(),
            )
            assert inline.status_code == paged.status_code == 200
            assert inline.content.startswith(b"PXCV")
            ticket = paged.json()
            assert paged.headers["connection"] == "close"
            assert ticket["mode"] == "paged"
            assert ticket["contentType"] == "application/octet-stream"
            assert ticket["expiresIn"] == 90
            assert ticket["chunkBytes"] == 12_288
            assembled = bytearray()
            for offset in range(0, ticket["totalBytes"], ticket["chunkBytes"]):
                part = await client.get(
                    "/identify/result",
                    params={
                        "id": ticket["resultId"],
                        "offset": offset,
                        "limit": ticket["chunkBytes"],
                    },
                    headers=_headers(),
                )
                assert part.status_code == 200
                assert part.headers["connection"] == "close"
                assert part.headers["content-type"] == "application/octet-stream"
                assembled.extend(part.content)
    finally:
        monkeypatch.undo()

    assert len(assembled) == ticket["totalBytes"]
    assert bytes(assembled) == inline.content


@pytest.mark.asyncio
async def test_paged_result_slices_are_idempotent_and_use_chunk_rate_limit(
    monkeypatch,
) -> None:
    app = _app(_settings(rate_limit_per_min=2))
    monkeypatch.setattr(
        main_module, "time", SimpleNamespace(monotonic=lambda: 100.0)
    )
    pcm = b"\x10\x00" * 512

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ticket_response = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "slice-rate-limit",
                0,
                final=1,
                total=1,
                grid=240,
                delivery="paged",
            ),
            content=pcm,
            headers=_headers(),
        )
        assert ticket_response.status_code == 200
        ticket = ticket_response.json()
        assert ticket["mode"] == "paged"
        inline = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "slice-rate-inline",
                0,
                final=1,
                total=1,
                grid=240,
            ),
            content=pcm,
            headers=_headers(),
        )
        assert inline.status_code == 200
        assert inline.content.startswith(b"PXCV")
        offsets = list(range(0, ticket["totalBytes"], ticket["chunkBytes"]))
        pieces: dict[int, bytes] = {}
        retried_piece = None
        for offset in [offsets[1], offsets[0], offsets[1], *offsets[2:]]:
            part = await client.get(
                "/identify/result",
                params={"id": ticket["resultId"], "offset": offset},
                headers=_headers(),
            )
            assert part.status_code == 200
            assert int(part.headers["x-total-bytes"]) == ticket["totalBytes"]
            assert int(part.headers["x-offset"]) == offset
            assert int(part.headers["x-bytes"]) == len(part.content)
            assert part.headers["x-original-content-type"] == "application/octet-stream"
            assert part.headers["x-done"] == (
                "1" if offset + len(part.content) == ticket["totalBytes"] else "0"
            )
            if offset in pieces:
                assert part.content == pieces[offset]
                retried_piece = part.content
            pieces[offset] = part.content

    assembled = b"".join(pieces[offset] for offset in offsets)
    assert len(offsets) == 10
    assert len(pieces) == len(offsets)
    assert len(assembled) == ticket["totalBytes"]
    assert retried_piece == pieces[offsets[1]]
    assert assembled == inline.content
    assert app.state.pcm_received == [pcm, pcm]


@pytest.mark.asyncio
async def test_auto_delivery_keeps_small_results_inline() -> None:
    app = _app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "auto-small",
                0,
                final=1,
                total=1,
                delivery="auto",
            ),
            content=b"\x10\x00" * 512,
            headers=_headers(),
        )

    assert response.status_code == 200
    assert response.content.startswith(b"PXCV")
    assert len(app.state.pending_results) == 0


@pytest.mark.asyncio
async def test_result_byte_cap_applies_only_to_paged_storage() -> None:
    app = _app(_settings(max_result_bytes=1000))
    pcm = b"\x10\x00" * 512
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        paged = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "oversized-result",
                0,
                final=1,
                total=1,
                delivery="paged",
            ),
            content=pcm,
            headers=_headers(),
        )
        inline = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "inline-over-limit",
                0,
                final=1,
                total=1,
            ),
            content=pcm,
            headers=_headers(),
        )

    assert paged.status_code == 413
    assert paged.json()["error"] == "result_too_large"
    assert inline.status_code == 200
    assert inline.content.startswith(b"PXCV")
    assert len(app.state.pending_results) == 0


@pytest.mark.asyncio
async def test_result_endpoint_auth_validation_and_expiry() -> None:
    app = _app(_settings(result_ttl_seconds=1))
    pcm = b"\x10\x00" * 512
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ticket_response = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "result-auth",
                0,
                final=1,
                total=1,
                delivery="paged",
            ),
            content=pcm,
            headers=_headers(),
        )
        ticket = ticket_response.json()
        result_id = ticket["resultId"]
        unauthorized = await client.get(
            "/identify/result", params={"id": result_id, "offset": 0}
        )
        invalid_id = await client.get(
            "/identify/result",
            params={"id": "not-a-valid-id", "offset": 0},
            headers=_headers(),
        )
        missing_offset = await client.get(
            "/identify/result",
            params={"id": result_id},
            headers=_headers(),
        )
        negative_offset = await client.get(
            "/identify/result",
            params={"id": result_id, "offset": -1},
            headers=_headers(),
        )
        outside_offset = await client.get(
            "/identify/result",
            params={"id": result_id, "offset": ticket["totalBytes"]},
            headers=_headers(),
        )
        zero_limit = await client.get(
            "/identify/result",
            params={"id": result_id, "offset": 0, "limit": 0},
            headers=_headers(),
        )
        oversized_limit = await client.get(
            "/identify/result",
            params={"id": result_id, "offset": 0, "limit": 24_577},
            headers=_headers(),
        )
        assert unauthorized.status_code == 401
        assert invalid_id.status_code == 400
        assert missing_offset.status_code == 400
        assert negative_offset.status_code == outside_offset.status_code == 400
        assert zero_limit.status_code == oversized_limit.status_code == 400
        await asyncio.sleep(1.05)
        expired = await client.get(
            "/identify/result",
            params={"id": result_id, "offset": 0},
            headers=_headers(),
        )

    assert expired.status_code == 404
    assert len(app.state.pending_results) == 0


@pytest.mark.asyncio
async def test_pending_result_capacity_prunes_expired_results() -> None:
    app = _app(
        _settings(
            result_ttl_seconds=1,
            max_pending_results=1,
        )
    )
    pcm = b"\x10\x00" * 512

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "pending-first",
                0,
                final=1,
                total=1,
                delivery="paged",
            ),
            content=pcm,
            headers=_headers(),
        )
        full = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "pending-full",
                0,
                final=1,
                total=1,
                delivery="paged",
            ),
            content=pcm,
            headers=_headers(),
        )
        assert first.status_code == 200
        assert full.status_code == 503
        await asyncio.sleep(1.05)
        after_expiry = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "pending-after-expiry",
                0,
                final=1,
                total=1,
                delivery="paged",
            ),
            content=pcm,
            headers=_headers(),
        )

    assert after_expiry.status_code == 200
    assert len(app.state.pending_results) == 1


@pytest.mark.asyncio
async def test_chunk_upload_is_out_of_order_and_retry_is_idempotent() -> None:
    app = _app()
    first = b"\x01\x00" * 100
    replacement = b"\x02\x00" * 100
    second = b"\x03\x00" * 100
    third = b"\x04\x00" * 312

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        out_of_order = await client.post(
            "/identify/chunk",
            params=_chunk_params("retry-session", 2),
            content=third,
            headers=_headers(),
        )
        initial = await client.post(
            "/identify/chunk",
            params=_chunk_params("retry-session", 0),
            content=first,
            headers=_headers(),
        )
        retried = await client.post(
            "/identify/chunk",
            params=_chunk_params("retry-session", 0),
            content=replacement,
            headers=_headers(),
        )
        final = await client.post(
            "/identify/chunk",
            params=_chunk_params("retry-session", 1, final=1, total=3),
            content=second,
            headers=_headers(),
        )

    assert out_of_order.status_code == initial.status_code == retried.status_code == 200
    assert out_of_order.headers["connection"] == "close"
    assert retried.json()["receivedChunks"] == 2
    assert final.status_code == 200
    assert app.state.pcm_received == [replacement + second + third]
    assert len(app.state.chunk_sessions) == 0


@pytest.mark.asyncio
async def test_missing_chunk_preserves_session_until_resend_completes_it() -> None:
    app = _app()
    chunks = [b"\x11\x00" * 256, b"\x22\x00" * 256, b"\x33\x00" * 256]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post(
            "/identify/chunk",
            params=_chunk_params("missing-session", 0),
            content=chunks[0],
            headers=_headers(),
        )
        missing = await client.post(
            "/identify/chunk",
            params=_chunk_params("missing-session", 2, final=1, total=3),
            content=chunks[2],
            headers=_headers(),
        )
        assert len(app.state.chunk_sessions) == 1
        resent = await client.post(
            "/identify/chunk",
            params=_chunk_params("missing-session", 1),
            content=chunks[1],
            headers=_headers(),
        )
        complete = await client.post(
            "/identify/chunk",
            params=_chunk_params("missing-session", 2, final=1, total=3),
            content=chunks[2],
            headers=_headers(),
        )

    assert missing.status_code == 400
    assert missing.json() == {
        "ok": False,
        "error": "missing_chunks",
        "missingSeqs": [1],
    }
    assert missing.headers["connection"] == "close"
    assert resent.status_code == complete.status_code == 200
    assert app.state.pcm_received == [b"".join(chunks)]
    assert len(app.state.chunk_sessions) == 0


@pytest.mark.asyncio
async def test_eight_chunks_only_consume_one_recognition_rate_limit() -> None:
    app = _app(_settings(rate_limit_per_min=1))
    chunks = [bytes([index, 0]) * 128 for index in range(8)]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = []
        for seq, chunk in enumerate(chunks):
            responses.append(
                await client.post(
                    "/identify/chunk",
                    params=_chunk_params(
                        "eight-chunks",
                        seq,
                        final=int(seq == 7),
                        total=8 if seq == 7 else None,
                    ),
                    content=chunk,
                    headers=_headers(),
                )
            )

    assert [response.status_code for response in responses] == [200] * 8
    assert responses[-1].content[:4] == b"PXCV"
    assert len(app.state.pcm_received) == 1


@pytest.mark.asyncio
async def test_chunk_endpoint_rejects_bad_auth_session_and_oversized_body() -> None:
    app = _app(_settings(max_chunk_bytes=16))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        unauthorized = await client.post(
            "/identify/chunk",
            params=_chunk_params("valid-session", 0),
            content=b"\x00\x00",
        )
        invalid_session = await client.post(
            "/identify/chunk",
            params=_chunk_params("short", 0),
            content=b"\x00\x00",
            headers=_headers(),
        )
        oversized = await client.post(
            "/identify/chunk",
            params=_chunk_params("large-session", 0),
            content=b"\x00" * 18,
            headers=_headers(),
        )

    assert unauthorized.status_code == 401
    assert invalid_session.status_code == 400
    assert oversized.status_code == 413
    assert oversized.headers["connection"] == "close"
    assert len(app.state.chunk_sessions) == 0


@pytest.mark.asyncio
async def test_decoded_audio_limit_and_active_session_limit_are_enforced() -> None:
    app = _app(
        _settings(
            max_audio_bytes=1024,
            max_active_sessions=1,
        )
    )
    chunk = b"\x44\x00" * 300

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post(
            "/identify/chunk",
            params=_chunk_params("bounded-one", 0),
            content=chunk,
            headers=_headers(),
        )
        too_much_audio = await client.post(
            "/identify/chunk",
            params=_chunk_params("bounded-one", 1),
            content=chunk,
            headers=_headers(),
        )
        too_many_sessions = await client.post(
            "/identify/chunk",
            params=_chunk_params("bounded-two", 0),
            content=b"\x22\x00" * 10,
            headers=_headers(),
        )

    assert first.status_code == 200
    assert too_much_audio.status_code == 413
    assert too_many_sessions.status_code == 429
    assert set(app.state.chunk_sessions._sessions) == {"bounded-one"}
    assert set(app.state.chunk_sessions.get("bounded-one").chunks) == {0}


@pytest.mark.asyncio
async def test_chunk_session_mismatch_expiry_and_final_cleanup() -> None:
    app = _app(_settings(chunk_session_ttl_seconds=1))
    now = [0.0]
    app.state.chunk_sessions._clock = lambda: now[0]
    chunk = b"\x55\x00" * 16

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post(
            "/identify/chunk",
            params=_chunk_params("expires-soon", 0),
            content=chunk,
            headers=_headers(),
        )
        mismatch = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "expires-soon", 1, codec="mulaw", sample_rate=8_000
            ),
            content=b"\xff" * 16,
            headers=_headers(),
        )
        now[0] = 2.0
        after_expiry = await client.post(
            "/identify/chunk",
            params=_chunk_params("new-session", 0),
            content=chunk,
            headers=_headers(),
        )

    assert first.status_code == 200
    assert mismatch.status_code == 400
    assert mismatch.json()["error"] == "session_config_mismatch"
    assert after_expiry.status_code == 200
    assert "expires-soon" not in app.state.chunk_sessions._sessions
    assert set(app.state.chunk_sessions._sessions) == {"new-session"}


@pytest.mark.asyncio
async def test_chunk_codecs_validate_samples_and_honor_sample_rate() -> None:
    from app.audio import encode_mulaw

    app = _app(expected_rate=8_000)
    pcm = b"\x00\x00" * 512
    mulaw = encode_mulaw(pcm)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "sample-rate", 0, final=1, total=1, sample_rate=8_000
            ),
            content=pcm,
            headers=_headers(),
        )
        mulaw_response = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "mulaw-sample-rate",
                0,
                final=1,
                total=1,
                codec="mulaw",
                sample_rate=8_000,
                samples=512,
            ),
            content=mulaw,
            headers=_headers(),
        )
        malformed = await client.post(
            "/identify/chunk",
            params=_chunk_params("bad-audio", 0, codec="ima_adpcm"),
            content=b"\x00\x00\x00",
            headers=_headers(),
        )

    assert response.status_code == 200
    assert mulaw_response.status_code == 200
    assert len(app.state.pcm_received[1]) == 512 * 2
    assert malformed.status_code == 400
    assert malformed.json()["error"] == "invalid_audio_chunk"
    assert len(app.state.chunk_sessions) == 0


@pytest.mark.asyncio
async def test_ima_sample_count_trims_padded_nibble_before_wav_wrapping() -> None:
    from app.audio import encode_ima_adpcm_chunk

    app = _app()
    pcm = b"\x00\x00" * 512
    encoded = encode_ima_adpcm_chunk(pcm)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify/chunk",
            params=_chunk_params(
                "ima-sample-count",
                0,
                final=1,
                total=1,
                codec="ima_adpcm",
                samples=512,
            ),
            content=encoded,
            headers=_headers(),
        )

    assert response.status_code == 200
    assert len(app.state.pcm_received[0]) == 512 * 2


@pytest.mark.asyncio
async def test_chunk_response_modes_reuse_identify_pipeline() -> None:
    app = _app()
    pcm = b"\x10\x00" * 512

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for mode in ("binary", "json", "png"):
            direct = await client.post(
                f"/identify?format=pcm16&grid=24&response={mode}",
                content=pcm,
                headers=_headers(),
            )
            chunked = await client.post(
                "/identify/chunk",
                params=_chunk_params(
                    f"mode-{mode}",
                    0,
                    final=1,
                    total=1,
                    response=mode,
                    samples=512 if mode == "binary" else None,
                ),
                content=pcm,
                headers=_headers(),
            )
            assert direct.status_code == chunked.status_code == 200
            if mode == "binary":
                direct_length = int.from_bytes(direct.content[5:9], "big")
                chunked_length = int.from_bytes(chunked.content[5:9], "big")
                assert direct.content[:5] == chunked.content[:5] == b"PXCV\x01"
                direct_metadata = json.loads(
                    direct.content[9 : 9 + direct_length].decode("utf-8")
                )
                chunked_metadata = json.loads(
                    chunked.content[9 : 9 + chunked_length].decode("utf-8")
                )
                assert direct_metadata["trackId"] == chunked_metadata["trackId"]
                assert direct.content[9 + direct_length :] == chunked.content[
                    9 + chunked_length :
                ]
            elif mode == "json":
                assert direct.json()["trackId"] == chunked.json()["trackId"]
                assert direct.json()["theme"] == chunked.json()["theme"]
            else:
                assert direct.headers["content-type"] == "image/png"
                assert chunked.headers["content-type"] == "image/png"
                assert Image.open(io.BytesIO(chunked.content)).size == (240, 320)
                assert direct.content == chunked.content
