#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import ssl
import struct
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.audio import encode_ima_adpcm_chunk, encode_mulaw


MAX_CHUNK_BYTES = 24_576
RESULT_PAGE_BYTES = 12_288
MAX_RESULT_SLICE_RETRIES = 3
SAMPLE_RATE = 16_000
RESULT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upload a local 16 kHz s16le PCM file in fresh HTTP connections."
    )
    parser.add_argument("--url", default=os.getenv("PIXEL_COVER_URL"))
    parser.add_argument("--token", default=os.getenv("API_TOKEN"))
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument(
        "--codec",
        choices=("ima_adpcm", "pcm16", "mulaw"),
        default="ima_adpcm",
    )
    parser.add_argument("--chunk-bytes", type=int, default=12_288)
    parser.add_argument("--grid", type=int, default=48)
    parser.add_argument(
        "--response", choices=("binary", "json", "png"), default="binary"
    )
    parser.add_argument(
        "--delivery", choices=("inline", "auto", "paged"), default="auto"
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--delay", type=float, default=0.0)
    args = parser.parse_args()
    if not args.url:
        parser.error("--url or PIXEL_COVER_URL is required")
    if not args.token:
        parser.error("--token or API_TOKEN is required")
    if not 4 <= args.chunk_bytes <= MAX_CHUNK_BYTES:
        parser.error(f"--chunk-bytes must be between 4 and {MAX_CHUNK_BYTES}")
    if args.delay < 0 or not math.isfinite(args.delay):
        parser.error("--delay must be a finite non-negative number")
    return args


def _chunks(pcm: bytes, codec: str, max_chunk_bytes: int) -> list[tuple[bytes, int]]:
    if not pcm or len(pcm) % 2:
        raise ValueError("input must contain non-empty whole PCM16 samples")
    sample_count = len(pcm) // 2
    pcm_samples = struct.unpack(f"<{sample_count}h", pcm)
    chunks: list[tuple[bytes, int]] = []
    if codec == "ima_adpcm":
        samples_per_chunk = 2 * (max_chunk_bytes - 4) + 1
        for start in range(0, sample_count, samples_per_chunk):
            part = pcm_samples[start : start + samples_per_chunk]
            pcm_part = struct.pack(f"<{len(part)}h", *part)
            encoded = encode_ima_adpcm_chunk(pcm_part)
            chunks.append((encoded, len(part)))
    elif codec == "pcm16":
        samples_per_chunk = max_chunk_bytes // 2
        if samples_per_chunk < 1:
            raise ValueError("chunk size is too small for pcm16")
        for start in range(0, sample_count, samples_per_chunk):
            part = pcm_samples[start : start + samples_per_chunk]
            chunks.append((struct.pack(f"<{len(part)}h", *part), len(part)))
    else:
        samples_per_chunk = max_chunk_bytes
        for start in range(0, sample_count, samples_per_chunk):
            part = pcm_samples[start : start + samples_per_chunk]
            pcm_part = struct.pack(f"<{len(part)}h", *part)
            chunks.append((encode_mulaw(pcm_part), len(part)))
    if any(len(chunk) > max_chunk_bytes for chunk, _ in chunks):
        raise ValueError("encoder produced a chunk larger than --chunk-bytes")
    return chunks


def _default_output(response: str) -> Path:
    extension = {"binary": "pxcv", "json": "json", "png": "png"}[response]
    return Path(f"chunked-response.{extension}")


def _post_chunk(
    endpoint: str,
    params: dict[str, str],
    body: bytes,
    token: str,
) -> tuple[int, bytes]:
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("--url must be an absolute http:// or https:// URL")

    path = parsed.path or "/"
    query = urlencode(params)
    if parsed.query:
        query = f"{parsed.query}&{query}"
    if query:
        path = f"{path}?{query}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Connection": "close",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(body)),
    }

    connection_type = (
        http.client.HTTPSConnection if parsed.scheme == "https"
        else http.client.HTTPConnection
    )
    kwargs = {"timeout": 60.0}
    if parsed.scheme == "https":
        kwargs["context"] = ssl.create_default_context()
    connection = connection_type(parsed.hostname, parsed.port, **kwargs)
    try:
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _result_endpoint(chunk_endpoint: str) -> str:
    parsed = urlsplit(chunk_endpoint)
    if parsed.path.endswith("/identify/chunk"):
        result_path = parsed.path[: -len("chunk")] + "result"
    else:
        result_path = "/identify/result"
    return parsed._replace(path=result_path, query="", fragment="").geturl()


def _get_result_slice(
    endpoint: str,
    result_id: str,
    offset: int,
    expected_bytes: int,
    token: str,
) -> tuple[int, bytes, float, int]:
    parsed = urlsplit(endpoint)
    query = urlencode(
        {"id": result_id, "offset": str(offset), "limit": str(RESULT_PAGE_BYTES)}
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Connection": "close",
    }
    slice_started = time.perf_counter()
    last_error: Exception | None = None
    for attempt in range(MAX_RESULT_SLICE_RETRIES + 1):
        connection_type = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        connection_kwargs = {"timeout": 6.0}
        if parsed.scheme == "https":
            connection_kwargs["context"] = ssl.create_default_context()
        connection = connection_type(
            parsed.hostname, parsed.port, **connection_kwargs
        )
        try:
            connection.request(
                "GET",
                f"{parsed.path}?{query}",
                headers=headers,
            )
            response = connection.getresponse()
            if response.status != 200:
                status = response.status
                body = response.read(4096)
                if status not in {408, 429} and status < 500:
                    return status, body, time.perf_counter() - slice_started, attempt
                last_error = OSError(f"HTTP {status}")
            else:
                body = bytearray()
                while True:
                    part = response.read(4096)
                    if not part:
                        break
                    if len(body) + len(part) > RESULT_PAGE_BYTES:
                        raise ValueError("result slice exceeded its configured limit")
                    body.extend(part)
                if len(body) == expected_bytes:
                    return (
                        200,
                        bytes(body),
                        time.perf_counter() - slice_started,
                        attempt,
                    )
                last_error = OSError("incomplete result slice")
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
        finally:
            connection.close()

        if attempt < MAX_RESULT_SLICE_RETRIES:
            time.sleep(0.1 * (attempt + 1))

    assert last_error is not None
    raise last_error


