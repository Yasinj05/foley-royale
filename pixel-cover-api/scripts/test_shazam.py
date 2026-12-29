from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from shazamio import Shazam


async def recognize_file(path: Path) -> dict[str, Any]:
    proxy = os.getenv("SHAZAM_PROXY", "").strip()
    async with Shazam() as shazam:
        audio_data = path.read_bytes()
        if proxy:
            return await shazam.recognize(audio_data, proxy=proxy)
        return await shazam.recognize(audio_data)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Recognize a local audio file using ShazamIO."
    )
    parser.add_argument("audio_file", type=Path)
    args = parser.parse_args()
    result = asyncio.run(recognize_file(args.audio_file))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
