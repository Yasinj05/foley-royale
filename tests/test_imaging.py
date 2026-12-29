from __future__ import annotations

import io
import re

import httpx
import pytest
from PIL import Image

from app.imaging import (
    ARTWORK_USER_AGENT,
    CoverFetchError,
    extract_theme,
    fetch_cover,
    is_blank_or_solid_cover,
    process_cover,
)


THEME_KEYS = {"bg", "barBg", "accent", "secondary", "text"}


def _assert_valid_theme(theme: dict[str, str]) -> None:
    assert set(theme) == THEME_KEYS
    assert all(re.fullmatch(r"#[0-9a-f]{6}", color) for color in theme.values())


def _distance(first: str, second: str) -> float:
    first_rgb = tuple(int(first[index : index + 2], 16) for index in (1, 3, 5))
    second_rgb = tuple(int(second[index : index + 2], 16) for index in (1, 3, 5))
    return sum((a - b) ** 2 for a, b in zip(first_rgb, second_rgb, strict=True)) ** 0.5


def test_extract_theme_handles_monochrome_cover() -> None:
    theme = extract_theme(Image.new("RGB", (24, 24), (96, 96, 96)))
    _assert_valid_theme(theme)
    assert _distance(theme["bg"], theme["accent"]) >= 70
    assert _distance(theme["secondary"], theme["accent"]) >= 70


def test_extract_theme_handles_red_blue_and_black_cover() -> None:
    image = Image.new("RGB", (24, 24))
    for y in range(24):
        for x in range(24):
            color = (255, 0, 0) if x < 8 else (0, 0, 255) if x < 16 else (0, 0, 0)
            image.putpixel((x, y), color)
    theme = extract_theme(image)
    _assert_valid_theme(theme)
    assert _distance(theme["bg"], theme["accent"]) >= 55
    assert _distance(theme["secondary"], theme["accent"]) >= 55
    assert _distance(theme["secondary"], theme["bg"]) >= 55


def test_rgb565_pixels_are_big_endian() -> None:
    image = Image.new("RGB", (4, 4), (255, 0, 0))
    output = io.BytesIO()
    image.save(output, format="PNG")

    cover = process_cover(output.getvalue(), grid=24, saturation=1.0, contrast=1.0)
    assert cover.pixels_rgb565[:2] == b"\xf8\x00"
    assert len(cover.pixels_rgb565) == 24 * 24 * 2


@pytest.mark.parametrize(
    ("mode", "color"),
    [
        ("RGB", (20, 180, 230)),
        ("RGBA", (20, 180, 230, 160)),
        ("L", 120),
        ("RGB", (1, 2, 3)),
        ("RGBA", (1, 2, 3, 255)),
        ("L", 1),
    ],
)
def test_nonblack_image_modes_keep_nonblack_pixels(
    mode: str, color: tuple[int, ...] | int
) -> None:
    image = Image.new(mode, (24, 24), color)
    if mode == "RGBA":
        image.putpixel((0, 0), (0, 0, 0, 0))
    output = io.BytesIO()
    image.save(output, format="PNG")

    cover = process_cover(output.getvalue(), grid=24, saturation=1.15, contrast=1.08)
    assert any(cover.pixels_rgb565)
    _assert_valid_theme(cover.theme)
    assert cover.theme["accent"] not in {"#ff4b6e", "#4691ff"}
    assert cover.theme["secondary"] not in {"#ff4b6e", "#4691ff"}


@pytest.mark.parametrize("color", [(0, 0, 0), (255, 255, 255), (40, 40, 40)])
def test_blank_or_solid_cover_detects_placeholder_colors(
    color: tuple[int, int, int],
) -> None:
    assert is_blank_or_solid_cover(Image.new("RGB", (24, 24), color))


def test_blank_or_solid_cover_keeps_dark_detailed_artwork() -> None:
    image = Image.new("RGB", (24, 24), (3, 5, 10))
    for y in range(5, 19):
        for x in range(7, 17):
            image.putpixel((x, y), (140 + x * 4, 25 + y * 5, 65 + x * 3))

    assert not is_blank_or_solid_cover(image)


def _encoded_color_image() -> bytes:
    image = Image.new("RGB", (8, 8), (40, 160, 220))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@pytest.mark.asyncio
async def test_fetch_cover_follows_redirects_and_sends_user_agent() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "art.example":
            return httpx.Response(
                302,
                headers={"Location": "https://cdn.example/cover.png"},
                request=request,
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png"},
            content=_encoded_color_image(),
            request=request,
        )

    fetched = await fetch_cover(
        "https://art.example/cover",
        transport=httpx.MockTransport(handler),
    )

    assert fetched.final_url == "https://cdn.example/cover.png"
    assert fetched.content_type == "image/png"
    assert fetched.data == _encoded_color_image()
    assert [request.url.host for request in requests] == [
        "art.example",
        "cdn.example",
    ]
    assert all(
        request.headers["user-agent"] == ARTWORK_USER_AGENT for request in requests
    )


@pytest.mark.parametrize(
    ("status_code", "reason"),
    [(403, "http_403"), (404, "http_404")],
)
@pytest.mark.asyncio
async def test_fetch_cover_reports_http_status_safely(
    status_code: int, reason: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={"Content-Type": "text/html; charset=utf-8"},
            request=request,
        )

    with pytest.raises(CoverFetchError) as error:
        await fetch_cover(
            "https://art.example/private/path?token=not-for-logs",
            transport=httpx.MockTransport(handler),
        )
    assert error.value.reason == reason
    assert error.value.status_code == status_code
    assert error.value.content_type == "text/html"
    assert "token=" not in str(error.value)


@pytest.mark.asyncio
async def test_fetch_cover_maps_timeout_to_safe_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(CoverFetchError) as error:
        await fetch_cover(
            "https://art.example/cover",
            transport=httpx.MockTransport(handler),
        )
    assert error.value.reason == "timeout"
    assert error.value.exception_class == "ReadTimeout"


@pytest.mark.asyncio
async def test_fetch_cover_rejects_unsafe_redirect_before_following() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://127.0.0.1/private"},
            request=request,
        )

    with pytest.raises(CoverFetchError) as error:
        await fetch_cover(
            "https://art.example/cover",
            transport=httpx.MockTransport(handler),
        )
    assert error.value.reason == "private_address"
    assert len(requests) == 1
