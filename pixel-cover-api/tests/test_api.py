from __future__ import annotations

import io
import json
import wave

import httpx
import pytest
from PIL import Image
from shazamio.exceptions import RateLimited

from app.config import Settings
from app.main import create_app


TEST_TOKEN = "test-token"


def build_app(max_audio_bytes: int = 400_000):
    return create_app(
        Settings(
            api_token=TEST_TOKEN,
            max_audio_bytes=max_audio_bytes,
            rate_limit_per_min=30,
            default_grid=24,
        )
    )


@pytest.mark.asyncio
async def test_health_is_public_and_minimal() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app()), base_url="http://test"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "service": "pixel-cover-api"}


@pytest.mark.asyncio
async def test_debug_upload_requires_a_valid_token() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app()), base_url="http://test"
    ) as client:
        missing = await client.post("/debug/upload", content=b"audio")
        wrong = await client.post(
            "/debug/upload",
            content=b"audio",
            headers={"Authorization": "Bearer wrong"},
        )
    assert missing.status_code == 401
    assert wrong.status_code == 401


@pytest.mark.asyncio
async def test_protected_route_fails_closed_when_api_token_is_unset() -> None:
    app = create_app(
        Settings(
            api_token="",
            rate_limit_per_min=30,
            default_grid=24,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/debug/upload",
            content=b"audio",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_debug_upload_accepts_chunked_384kb_body() -> None:
    app = build_app()

    async def body_chunks():
        for _ in range(6):
            yield b"\x00" * 64_000

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/debug/upload",
            content=body_chunks(),
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 200
    assert response.json()["bytesReceived"] == 384_000
    assert response.json()["chunked"] is True
    assert response.json()["httpVersion"] == "1.1"


@pytest.mark.asyncio
async def test_debug_upload_rejects_body_over_configured_limit() -> None:
    app = build_app(max_audio_bytes=100_000)

    async def body_chunks():
        yield b"x" * 60_000
        yield b"x" * 40_001

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/debug/upload",
            content=body_chunks(),
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 413
    assert response.json()["error"] == "audio_too_large"


@pytest.mark.asyncio
async def test_identify_enforces_audio_limit_incrementally() -> None:
    app = build_app(max_audio_bytes=1024)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify",
            content=b"\x00" * 1025,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    assert response.status_code == 413


def test_pcm16_wrapper_produces_mono_16khz_16bit_wav() -> None:
    from app.audio import pcm16_to_wav

    wrapped = pcm16_to_wav(b"\x01\x00" * 160)
    with wave.open(io.BytesIO(wrapped), "rb") as wav_file:
        assert wav_file.getnchannels() == 1
        assert wav_file.getframerate() == 16_000
        assert wav_file.getsampwidth() == 2
        assert wav_file.getnframes() == 160


def _image_bytes() -> bytes:
    image = Image.new("RGB", (48, 48))
    for y in range(48):
        for x in range(48):
            if x < 16:
                color = (245, 20, 30)
            elif x < 32:
                color = (20, 40, 245)
            else:
                color = (0, 0, 0)
            image.putpixel((x, y), color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _install_mock_upstream(app) -> None:
    async def recognizer(audio_data: bytes, proxy: str | None = None):
        with wave.open(io.BytesIO(audio_data), "rb") as wav_file:
            assert wav_file.getframerate() == 16_000
        return {
            "track": {
                "key": "track-123",
                "title": "Title with Persian: سلام",
                "subtitle": "Artist",
                "images": {
                    "coverart": "https://art.example/200x200bb.jpg",
                    "coverarthq": "https://art.example/600x600bb.jpg",
                },
            }
        }

    async def fetcher(url: str, max_bytes: int):
        assert url == "https://art.example/600x600bb.jpg"
        assert max_bytes == 5 * 1024 * 1024
        return _image_bytes()

    app.state.recognizer = recognizer
    app.state.cover_fetcher = fetcher


@pytest.mark.asyncio
async def test_identify_binary_pxcv_frame_layout() -> None:
    app = build_app()
    _install_mock_upstream(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify?format=pcm16&grid=24",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    payload = response.content
    assert payload[:4] == b"PXCV"
    assert payload[4] == 0x01
    metadata_length = int.from_bytes(payload[5:9], "big")
    metadata_end = 9 + metadata_length
    metadata = json.loads(payload[9:metadata_end].decode("utf-8"))
    assert metadata["title"] == "Title with Persian: سلام"
    assert metadata["encoding"] == "rgb565be"
    assert metadata["pixelBytes"] == 24 * 24 * 2
    assert len(payload[metadata_end:]) == metadata["pixelBytes"]
    assert len(payload) == metadata_end + 24 * 24 * 2


@pytest.mark.asyncio
async def test_identify_can_return_png_preview() -> None:
    app = build_app()
    _install_mock_upstream(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify?format=pcm16&grid=24&response=png",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(response.content)) as preview:
        assert preview.size == (240, 320)


@pytest.mark.asyncio
async def test_identify_maps_shazam_rate_limit_to_429() -> None:
    app = build_app()

    async def rate_limited_recognizer(audio_data: bytes, proxy: str | None = None):
        raise RateLimited("upstream throttled")

    app.state.recognizer = rate_limited_recognizer
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 429
    assert response.json() == {"ok": False, "error": "rate_limited"}
