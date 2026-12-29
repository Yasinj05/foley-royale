from __future__ import annotations

import asyncio
import io
import ipaddress
import re
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, ImageCms, ImageDraw, ImageEnhance, ImageOps, ImageStat


MAX_COVER_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_COVER_REDIRECTS = 5
ARTWORK_USER_AGENT = "Mozilla/5.0 (compatible; PixelCoverAPI/1.0)"


class CoverFetchError(ValueError):
    def __init__(
        self,
        reason: str,
        *,
        host: str = "unknown",
        status_code: int | None = None,
        content_type: str = "unknown",
        exception_class: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.host = host
        self.status_code = status_code
        self.content_type = content_type
        self.exception_class = exception_class


class CoverDecodeError(ValueError):
    def __init__(self, reason: str, exception_class: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.exception_class = exception_class


@dataclass(frozen=True)
class FetchedCover:
    data: bytes
    final_url: str
    content_type: str
    status_code: int


@dataclass(frozen=True)
class ProcessedCover:
    pixels_rgb565: bytes
    theme: dict[str, str]
    preview_png: bytes
    blank_or_solid: bool = False


@dataclass(frozen=True)
class CoverCacheEntry:
    processed: ProcessedCover
    cover_url: str
    cover_source: str


def safe_cover_host(url: str) -> str:
    try:
        hostname = urlsplit(url).hostname or "unknown"
    except ValueError:
        return "invalid"
    return re.sub(r"[^A-Za-z0-9.:-]", "_", hostname)[:253] or "unknown"


def _safe_content_type(value: str | None) -> str:
    content_type = (value or "").split(";", 1)[0].strip().lower()
    if re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", content_type):
        return content_type
    return "unknown"


def _validate_cover_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise CoverFetchError(
            "invalid_url",
            host="invalid",
            exception_class=type(exc).__name__,
        ) from exc
    hostname = parsed.hostname
    host = safe_cover_host(url)
    if parsed.scheme.lower() != "https" or not hostname:
        raise CoverFetchError("https_required", host=host)
    if parsed.username is not None or parsed.password is not None:
        raise CoverFetchError("credentials_not_allowed", host=host)
    hostname = hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise CoverFetchError("private_address", host="blocked")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise CoverFetchError("private_address", host="blocked")
    try:
        parsed.port
    except ValueError as exc:
        raise CoverFetchError(
            "invalid_url",
            host=host,
            exception_class=type(exc).__name__,
        ) from exc
    return host


async def fetch_cover(
    url: str,
    max_bytes: int = MAX_COVER_BYTES,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FetchedCover:
    current_url = url
    host = _validate_cover_url(current_url)
    timeout = httpx.Timeout(10.0, connect=10.0)
    try:
        async with asyncio.timeout(10.0):
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                headers={"User-Agent": ARTWORK_USER_AGENT},
                transport=transport,
            ) as client:
                for redirect_count in range(MAX_COVER_REDIRECTS + 1):
                    host = _validate_cover_url(current_url)
                    async with client.stream("GET", current_url) as response:
                        status_code = response.status_code
                        content_type = _safe_content_type(
                            response.headers.get("content-type")
                        )
                        if status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise CoverFetchError(
                                    "redirect_missing_location",
                                    host=host,
                                    status_code=status_code,
                                    content_type=content_type,
                                )
                            if redirect_count >= MAX_COVER_REDIRECTS:
                                raise CoverFetchError(
                                    "redirect_limit",
                                    host=host,
                                    status_code=status_code,
                                    content_type=content_type,
                                )
                            try:
                                next_url = urljoin(current_url, location)
                            except ValueError as exc:
                                raise CoverFetchError(
                                    "invalid_redirect",
                                    host=host,
                                    status_code=status_code,
                                    content_type=content_type,
                                    exception_class=type(exc).__name__,
                                ) from exc
                            try:
                                _validate_cover_url(next_url)
                            except CoverFetchError as exc:
                                exc.status_code = status_code
                                exc.content_type = content_type
                                raise
                            current_url = next_url
                            continue
                        if status_code != 200:
                            raise CoverFetchError(
                                f"http_{status_code}",
                                host=host,
                                status_code=status_code,
                                content_type=content_type,
                            )
                        if not content_type.startswith("image/"):
                            raise CoverFetchError(
                                "not_an_image",
                                host=host,
                                status_code=status_code,
                                content_type=content_type,
                            )
                        content_length = response.headers.get("content-length")
                        if content_length:
                            try:
                                declared_size = int(content_length)
                            except ValueError as exc:
                                raise CoverFetchError(
                                    "invalid_content_length",
                                    host=host,
                                    status_code=status_code,
                                    content_type=content_type,
                                ) from exc
                            if declared_size > max_bytes:
                                raise CoverFetchError(
                                    "too_large",
                                    host=host,
                                    status_code=status_code,
                                    content_type=content_type,
                                )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > max_bytes:
                                raise CoverFetchError(
                                    "too_large",
                                    host=host,
                                    status_code=status_code,
                                    content_type=content_type,
                                )
                            body.extend(chunk)
                        return FetchedCover(
                            data=bytes(body),
                            final_url=current_url,
                            content_type=content_type,
                            status_code=status_code,
                        )
        raise CoverFetchError("redirect_limit", host=host)
    except CoverFetchError:
        raise
    except TimeoutError as exc:
        raise CoverFetchError(
            "timeout",
            host=host,
            exception_class=type(exc).__name__,
        ) from exc
    except httpx.TimeoutException as exc:
        raise CoverFetchError(
            "timeout",
            host=host,
            exception_class=type(exc).__name__,
        ) from exc
    except httpx.HTTPError as exc:
        raise CoverFetchError(
            "network_error",
            host=host,
            exception_class=type(exc).__name__,
        ) from exc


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


def _tone_variants(color: tuple[int, int, int]) -> list[tuple[int, int, int]]:
    variants = []
    for blend in (0.25, 0.5, 0.75):
        variants.append(
            tuple(round(component + (255 - component) * blend) for component in color)
        )
        variants.append(tuple(round(component * (1 - blend)) for component in color))
    return list(dict.fromkeys(variants))


def _derived_color(excluded: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    candidates = [
        color
        for color in _tone_variants(excluded[0])
        if color not in excluded
    ]
    if not candidates:
        return tuple(255 - component for component in excluded[0])
    return max(
        candidates,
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
    distinct = [
        (count, color)
        for count, color in colors
        if _rgb_distance(color, bg) >= 55
    ]
    vibrant = [
        (count, color)
        for count, color in colors
        if _vibrance(color) >= 0.2 and _rgb_distance(color, bg) >= 55
    ]
    vibrant.sort(
        key=lambda item: (_vibrance(item[1]) * (1 + item[0] ** 0.5), item[0]),
        reverse=True,
    )

    if vibrant:
        accent = vibrant[0][1]
    elif distinct:
        accent = max(distinct, key=lambda item: (item[0], _rgb_distance(item[1], bg)))[
            1
        ]
    else:
        accent = _derived_color([bg])
    secondary_candidates = vibrant or distinct
    secondary = next(
        (
            color
            for _, color in secondary_candidates
            if _rgb_distance(color, bg) >= 55
            and _rgb_distance(color, accent) >= 55
        ),
        _derived_color([bg, accent]),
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


def is_blank_or_solid_cover(image: Image.Image) -> bool:
    rgb_image = image.convert("RGB")
    pixel_count = rgb_image.width * rgb_image.height
    if pixel_count == 0:
        return True
    colors = rgb_image.getcolors(maxcolors=pixel_count)
    if not colors:
        return False
    dominant_count, dominant_color = max(colors)
    dominant_ratio = dominant_count / pixel_count
    channel_deviation = max(ImageStat.Stat(rgb_image).stddev)
    near_endpoint = max(dominant_color) <= 2 or min(dominant_color) >= 253
    if near_endpoint and dominant_ratio >= 0.995:
        return True
    return (
        dominant_ratio >= 0.995 and channel_deviation <= 3.0
    ) or channel_deviation <= 0.75


def _convert_to_srgb(source: Image.Image) -> Image.Image:
    has_alpha = "A" in source.getbands() or "transparency" in source.info
    alpha = source.convert("RGBA").getchannel("A") if has_alpha else None
    if alpha is not None and alpha.getextrema() == (0, 0):
        raise CoverDecodeError("fully_transparent", "TransparentImage")

    profile_data = source.info.get("icc_profile")
    color_source = (
        source
        if source.mode in {"RGB", "CMYK", "L"}
        else source.convert("RGB")
    )
    if profile_data:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(profile_data))
        srgb = ImageCms.profileToProfile(
            color_source,
            profile,
            ImageCms.createProfile("sRGB"),
            outputMode="RGB",
        )
    else:
        srgb = color_source.convert("RGB")

    if alpha is None:
        return srgb
    foreground = srgb.convert("RGBA")
    foreground.putalpha(alpha)
    background = Image.new("RGBA", foreground.size, (16, 16, 16, 255))
    return Image.alpha_composite(background, foreground).convert("RGB")


def process_cover(
    image_data: bytes, grid: int, saturation: float, contrast: float
) -> ProcessedCover:
    try:
        with Image.open(io.BytesIO(image_data)) as source:
            if source.width * source.height > MAX_IMAGE_PIXELS:
                raise CoverDecodeError("image_too_large", "ImageDimensions")
            cover = ImageOps.fit(
                _convert_to_srgb(source),
                (grid, grid),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
    except CoverDecodeError:
        raise
    except Exception as exc:
        raise CoverDecodeError("invalid_image", type(exc).__name__) from exc

    blank_or_solid = is_blank_or_solid_cover(cover)
    original_cover = cover.copy()
    cover = ImageEnhance.Color(cover).enhance(saturation)
    cover = ImageEnhance.Contrast(cover).enhance(contrast)
    pixels_rgb565 = _rgb888_to_rgb565be(cover)
    if not any(pixels_rgb565) and any(maximum > 0 for _, maximum in original_cover.getextrema()):
        red, green, blue = original_cover.split()
        red = red.point(lambda value: max(8, value) if value else 0)
        green = green.point(lambda value: max(4, value) if value else 0)
        blue = blue.point(lambda value: max(8, value) if value else 0)
        cover = Image.merge("RGB", (red, green, blue))
        pixels_rgb565 = _rgb888_to_rgb565be(cover)
    theme = extract_theme(cover)

    preview = Image.new("RGB", (240, 320), theme["barBg"])
    preview_cover = cover.resize((240, 240), Image.Resampling.NEAREST)
    preview.paste(preview_cover, (0, 0))
    draw = ImageDraw.Draw(preview)
    swatches = (theme["accent"], theme["secondary"], theme["bg"], theme["text"])
    for index, color in enumerate(swatches):
        draw.rectangle((20 + index * 52, 260, 55 + index * 52, 295), fill=color)
    output = io.BytesIO()
    preview.save(output, format="PNG")
    return ProcessedCover(pixels_rgb565, theme, output.getvalue(), blank_or_solid)


class CoverCache:
    def __init__(self, ttl_seconds: int, max_entries: int = 128) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._items: OrderedDict[
            tuple[str, int, float, float], tuple[float, CoverCacheEntry]
        ] = OrderedDict()

    def get(
        self, key: tuple[str, int, float, float]
    ) -> CoverCacheEntry | None:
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
        self, key: tuple[str, int, float, float], value: CoverCacheEntry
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
