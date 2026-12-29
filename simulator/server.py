#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import re
import ssl
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

try:
    import httpx
except ModuleNotFoundError:
    httpx = None


ROOT = Path(__file__).resolve().parent
DEFAULT_URL = "https://cover-7ad1.onbelmo.uk"
MAX_CHUNK_BYTES = 24_576
MAX_UPSTREAM_RESPONSE_BYTES = 1_000_000
UPSTREAM_READ_CHUNK_BYTES = 4096
RESULT_PAGE_BYTES = 12_288
MAX_RESULT_SLICE_RETRIES = 3
RESULT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
ALLOWED_QUERY_PARAMS = {
    "session",
    "seq",
    "codec",
    "sampleRate",
    "final",
    "total",
    "samples",
    "grid",
    "saturation",
    "contrast",
    "response",
    "delivery",
}


class UpstreamReadFailure(Exception):
    def __init__(
        self,
        bytes_received: int,
        content_length: int | None,
        timed_out: bool,
    ) -> None:
        super().__init__()
        self.bytes_received = bytes_received
        self.content_length = content_length
        self.timed_out = timed_out


class UpstreamBodyTooLarge(Exception):
    pass


class ResultSliceFailure(Exception):
    def __init__(
        self,
        status: int | None,
        exception_class: str,
        transient: bool,
    ) -> None:
        super().__init__()
        self.status = status
        self.exception_class = exception_class
        self.transient = transient


class SimulatorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, target_url: str, api_token: str) -> None:
        super().__init__(address, handler)
        self.target_url = target_url.rstrip("/")
        self.api_token = api_token
        self.drop_once_keys: OrderedDict[str, None] = OrderedDict()
        self.drop_once_lock = threading.Lock()
        self.random = random.SystemRandom()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            self.close_connection = True

    def _json(self, status: int, payload: dict[str, object]) -> None:
        self._send(
            status,
            json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            try:
                body = (ROOT / "index.html").read_bytes()
            except OSError:
                self._json(500, {"ok": False, "error": "ui_unavailable"})
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/api/config":
            self._json(
                200,
                {
                    "targetUrl": self.server.target_url,
                    "tokenConfigured": bool(self.server.api_token),
                    "defaultGrid": 48,
                    "defaultChunkBytes": 12_288,
                },
            )
            return
        self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/api/chunk":
            self._json(404, {"ok": False, "error": "not_found"})
            return
        allowed_origins = {
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        }
        if self.headers.get("Origin") not in allowed_origins:
            self._json(403, {"ok": False, "error": "same_origin_required"})
            return
        if not self.server.api_token:
            self._json(503, {"ok": False, "error": "token_not_configured"})
            return

        try:
            content_length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if content_length < 0:
            self._json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if content_length > MAX_CHUNK_BYTES:
            self._json(413, {"ok": False, "error": "chunk_too_large"})
            return

        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=False)
        body = self.rfile.read(content_length)
        if len(body) != content_length:
            self._json(400, {"ok": False, "error": "incomplete_body"})
            return

        session_id = query.get("session", [""])[0]
        seq = query.get("seq", [""])[0]
        delay_ms = self._integer_param(query, "simDelayMs", 0, 0, 12_000)
        fail_rate = self._float_param(query, "simFailRate", 0.0, 0.0, 1.0)
        drop_once = query.get("simDropOnce", ["0"])[0] == "1"
        if delay_ms is None or fail_rate is None:
            self._json(400, {"ok": False, "error": "invalid_simulation_parameter"})
            return

        if drop_once:
            with self.server.drop_once_lock:
                should_drop = session_id not in self.server.drop_once_keys
                if should_drop:
                    if len(self.server.drop_once_keys) >= 256:
                        self.server.drop_once_keys.popitem(last=False)
                    self.server.drop_once_keys[session_id] = None
            if should_drop:
                self._json(503, {"ok": False, "error": "simulated_chunk_drop"})
                return
        if fail_rate and self.server.random.random() < fail_rate:
            self._json(503, {"ok": False, "error": "simulated_transient_failure"})
            return
        if delay_ms:
            time.sleep(delay_ms / 1000)

        forward_params = {
            key: values[-1]
            for key, values in query.items()
            if key in ALLOWED_QUERY_PARAMS and values
        }
        try:
            grid = int(forward_params.get("grid", "0"))
        except ValueError:
            grid = 0
        if (
            forward_params.get("final") == "1"
            and forward_params.get("response", "binary") == "binary"
            and grid >= 120
        ):
            forward_params["delivery"] = "auto"
        endpoint = f"{self.server.target_url}/identify/chunk"
        target_parts = urlsplit(endpoint)
        if (
            target_parts.scheme != "https"
            or not target_parts.hostname
            or target_parts.username
            or target_parts.password
        ):
            self._json(500, {"ok": False, "error": "invalid_target_url"})
            return

        try:
            status, response_body, content_type = self._forward(
                endpoint, target_parts, forward_params, body
            )
        except UpstreamReadFailure as exc:
            if exc.timed_out:
                self._json(
                    504,
                    {
                        "ok": False,
                        "error": "upstream_timeout",
                        "bytesReceived": exc.bytes_received,
                        "contentLength": exc.content_length,
                    },
                )
            else:
                self._json(
                    502,
                    {
                        "ok": False,
                        "error": "upstream_read_failed",
                        "bytesReceived": exc.bytes_received,
                        "contentLength": exc.content_length,
                    },
                )
            return
        except UpstreamBodyTooLarge:
            self._json(502, {"ok": False, "error": "upstream_response_too_large"})
            return
        except TimeoutError:
            self._json(
                504,
                {
                    "ok": False,
                    "error": "upstream_timeout",
                    "bytesReceived": 0,
                    "contentLength": None,
                },
            )
            return
        except (OSError, http.client.HTTPException):
            self._json(502, {"ok": False, "error": "upstream_unavailable"})
            return

        if self.server.api_token.encode("utf-8") in response_body:
            self._json(502, {"ok": False, "error": "upstream_failure"})
            return

        extra_headers = None
        if (
            status == 200
            and content_type.split(";", 1)[0].strip().lower() == "application/json"
        ):
            try:
                ticket = json.loads(response_body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                ticket = None
            if isinstance(ticket, dict) and ticket.get("mode") == "paged":
                try:
                    response_body, original_content_type = self._download_paged_result(
                        target_parts,
                        ticket,
                        grid,
                    )
                except ResultSliceFailure:
                    self._json(
                        502,
                        {"ok": False, "error": "upstream_result_download_failed"},
                    )
                    return
                content_type = original_content_type
                extra_headers = {
                    "X-Original-Content-Type": original_content_type
                }

        if self.server.api_token.encode("utf-8") in response_body:
            self._json(502, {"ok": False, "error": "upstream_failure"})
            return
        self._send(status, response_body, content_type, extra_headers)

    def _download_paged_result(
        self,
        target_parts,
        ticket: dict[str, object],
        grid: int,
    ) -> tuple[bytes, str]:
        result_id = ticket.get("resultId")
        total_bytes = ticket.get("totalBytes")
        content_type = ticket.get("contentType")
        if (
            not isinstance(result_id, str)
            or not RESULT_ID_PATTERN.fullmatch(result_id)
            or not isinstance(total_bytes, int)
            or isinstance(total_bytes, bool)
            or not 1 <= total_bytes <= MAX_UPSTREAM_RESPONSE_BYTES
            or not isinstance(content_type, str)
            or "\r" in content_type
            or "\n" in content_type
        ):
            raise ResultSliceFailure(None, "InvalidTicket", False)

        chunk_suffix = "/identify/chunk"
        result_path = (
            target_parts.path[: -len("chunk")] + "result"
            if target_parts.path.endswith(chunk_suffix)
            else "/identify/result"
        )
        result_endpoint = target_parts._replace(
            path=result_path, query="", fragment=""
        ).geturl()
        assembled = bytearray()
        offsets = range(0, total_bytes, RESULT_PAGE_BYTES)
        total_slices = (total_bytes + RESULT_PAGE_BYTES - 1) // RESULT_PAGE_BYTES
        for slice_number, offset in enumerate(offsets, start=1):
            expected_bytes = min(RESULT_PAGE_BYTES, total_bytes - offset)
            chunk = self._fetch_result_slice(
                result_endpoint,
                target_parts,
                result_id,
                offset,
                expected_bytes,
                grid,
                slice_number,
                total_slices,
            )
            assembled.extend(chunk)
        if len(assembled) != total_bytes:
            raise ResultSliceFailure(None, "IncompleteResult", False)
        return bytes(assembled), content_type

    def _fetch_result_slice(
        self,
        endpoint: str,
        target_parts,
        result_id: str,
        offset: int,
        expected_bytes: int,
        grid: int,
        slice_number: int,
        total_slices: int,
    ) -> bytes:
        last_failure = ResultSliceFailure(None, "UnknownError", True)
        for attempt in range(1, MAX_RESULT_SLICE_RETRIES + 2):
            try:
                chunk = self._request_result_slice(
                    endpoint,
                    target_parts,
                    result_id,
                    offset,
                    expected_bytes,
                )
                if len(chunk) != expected_bytes:
                    raise ResultSliceFailure(None, "IncompleteSlice", True)
                return chunk
            except ResultSliceFailure as exc:
                last_failure = exc
                print(
                    "upstream_result_slice_retry "
                    f"grid={grid} offset={offset} slice={slice_number}/{total_slices} "
                    f"attempt={attempt} status={exc.status or '-'} "
                    f"exception={exc.exception_class}",
                    file=sys.stderr,
                    flush=True,
                )
                if not exc.transient or attempt == MAX_RESULT_SLICE_RETRIES + 1:
                    raise
                time.sleep(0.1 * attempt)
        raise last_failure

    def _request_result_slice(
        self,
        endpoint: str,
        target_parts,
        result_id: str,
        offset: int,
        expected_bytes: int,
    ) -> bytes:
        params = {
            "id": result_id,
            "offset": str(offset),
            "limit": str(RESULT_PAGE_BYTES),
        }
        headers = {
            "Authorization": f"Bearer {self.server.api_token}",
            "Connection": "close",
        }
        response_body = bytearray()
        if httpx is not None:
            try:
                with httpx.Client(
                    timeout=httpx.Timeout(6.0, connect=6.0),
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    with client.stream(
                        "GET", endpoint, params=params, headers=headers
                    ) as response:
                        if response.status_code != 200:
                            status = response.status_code
                            raise ResultSliceFailure(
                                status,
                                "HTTPStatus",
                                status in {408, 429} or status >= 500,
                            )
                        for chunk in response.iter_bytes(UPSTREAM_READ_CHUNK_BYTES):
                            if len(response_body) + len(chunk) > RESULT_PAGE_BYTES:
                                raise ResultSliceFailure(
                                    200, "SliceTooLarge", False
                                )
                            response_body.extend(chunk)
            except ResultSliceFailure:
                raise
            except httpx.TimeoutException as exc:
                raise ResultSliceFailure(
                    None, type(exc).__name__, True
                ) from exc
            except httpx.HTTPError as exc:
                raise ResultSliceFailure(
                    None, type(exc).__name__, True
                ) from exc
        else:
            result_path = urlsplit(endpoint).path
            path = result_path + "?" + urlencode(params)
            connection = http.client.HTTPSConnection(
                target_parts.hostname,
                target_parts.port or 443,
                timeout=6.0,
                context=ssl.create_default_context(),
            )
            try:
                connection.request("GET", path, headers=headers)
                response = connection.getresponse()
                if response.status != 200:
                    status = response.status
                    raise ResultSliceFailure(
                        status,
                        "HTTPStatus",
                        status in {408, 429} or status >= 500,
                    )
                while True:
                    chunk = response.read(UPSTREAM_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    if len(response_body) + len(chunk) > RESULT_PAGE_BYTES:
                        raise ResultSliceFailure(200, "SliceTooLarge", False)
                    response_body.extend(chunk)
            except ResultSliceFailure:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise ResultSliceFailure(
                    None, type(exc).__name__, True
                ) from exc
            finally:
                connection.close()

        if len(response_body) != expected_bytes:
            raise ResultSliceFailure(None, "IncompleteSlice", True)
        return bytes(response_body)

    def _forward(
        self,
        endpoint: str,
        target_parts,
        params: dict[str, str],
        body: bytes,
    ) -> tuple[int, bytes, str]:
        headers = {
            "Authorization": f"Bearer {self.server.api_token}",
            "Content-Type": "application/octet-stream",
            "Connection": "close",
        }
        read_timeout = 12.0 if params.get("final") == "1" else 6.0
        started = time.monotonic()
        if httpx is not None:
            try:
                with httpx.Client(
                    timeout=httpx.Timeout(read_timeout, connect=8.0),
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    with client.stream(
                        "POST",
                        endpoint,
                        params=params,
                        content=body,
                        headers=headers,
                    ) as response:
                        status = response.status_code
                        content_type = response.headers.get(
                            "content-type", "application/octet-stream"
                        )
                        content_length = self._content_length(
                            response.headers.get("content-length")
                        )
                        cf_ray = response.headers.get("cf-ray", "")
                        response_body = bytearray()
                        try:
                            for chunk in response.iter_bytes(UPSTREAM_READ_CHUNK_BYTES):
                                if (
                                    len(response_body) + len(chunk)
                                    > MAX_UPSTREAM_RESPONSE_BYTES
                                ):
                                    raise UpstreamBodyTooLarge
                                response_body.extend(chunk)
                        except httpx.HTTPError as exc:
                            self._log_read_error(
                                params,
                                status,
                                len(response_body),
                                content_length,
                                cf_ray,
                                started,
                                exc,
                            )
                            raise UpstreamReadFailure(
                                len(response_body),
                                content_length,
                                isinstance(exc, httpx.TimeoutException),
                            ) from exc
                        return status, bytes(response_body), content_type
            except httpx.TimeoutException as exc:
                raise TimeoutError from exc
            except httpx.HTTPError as exc:
                raise ConnectionError from exc

        path = target_parts.path or "/"
        query = urlencode(params)
        if query:
            path = f"{path}?{query}"
        connection = http.client.HTTPSConnection(
            target_parts.hostname,
            target_parts.port or 443,
            timeout=8.0,
            context=ssl.create_default_context(),
        )
        try:
            connection.connect()
            if connection.sock is not None:
                connection.sock.settimeout(read_timeout)
            connection.request("POST", path, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            content_type = response.getheader(
                "content-type", "application/octet-stream"
            )
            content_length = self._content_length(
                response.getheader("content-length")
            )
            cf_ray = response.getheader("cf-ray", "")
            response_body = bytearray()
            try:
                while True:
                    chunk = response.read(UPSTREAM_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    if len(response_body) + len(chunk) > MAX_UPSTREAM_RESPONSE_BYTES:
                        raise UpstreamBodyTooLarge
                    response_body.extend(chunk)
            except (OSError, http.client.HTTPException) as exc:
                self._log_read_error(
                    params,
                    status,
                    len(response_body),
                    content_length,
                    cf_ray,
                    started,
                    exc,
                )
                raise UpstreamReadFailure(
                    len(response_body),
                    content_length,
                    isinstance(exc, TimeoutError),
                ) from exc
            return status, bytes(response_body), content_type
        finally:
            connection.close()

    @staticmethod
    def _content_length(value: str | None) -> int | None:
        try:
            result = int(value) if value is not None else None
        except ValueError:
            return None
        return result if result is not None and result >= 0 else None

    @staticmethod
    def _log_read_error(
        params: dict[str, str],
        status: int,
        bytes_received: int,
        content_length: int | None,
        cf_ray: str,
        started: float,
        error: Exception,
    ) -> None:
        grid = params.get("grid", "?").replace("\r", "").replace("\n", "")[:16]
        ray = cf_ray.replace("\r", "").replace("\n", "")[:64] or "-"
        elapsed = time.monotonic() - started
        print(
            "upstream_read_error "
            f"grid={grid} status={status} bytes_received={bytes_received} "
            f"content_length={content_length if content_length is not None else '-'} "
            f"cf_ray={ray} elapsed_s={elapsed:.3f} "
            f"exception={type(error).__name__}",
            file=sys.stderr,
            flush=True,
        )

    @staticmethod
    def _integer_param(
        query: dict[str, list[str]],
        name: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int | None:
        try:
            value = int(query.get(name, [str(default)])[-1])
        except ValueError:
            return None
        return value if minimum <= value <= maximum else None

    @staticmethod
    def _float_param(
        query: dict[str, list[str]],
        name: str,
        default: float,
        minimum: float,
        maximum: float,
    ) -> float | None:
        try:
            value = float(query.get(name, [str(default)])[-1])
        except ValueError:
            return None
        if value != value or value in {float("inf"), float("-inf")}:
            return None
        return value if minimum <= value <= maximum else None


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local pixel-cover hardware simulator")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--url", default=DEFAULT_URL)
    args = parser.parse_args()
    parsed = urlsplit(args.url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        parser.error("--url must be an HTTPS URL without credentials or query values")
    if not 1 <= args.port <= 65_535:
        parser.error("--port must be between 1 and 65535")
    return args


def main() -> None:
    args = _arguments()
    token = os.getenv("API_TOKEN", "")
    server = SimulatorServer(
        ("127.0.0.1", args.port),
        Handler,
        args.url,
        token,
    )
    print(f"Simulator: http://127.0.0.1:{args.port}")
    print(f"Upstream: {args.url.rstrip('/')}")
    print(f"API token configured: {'yes' if token else 'no'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping simulator.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
