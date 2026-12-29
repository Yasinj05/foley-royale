from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from shazamio import Shazam

from app.imaging import ARTWORK_USER_AGENT


ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_TIMEOUT_SECONDS = 8.0
ITUNES_MAX_RESPONSE_BYTES = 1_000_000
_ARTWORK_SIZE_RE = re.compile(r"/100x100bb(?=\.|/)", re.IGNORECASE)


@dataclass(frozen=True)
class CoverCandidate:
    url: str
    source: str


class ItunesSearchError(ValueError):
    def __init__(self, reason: str, exception_class: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.exception_class = exception_class


async def recognize_audio(audio_data: bytes, proxy: str | None = None) -> dict[str, Any]:
    async with Shazam() as shazam:
        if proxy:
            return await shazam.recognize(audio_data, proxy=proxy)
        return await shazam.recognize(audio_data)


def _url(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _album_title(track: dict[str, Any]) -> str | None:
    for key in ("collection", "album"):
        value = track.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    sections = track.get("sections")
    if not isinstance(sections, list):
        return None
    for section in sections:
        if not isinstance(section, dict):
            continue
        metadata = section.get("metadata")
        if not isinstance(metadata, list):
            continue
        for item in metadata:
            if not isinstance(item, dict):
                continue
            label = _normalize(str(item.get("title") or item.get("key") or ""))
            if label in {"album", "collection"}:
                value = item.get("text") or item.get("value")
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def _section_album_art(section: dict[str, Any]) -> list[str]:
    markers = " ".join(
        str(section.get(key) or "")
        for key in ("type", "title", "name", "subtype")
    ).casefold()
    metadata = section.get("metadata")
    has_album_metadata = isinstance(metadata, list) and any(
        isinstance(item, dict)
        and _normalize(str(item.get("title") or item.get("key") or ""))
        in {"album", "collection"}
        for item in metadata
    )
    if "album" not in markers and "collection" not in markers and not has_album_metadata:
        return []

    urls: list[str] = []

    def visit(value: object, key_name: str = "") -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                visit(child, str(key).casefold())
        elif isinstance(value, list):
            for child in value:
                visit(child, key_name)
        elif isinstance(value, str) and (
            key_name
            in {
                "image",
                "coverart",
                "coverarthq",
                "albumart",
                "albumartwork",
                "artwork",
                "artworkurl",
            }
            or ".rgb." in value.casefold()
        ):
            candidate = _url(value)
            if candidate:
                urls.append(candidate)

    visit(section)
    return urls


def extract_cover_candidates(
    track: dict[str, Any],
) -> tuple[list[CoverCandidate], str | None]:
    ordered_urls: list[str] = []
    seen: set[str] = set()

    def add(value: object) -> None:
        candidate = _url(value)
        if candidate and candidate not in seen:
            seen.add(candidate)
            ordered_urls.append(candidate)

    images = track.get("images")
    if isinstance(images, dict):
        add(images.get("coverarthq"))
        add(images.get("coverart"))

    share = track.get("share")
    if isinstance(share, dict):
        add(share.get("image"))

    sections = track.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if isinstance(section, dict):
                for candidate in _section_album_art(section):
                    add(candidate)

    if isinstance(images, dict):
        for key, value in images.items():
            if str(key).casefold() not in {
                "coverarthq",
                "coverart",
                "background",
            } and isinstance(value, str) and ".rgb." in value.casefold():
                add(value)
        add(images.get("background"))

    return [CoverCandidate(url, "shazam") for url in ordered_urls], _album_title(track)


def _normalize(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(
        character
        for character in normalized
        if unicodedata.category(character)[0] in {"L", "N"}
    )


def _upgrade_artwork_url(value: object) -> str | None:
    artwork_url = _url(value)
    if artwork_url is None:
        return None
    return _ARTWORK_SIZE_RE.sub("/600x600bb", artwork_url)


def extract_itunes_candidates(
    payload: object,
    artist: str,
    title: str,
    album: str | None = None,
) -> list[CoverCandidate]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return []
    target_artist = _normalize(artist)
    target_title = _normalize(title)
    target_album = _normalize(album) if album else ""
    matches: list[tuple[bool, int, CoverCandidate]] = []
    for index, result in enumerate(payload["results"]):
        if not isinstance(result, dict):
            continue
        if _normalize(str(result.get("artistName") or "")) != target_artist:
            continue
        if _normalize(str(result.get("trackName") or "")) != target_title:
            continue
        artwork = _upgrade_artwork_url(result.get("artworkUrl100"))
        if artwork is None:
            continue
        is_album_match = bool(
            target_album
            and _normalize(str(result.get("collectionName") or "")) == target_album
        )
        matches.append((is_album_match, index, CoverCandidate(artwork, "itunes")))

    matches.sort(key=lambda item: (not item[0], item[1]))
    candidates: list[CoverCandidate] = []
    seen: set[str] = set()
    for _, _, candidate in matches:
        if candidate.url not in seen:
            seen.add(candidate.url)
            candidates.append(candidate)
    return candidates


def _validate_itunes_endpoint() -> None:
    endpoint = urlsplit(ITUNES_SEARCH_URL)
    if endpoint.scheme != "https" or endpoint.hostname != "itunes.apple.com":
        raise ItunesSearchError("invalid_endpoint")


async def search_itunes_covers(
    artist: str,
    title: str,
    album: str | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[CoverCandidate]:
    _validate_itunes_endpoint()
    params = {
        "term": f"{artist} {title}",
        "entity": "song",
        "limit": "5",
        "media": "music",
    }
    try:
        async with asyncio.timeout(ITUNES_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(ITUNES_TIMEOUT_SECONDS),
                follow_redirects=False,
                trust_env=False,
                headers={"User-Agent": ARTWORK_USER_AGENT},
                transport=transport,
            ) as client:
                response = await client.get(ITUNES_SEARCH_URL, params=params)
        if response.status_code != 200:
            raise ItunesSearchError(f"http_{response.status_code}")
        if len(response.content) > ITUNES_MAX_RESPONSE_BYTES:
            raise ItunesSearchError("response_too_large")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ItunesSearchError("invalid_json", type(exc).__name__) from exc
    except ItunesSearchError:
        raise
    except TimeoutError as exc:
        raise ItunesSearchError("timeout", type(exc).__name__) from exc
    except httpx.TimeoutException as exc:
        raise ItunesSearchError("timeout", type(exc).__name__) from exc
    except httpx.HTTPError as exc:
        raise ItunesSearchError("network_error", type(exc).__name__) from exc

    return extract_itunes_candidates(payload, artist, title, album)