def _download_paged_result(
    endpoint: str,
    ticket_body: bytes,
    token: str,
) -> bytes | None:
    try:
        ticket = json.loads(ticket_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(ticket, dict) or ticket.get("mode") != "paged":
        return None
    result_id = ticket.get("resultId")
    total_bytes = ticket.get("totalBytes")
    if (
        not isinstance(result_id, str)
        or not RESULT_ID_PATTERN.fullmatch(result_id)
        or not isinstance(total_bytes, int)
        or isinstance(total_bytes, bool)
        or not 1 <= total_bytes <= 1_000_000
    ):
        raise ValueError("server returned an invalid paged result ticket")

    result_endpoint = _result_endpoint(endpoint)
    assembled = bytearray()
    total_slices = (total_bytes + RESULT_PAGE_BYTES - 1) // RESULT_PAGE_BYTES
    for slice_number, offset in enumerate(
        range(0, total_bytes, RESULT_PAGE_BYTES), start=1
    ):
        expected_bytes = min(RESULT_PAGE_BYTES, total_bytes - offset)
        status, content, elapsed, retries = _get_result_slice(
            result_endpoint,
            result_id,
            offset,
            expected_bytes,
            token,
        )
        print(
            f"result slice {slice_number}/{total_slices}: HTTP {status}, "
            f"{len(content)} bytes, {elapsed:.3f}s, retries={retries}"
        )
        if status != 200:
            raise ValueError(f"result slice request returned HTTP {status}")
        assembled.extend(content)
    if len(assembled) != total_bytes:
        raise ValueError("assembled result length does not match the ticket")
    return bytes(assembled)


def _summary(response: bytes, mode: str, grid: int) -> str:
    if mode == "json":
        metadata = json.loads(response.decode("utf-8"))
        return (
            f"title={metadata.get('title')} artist={metadata.get('artist')} "
            f"coverSource={metadata.get('coverSource')} unique565=n/a "
            f"theme={metadata.get('theme')}"
        )
    if mode == "png":
        return "PNG response has no track metadata or raw RGB565 pixels; unique565=n/a"

    if len(response) < 9 or response[:4] != b"PXCV" or response[4] != 1:
        raise ValueError("server returned an invalid PXCV frame")
    metadata_length = int.from_bytes(response[5:9], "big")
    metadata_end = 9 + metadata_length
    metadata = json.loads(response[9:metadata_end].decode("utf-8"))
    pixels = response[metadata_end:]
    expected_pixel_bytes = grid * grid * 2
    if len(pixels) != expected_pixel_bytes or metadata.get("pixelBytes") != expected_pixel_bytes:
        raise ValueError("PXCV pixel payload length does not match the requested grid")
    unique_colors = len(
        {pixels[offset : offset + 2] for offset in range(0, len(pixels), 2)}
    )
    return (
        f"title={metadata.get('title')} artist={metadata.get('artist')} "
        f"coverSource={metadata.get('coverSource')} unique565={unique_colors} "
        f"theme={metadata.get('theme')}"
    )


def main() -> int:
    args = _arguments()
    pcm = args.input.read_bytes()
    chunks = _chunks(pcm, args.codec, args.chunk_bytes)
    base_url = args.url.rstrip("/")
    endpoint = (
        base_url
        if base_url.endswith("/identify/chunk")
        else f"{base_url}/identify/chunk"
    )
    session_id = uuid.uuid4().hex
    response_body: bytes | None = None

    for seq, (chunk, samples) in enumerate(chunks):
        is_final = seq == len(chunks) - 1
        params = {
            "session": session_id,
            "seq": str(seq),
            "codec": args.codec,
            "sampleRate": str(SAMPLE_RATE),
            "final": "1" if is_final else "0",
            "grid": str(args.grid),
            "response": args.response,
            "samples": str(samples),
        }
        if is_final:
            params["total"] = str(len(chunks))
            params["delivery"] = args.delivery
        started = time.perf_counter()
        try:
            status_code, response_body = _post_chunk(
                endpoint, params, chunk, args.token
            )
        except (OSError, http.client.HTTPException, ValueError) as exc:
            print(f"chunk {seq + 1}/{len(chunks)}: request failed: {exc}", file=sys.stderr)
            return 1
        elapsed = time.perf_counter() - started
        print(
            f"chunk {seq + 1}/{len(chunks)}: HTTP {status_code}, "
            f"{len(chunk)} bytes, {elapsed:.3f}s"
        )
        if status_code != 200:
            print(response_body.decode("utf-8", errors="replace"), file=sys.stderr)
            return 1
        if not is_final and args.delay:
            time.sleep(args.delay)

    assert response_body is not None
    try:
        paged_body = _download_paged_result(endpoint, response_body, args.token)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        print(
            f"paged result download failed: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    if paged_body is not None:
        response_body = paged_body
    output_path = args.output or _default_output(args.response)
    output_path.write_bytes(response_body)
    print(f"saved final response to {output_path}")
    print(_summary(response_body, args.response, args.grid))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
