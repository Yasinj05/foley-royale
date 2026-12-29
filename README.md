# Pixel Cover API

Standalone FastAPI service for identifying music clips and returning pixel-ready
cover art. This repository root is the Belmo service root; set `API_TOKEN` in
Belmo's secret environment settings. Cloudflare terminates HTTPS on port 443;
forward requests to the service's `PORT` (default `8000`). The app listens on
`0.0.0.0`.

## Belmo deployment

For plans that do not support custom Dockerfiles, select the **Python** build
pack (not Django) with the repository root as the base directory. The checked-in
Nixpacks configuration pins Python 3.12, installs `ffmpeg`, installs
`requirements.txt`, and starts Uvicorn. Leave custom build and start commands
unset so the buildpack uses that configuration. Set `API_TOKEN` as a secret
environment variable; do not set `ALLOW_UNAUTH=1` in deployment.

The Dockerfile is also kept for plans that support custom Dockerfiles.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `8000` | HTTP port inside the container |
| `API_TOKEN` | empty | Required for protected routes; requests fail closed if unset |
| `ALLOW_UNAUTH` | `0` | Set to exactly `1` only for local testing |
| `SHAZAM_PROXY` | empty | Optional HTTP/SOCKS proxy passed to ShazamIO |
| `MAX_AUDIO_BYTES` | `1048576` | Maximum streamed audio request size |
| `RATE_LIMIT_PER_MIN` | `12` | Maximum identify requests per minute per service instance |
| `DEFAULT_GRID` | `48` | Default pixel grid; must be a supported grid size |
| `COVER_CACHE_TTL_SECONDS` | `3600` | Processed cover cache lifetime |
| `MAX_CHUNK_BYTES` | `24576` | Maximum streamed `/identify/chunk` request size |
| `CHUNK_SESSION_TTL_SECONDS` | `60` | Idle chunk-session lifetime |
| `MAX_ACTIVE_SESSIONS` | `16` | Maximum in-memory chunk sessions |
| `RESULT_TTL_SECONDS` | `90` | Lifetime of a paged result |
| `MAX_PENDING_RESULTS` | `16` | Maximum in-memory paged results |
| `MAX_RESULT_CHUNK_BYTES` | `24576` | Maximum `/identify/result` slice size; must be at least `12288` |
| `MAX_RESULT_BYTES` | `512000` | Maximum stored paged response size |

`GET /health` is public and makes no network or dependency calls. All other
routes require `Authorization: Bearer <API_TOKEN>`.

## Endpoints

- `POST /debug/upload`: streams and counts a binary body without contacting
  Shazam. It accepts chunked HTTP/1.1 bodies and enforces the audio size cap.
- `POST /identify`: streams audio into memory up to the configured cap.
  `format=pcm16` (default) accepts raw mono signed little-endian 16-bit PCM at
  16 kHz and wraps it as WAV in memory; `format=auto` passes a WAV, MP3, M4A, or
  OGG container to ShazamIO. Grid choices are `24,32,40,48,60,80,120,240`.
  Saturation and contrast are clamped to `0.5..2.0`.
- `POST /identify/chunk`: protected, bounded in-memory upload sessions with
  codecs `ima_adpcm`, `pcm16`, and `mulaw`. Send `session`, `seq`, and
  `sampleRate`; mark the last request with `final=1` and `total`. For IMA ADPCM,
  each chunk starts with a little-endian `<hBB` predictor/index/reserved header,
  followed by low-nibble-first Intel/DVI IMA ADPCM. Pass `samples` to trim an
  encoder's padded final nibble. Retries overwrite the same sequence number.
  Chunk uploads close the connection after each response; only finalization
  consumes the recognition rate limit. On the final request, `delivery=paged`
  returns a result ticket, while `delivery=auto` pages responses larger than
  24,576 bytes; both use authenticated `GET /identify/result` slices.

`response=json` returns track metadata and theme only. `response=png` returns a
240x320 preview (240x240 nearest-neighbor pixel cover plus an 80px theme bar).
The default `response=binary` returns the following frame:

| Offset | Size | Meaning |
| --- | --- | --- |
| `0` | 4 bytes | ASCII magic `PXCV` |
| `4` | 1 byte | Format version `0x01` |
| `5` | 4 bytes | UTF-8 metadata byte length `N`, unsigned big-endian |
| `9` | `N` bytes | UTF-8 JSON metadata |
| `9 + N` | `pixelBytes` | Row-major RGB565 pixels |

The JSON metadata includes `ok`, `trackId`, `title`, `artist`, `coverUrl`,
`coverSource` (`shazam`, `itunes`, or `shazam_fallback`), `grid`, `encoding`
(`rgb565be`), `pixelBytes`, `theme`, and `processingMs`. Solid Shazam artwork
is skipped in favor of matching iTunes artwork when available; if every valid
candidate is solid, the last candidate is explicitly marked `shazam_fallback`.
Each RGB565 pixel is two **big-endian** bytes (high byte first), suitable for
ST7789/TFT_eSPI; total pixel bytes are exactly `grid * grid * 2`.

## Local run and tests

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
# Use a private local token, or set ALLOW_UNAUTH=1 only for local testing.
export API_TOKEN='replace-with-a-local-test-token'
uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
```

In another terminal:

```sh
source .venv/bin/activate
pytest
```

Non-PCM recognition requires `ffmpeg`; the Docker image installs it. Build the
standalone image from the repository root with `docker build -t pixel-cover-api .`.

The CLI can check ShazamIO connectivity from the running container or its
environment:

```sh
python scripts/test_shazam.py path/to/clip.wav
```

Verify chunked uploads over fresh HTTP connections with:

```sh
python scripts/test_chunked_upload.py --url https://your-service.example \
  --input clip.pcm
```

The CLI defaults to `--delivery auto`; use `--delivery inline` or
`--delivery paged` to select another result mode. Set `API_TOKEN` in the
environment or pass `--token` locally.

## Local hardware simulator

The standalone workbench under `simulator/` listens only on `127.0.0.1`, keeps
`API_TOKEN` in its Python proxy, and forwards each chunk over a fresh HTTPS
connection with `Connection: close`. It is excluded from the Docker build.
The proxy uses `httpx` when installed and falls back to Python's standard
library HTTP client otherwise. For large binary grids it requests paged
delivery and assembles the slices transparently before returning the PXCV frame
to the browser. Run:

```sh
export API_TOKEN='your-service-token'
python3 simulator/server.py
```

Open `http://127.0.0.1:8787` in a browser. Use `--url` and `--port` to override
the upstream service and local port. The simulator supports microphone capture,
audio files, ESP32-style upload pacing/retries, and direct `PXCV` frame rendering.
