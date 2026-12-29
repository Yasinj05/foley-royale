from __future__ import annotations

from typing import Any

from shazamio import Shazam


async def recognize_audio(audio_data: bytes, proxy: str | None = None) -> dict[str, Any]:
    async with Shazam() as shazam:
        if proxy:
            return await shazam.recognize(audio_data, proxy=proxy)
        return await shazam.recognize(audio_data)
