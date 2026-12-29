from __future__ import annotations

import io
import json
import wave

import httpx
import pytest
from PIL import Image
from shazamio.exceptions import RateLimited

from app.config import Settings
from app.imaging import CoverFetchError, FetchedCover, fetch_cover
from app.main import create_app
from app.recognizer import CoverCandidate, search_itunes_covers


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


def _image_bytes_for_mode(mode: str) -> bytes:
    if mode == "L":
        image = Image.new("L", (48, 48))
        for y in range(48):
            for x in range(48):
                image.putpixel((x, y), 40 + ((x * 3 + y * 2) % 190))
    else:
        image_mode = "RGBA" if mode == "RGBA" else "RGB"
        image = Image.new(image_mode, (48, 48))
        for y in range(48):
            for x in range(48):
                if x < 16:
                    color = (20, 180, 230)
                elif x < 32:
                    color = (230, 160, 20)
                else:
                    color = (90, 30, 160)
                if mode == "RGBA":
                    alpha = 0 if y < 8 else 128 if y < 24 else 255
                    image.putpixel((x, y), (*color, alpha))
                else:
                    image.putpixel((x, y), color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _solid_image_bytes(color: tuple[int, int, int]) -> bytes:
    image = Image.new("RGB", (48, 48), color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _black_jpeg_bytes() -> bytes:
    image = Image.new("RGB", (800, 800), (0, 0, 0))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def _install_mock_upstream(app, cover_data: bytes | None = None) -> None:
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
        assert url in {
            "https://art.example/600x600bb.jpg",
            "https://art.example/200x200bb.jpg",
        }
        assert max_bytes == 5 * 1024 * 1024
        return FetchedCover(
            data=cover_data if cover_data is not None else _image_bytes(),
            final_url=url,
            content_type="image/png",
            status_code=200,
        )

    app.state.recognizer = recognizer
    app.state.cover_fetcher = fetcher
    app.state.itunes_searcher = no_itunes_matches


async def no_itunes_matches(artist: str, title: str, album: str | None = None):
    return []


@pytest.mark.asyncio
async def test_solid_shazam_cover_is_explicit_fallback_when_no_itunes_match() -> None:
    app = build_app()
    _install_mock_upstream(app)

    async def blank_fetcher(url: str, max_bytes: int):
        return FetchedCover(
            data=_solid_image_bytes((0, 0, 0)),
            final_url=url,
            content_type="image/png",
            status_code=200,
        )

    app.state.cover_fetcher = blank_fetcher
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify?format=pcm16&grid=24",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 200
    metadata_length = int.from_bytes(response.content[5:9], "big")
    metadata = json.loads(response.content[9 : 9 + metadata_length].decode("utf-8"))
    assert metadata["coverSource"] == "shazam_fallback"
    assert len(app.state.cover_cache._items) == 1
    cached = next(iter(app.state.cover_cache._items.values()))[1]
    assert cached.cover_source == "shazam_fallback"
    assert cached.processed.blank_or_solid


def _bad_news_track() -> dict:
    return {
        "key": "bad-news-123",
        "title": "Bad News",
        "subtitle": "Kanye West",
        "images": {
            "coverarthq": "https://art.example/pr_source.png/800x800cc.jpg",
            "background": "https://art.example/artist-background.jpg",
        },
        "sections": [
            {
                "type": "SONG",
                "metadata": [{"title": "Album", "text": "808s & Heartbreak"}],
            }
        ],
    }


def _bad_news_itunes_results() -> dict:
    return {
        "results": [
            {
                "artistName": "Rihanna",
                "trackName": "FourFiveSeconds",
                "collectionName": "FourFiveSeconds - Single",
                "artworkUrl100": "https://art.example/unrelated/100x100bb.jpg",
            },
            {
                "artistName": "Kanye West",
                "trackName": "Praise God",
                "collectionName": "Donda",
                "artworkUrl100": "https://art.example/unrelated-2/100x100bb.jpg",
            },
            {
                "artistName": "Kanye West",
                "trackName": "Bad News",
                "collectionName": "Other Album",
                "artworkUrl100": "https://art.example/other/100x100bb.jpg",
            },
            {
                "artistName": "KANYE-WEST",
                "trackName": "Bad-News!",
                "collectionName": "808s & Heartbreak",
                "artworkUrl100": "https://art.example/808s/100x100bb.jpg",
            },
        ]
    }


def _install_bad_news_recognizer(app) -> None:
    async def recognizer(audio_data: bytes, proxy: str | None = None):
        return {"track": _bad_news_track()}

    app.state.recognizer = recognizer


@pytest.mark.asyncio
async def test_black_shazam_art_falls_back_to_matching_itunes_cover() -> None:
    app = build_app()
    _install_bad_news_recognizer(app)
    itunes_requests: list[httpx.Request] = []
    fetched_urls: list[str] = []

    def itunes_handler(request: httpx.Request) -> httpx.Response:
        itunes_requests.append(request)
        return httpx.Response(200, json=_bad_news_itunes_results(), request=request)

    async def itunes_searcher(artist: str, title: str, album: str | None = None):
        return await search_itunes_covers(
            artist,
            title,
            album,
            transport=httpx.MockTransport(itunes_handler),
        )

    async def cover_fetcher(url: str, max_bytes: int):
        fetched_urls.append(url)
        if "pr_source.png" in url or "artist-background" in url:
            data, content_type = _black_jpeg_bytes(), "image/jpeg"
        elif "/808s/" in url:
            data, content_type = _image_bytes(), "image/png"
        else:
            raise AssertionError(f"unrelated artwork candidate was fetched: {url}")
        return FetchedCover(data, url, content_type, 200)

    app.state.itunes_searcher = itunes_searcher
    app.state.cover_fetcher = cover_fetcher
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        binary = await client.post(
            "/identify?format=pcm16&grid=24&response=binary",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
        metadata_length = int.from_bytes(binary.content[5:9], "big")
        metadata_end = 9 + metadata_length
        metadata = json.loads(binary.content[9:metadata_end].decode("utf-8"))
        pixels = binary.content[metadata_end:]
        json_response = await client.post(
            "/identify?format=pcm16&grid=24&response=json",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert binary.status_code == 200
    assert metadata["coverSource"] == "itunes"
    assert metadata["coverUrl"] == "https://art.example/808s/600x600bb.jpg"
    assert any(pixels)
    assert metadata["theme"]["accent"] not in {"#ff4b6e", "#4691ff"}
    assert len(itunes_requests) == 1
    assert itunes_requests[0].url.params["term"] == "Kanye West Bad News"
    assert itunes_requests[0].url.params["entity"] == "song"
    assert itunes_requests[0].url.params["limit"] == "5"
    assert itunes_requests[0].url.params["media"] == "music"
    assert "unrelated" not in " ".join(fetched_urls)
    assert json_response.status_code == 200
    assert json_response.json()["coverSource"] == "itunes"
    cached = next(iter(app.state.cover_cache._items.values()))[1]
    assert cached.cover_source == "itunes"
    assert not cached.processed.blank_or_solid


@pytest.mark.parametrize("first_result", ["blank", "fetch_failed"])
@pytest.mark.asyncio
async def test_itunes_fallback_continues_after_bad_first_match(
    first_result: str,
) -> None:
    app = build_app()
    _install_bad_news_recognizer(app)
    fetched_urls: list[str] = []

    async def itunes_searcher(artist: str, title: str, album: str | None = None):
        return [
            CoverCandidate("https://art.example/808s/600x600bb.jpg", "itunes"),
            CoverCandidate("https://art.example/other/600x600bb.jpg", "itunes"),
        ]

    async def cover_fetcher(url: str, max_bytes: int):
        fetched_urls.append(url)
        if "/808s/" in url and first_result == "fetch_failed":
            raise CoverFetchError(
                "http_503",
                host="art.example",
                status_code=503,
                content_type="image/jpeg",
            )
        data = (
            _solid_image_bytes((0, 0, 0))
            if "/808s/" in url
            or "artist-background" in url
            or "pr_source.png" in url
            else _image_bytes()
        )
        return FetchedCover(data, url, "image/png", 200)

    app.state.itunes_searcher = itunes_searcher
    app.state.cover_fetcher = cover_fetcher
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify?format=pcm16&grid=24&response=json",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 200
    assert response.json()["coverSource"] == "itunes"
    assert response.json()["coverUrl"] == "https://art.example/other/600x600bb.jpg"
    assert fetched_urls == [
        "https://art.example/pr_source.png/800x800cc.jpg",
        "https://art.example/artist-background.jpg",
        "https://art.example/808s/600x600bb.jpg",
        "https://art.example/other/600x600bb.jpg",
    ]
    cached = next(iter(app.state.cover_cache._items.values()))[1]
    assert cached.cover_url == "https://art.example/other/600x600bb.jpg"
    assert not cached.processed.blank_or_solid


@pytest.mark.parametrize("image_mode", ["RGB", "RGBA", "L"])
@pytest.mark.asyncio
async def test_nonblack_modes_produce_art_in_png_and_binary(
    image_mode: str,
) -> None:
    app = build_app()
    _install_mock_upstream(app, cover_data=_image_bytes_for_mode(image_mode))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        binary = await client.post(
            "/identify?format=pcm16&grid=24&response=binary",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )
        png = await client.post(
            "/identify?format=pcm16&grid=24&response=png",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert binary.status_code == 200
    metadata_length = int.from_bytes(binary.content[5:9], "big")
    metadata_end = 9 + metadata_length
    metadata = json.loads(binary.content[9:metadata_end].decode("utf-8"))
    pixel_bytes = binary.content[metadata_end:]
    assert len(pixel_bytes) == 24 * 24 * 2
    assert any(pixel_bytes)
    assert len({pixel_bytes[index : index + 2] for index in range(0, len(pixel_bytes), 2)}) > 1
    assert metadata["theme"]["accent"] not in {"#ff4b6e", "#4691ff"}
    assert metadata["theme"]["secondary"] not in {"#ff4b6e", "#4691ff"}

    assert png.status_code == 200
    with Image.open(io.BytesIO(png.content)) as preview:
        assert preview.size == (240, 320)
        assert any(
            preview.crop((0, 0, 240, 240)).getextrema()[channel][1] > 0
            for channel in range(3)
        )
        assert preview.getpixel((37, 277)) != (255, 75, 110)
        assert preview.getpixel((89, 277)) != (70, 145, 255)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(403, "http_403"), (404, "http_404"), ("timeout", "timeout")],
)
@pytest.mark.asyncio
async def test_cover_fetch_failures_return_safe_502_and_are_not_cached(
    failure: int | str,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = build_app()
    _install_mock_upstream(app)

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("upstream timeout", request=request)
        return httpx.Response(
            int(failure),
            headers={"Content-Type": "text/html; charset=utf-8"},
            request=request,
        )

    async def failing_fetcher(url: str, max_bytes: int):
        return await fetch_cover(
            url,
            max_bytes=max_bytes,
            transport=httpx.MockTransport(handler),
        )

    app.state.cover_fetcher = failing_fetcher
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify?format=pcm16&grid=24",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 502
    assert response.json() == {
        "ok": False,
        "error": "cover_fetch_failed",
        "reason": reason,
    }
    assert len(app.state.cover_cache._items) == 0
    assert "art.example" in caplog.text
    assert TEST_TOKEN not in caplog.text
    assert "600x600bb.jpg" not in caplog.text
    if failure == "timeout":
        assert "exception=ReadTimeout" in caplog.text
    else:
        assert f"status={failure}" in caplog.text
        assert "content_type=text/html" in caplog.text


@pytest.mark.asyncio
async def test_invalid_image_bytes_return_decode_error_and_are_not_cached(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = build_app()
    _install_mock_upstream(app, cover_data=b"not an image")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/identify?format=pcm16&grid=24",
            content=b"\x00\x00" * 512,
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
        )

    assert response.status_code == 502
    assert response.json() == {
        "ok": False,
        "error": "cover_decode_failed",
        "reason": "invalid_image",
    }
    assert len(app.state.cover_cache._items) == 0
    assert "host=art.example" in caplog.text
    assert "content_type=image/png" in caplog.text
    assert TEST_TOKEN not in caplog.text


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
    assert metadata["coverSource"] == "shazam"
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
