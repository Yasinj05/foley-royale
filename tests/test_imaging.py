from __future__ import annotations

import re

from PIL import Image

from app.imaging import extract_theme, process_cover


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
    import io

    image = Image.new("RGB", (4, 4), (255, 0, 0))
    output = io.BytesIO()
    image.save(output, format="PNG")

    cover = process_cover(output.getvalue(), grid=24, saturation=1.0, contrast=1.0)
    assert cover.pixels_rgb565[:2] == b"\xf8\x00"
    assert len(cover.pixels_rgb565) == 24 * 24 * 2
