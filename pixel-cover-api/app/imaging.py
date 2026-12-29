from __future__ import annotations

import asyncio
import io
import ipaddress
import re
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageCms, ImageDraw, ImageEnhance, ImageOps


MAX_COVER_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
_DIMENSIONS_RE = re.compile(r"/(\d{2,5})x(\d{2,5})(?:bb|[^/]*)", re.IGNORECASE)
_FALLBACK_COLORS = (
    (255, 75, 110),
    (70, 145, 255),
    (255, 190, 45),
    (65, 210, 165),
    (190, 100, 255),
)


class CoverError(ValueError):
    pass


@dataclass(frozen=True)
class ProcessedCover:
    pixels_rgb565: bytes
    theme: dict[str, str]
    preview_png: bytes


def extract_cover_url(track: dict[str, object]) -> str | None:
    candidates: list[tuple[int, int, str]] = []

    def visit(value: object, key_name: str = "") -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                visit(child, str(key).lower())
        elif isinstance(value, list):
            for child in value:
                visit(child, key_name)
        elif (
            isinstance(value, str)
            and value.startswith("https://")
            and any(term in key_name for term in ("cover", "art", "image"))
        ):
            dimensions = _DIMENSIONS_RE.search(urlsplit(value).path)
            area = (
                int(dimensions.group(1)) * int(dimensions.group(2))
                if dimensions
                else 0
            )
            quality = 1 if "hq" in key_name or "high" in key_name else 0
            candidates.append((area, quality, value))

    visit(track)
    if not candidates:
        return None
    return max(candidates)[2]


def _validate_cover_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise CoverError("cover URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise CoverError("cover URL credentials are not allowed")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise CoverError("local cover URLs are not allowed")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise CoverError("private cover addresses are not allowed")
    try:
        parsed.port
    except ValueError as exc:
        raise CoverError("invalid cover URL port") from exc


async def fetch_cover(url: str, max_bytes: int = MAX_COVER_BYTES) -> bytes:
    _validate_cover_url(url)
    timeout = httpx.Timeout(10.0, connect=10.0)
    try:
        async with asyncio.timeout(10.0):
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        raise CoverError("cover server returned an error")
                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            if int(content_length) > max_bytes:
                                raise CoverError("cover is too large")
                        except ValueError as exc:
                            raise CoverError("invalid cover content length") from exc
                    content_type = response.headers.get("content-type", "").split(
                        ";", 1
                    )[0]
                    if not content_type.lower().startswith("image/"):
                        raise CoverError("cover response is not an image")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > max_bytes:
                            raise CoverError("cover is too large")
                        body.extend(chunk)
                    return bytes(body)
    except CoverError:
        raise
    except TimeoutError as exc:
        raise CoverError("cover download timed out") from exc
    except httpx.HTTPError as exc:
        raise CoverError("cover download failed") from exc


def _rgb_distance(first: tuple[int, int, int], second: tuple[int, int, int]) -> float:
    return sum((a - b) ** 2 for a, b in zip(first, second, strict=True)) ** 0.5


def _hex(color: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*color)


def _vibrance(color: tuple[int, int, int]) -> float:
    red, green, blue = (component / 255 for component in color)
    maximum = max(red, green, blue)
    minimum = min(red, green, blue)
    saturation = 0 if maximum == 0 else (maximum - minimum) / maximum
    return saturation * (0.65 + maximum * 0.35)


def _pick_fallback(
    excluded: list[tuple[int, int, int]],
) -> tuple[int, int, int]:
    for candidate in _FALLBACK_COLORS:
        if all(_rgb_distance(candidate, color) >= 70 for color in excluded):
            return candidate
    return max(
        _FALLBACK_COLORS,
        key=lambda candidate: min(
            _rgb_distance(candidate, color) for color in excluded
        ),
    )


def extract_theme(image: Image.Image) -> dict[str, str]:
    quantized = image.convert("RGB").quantize(colors=16, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette() or []
    color_counts = quantized.getcolors(maxcolors=256) or []
    colors = [
        (count, tuple(palette[index * 3 : index * 3 + 3]))
        for count, index in color_counts
    ]
    if not colors:
        colors = [(1, (0, 0, 0))]

    bg = max(colors, key=lambda item: item[0])[1]
    vibrant = [
        (count, color)
        for count, color in colors
        if _vibrance(color) >= 0.2 and _rgb_distance(color, bg) >= 55
    ]
    vibrant.sort(
        key=lambda item: (_vibrance(item[1]) * (1 + item[0] ** 0.5), item[0]),
        reverse=True,
    )

    accent = vibrant[0][1] if vibrant else _pick_fallback([bg])
    secondary = next(
        (
            color
            for _, color in vibrant
            if _rgb_distance(color, bg) >= 55
            and _rgb_distance(color, accent) >= 55
        ),
        _pick_fallback([bg, accent]),
    )

    bar_bg = tuple(round(component * 0.68) for component in bg)
    if bar_bg == bg:
        bar_bg = (16, 16, 16)
    luminance = (
        0.2126 * bar_bg[0] + 0.7152 * bar_bg[1] + 0.0722 * bar_bg[2]
    ) / 255
    text = (17, 17, 17) if luminance > 0.48 else (244, 244, 246)
    return {
        "bg": _hex(bg),
        "barBg": _hex(bar_bg),
        "accent": _hex(accent),
        "secondary": _hex(secondary),
        "text": _hex(text),
    }


def _rgb888_to_rgb565be(image: Image.Image) -> bytes:
    rgb_image = image.convert("RGB")
    output = bytearray(rgb_image.width * rgb_image.height * 2)
    offset = 0
    for red, green, blue in struct.iter_unpack("BBB", rgb_image.tobytes()):
        value = ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)
        output[offset] = value >> 8
        output[offset + 1] = value & 0xFF
        offset += 2
    return bytes(output)


def _convert_to_srgb(source: Image.Image) -> Image.Image:
    profile_data = source.info.get("icc_profile")
    if not profile_data:
        return source.convert("RGB")
    if source.mode not in {"RGB", "CMYK", "L"}:
        source = source.convert("RGB")
    profile = ImageCms.ImageCmsProfile(io.BytesIO(profile_data))
    return ImageCms.profileToProfile(
        source,
        profile,
        ImageCms.createProfile("sRGB"),
        outputMode="RGB",
    )


def process_cover(
    image_data: bytes, grid: int, saturation: float, contrast: float
) -> ProcessedCover:
    try:
        with Image.open(io.BytesIO(image_data)) as source:
            if source.width * source.height > MAX_IMAGE_PIXELS:
                raise CoverError("cover dimensions are too large")
            cover = ImageOps.fit(
                _convert_to_srgb(source),
                (grid, grid),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
    except CoverError:
        raise
    except Exception as exc:
        raise CoverError("cover image is invalid") from exc

    cover = ImageEnhance.Color(cover).enhance(saturation)
    cover = ImageEnhance.Contrast(cover).enhance(contrast)
    theme = extract_theme(cover)
    pixels_rgb565 = _rgb888_to_rgb565be(cover)

    preview = Image.new("RGB", (240, 320), theme["barBg"])
    preview_cover = cover.resize((240, 240), Image.Resampling.NEAREST)
    preview.paste(preview_cover, (0, 0))
    draw = ImageDraw.Draw(preview)
    swatches = (theme["accent"], theme["secondary"], theme["bg"], theme["text"])
    for index, color in enumerate(swatches):
        draw.rectangle((20 + index * 52, 260, 55 + index * 52, 295), fill=color)
    output = io.BytesIO()
    preview.save(output, format="PNG")
    return ProcessedCover(pixels_rgb565, theme, output.getvalue())


class CoverCache:
    def __init__(self, ttl_seconds: int, max_entries: int = 128) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._items: OrderedDict[
            tuple[str, int, float, float], tuple[float, ProcessedCover]
        ] = OrderedDict()

    def get(
        self, key: tuple[str, int, float, float]
    ) -> ProcessedCover | None:
        now = time.monotonic()
        cached = self._items.get(key)
        if cached is None:
            return None
        expires_at, result = cached
        if expires_at <= now:
            del self._items[key]
            return None
        self._items.move_to_end(key)
        return result

    def put(
        self, key: tuple[str, int, float, float], value: ProcessedCover
    ) -> None:
        now = time.monotonic()
        for expired_key in [
            item_key
            for item_key, (expires_at, _) in self._items.items()
            if expires_at <= now
        ]:
            del self._items[expired_key]
        self._items[key] = (now + self.ttl_seconds, value)
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)
