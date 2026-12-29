from __future__ import annotations

import io
import struct
import wave


class AudioFormatError(ValueError):
    pass


STEP_TABLE = (
    7,
    8,
    9,
    10,
    11,
    12,
    13,
    14,
    16,
    17,
    19,
    21,
    23,
    25,
    28,
    31,
    34,
    37,
    41,
    45,
    50,
    55,
    60,
    66,
    73,
    80,
    88,
    97,
    107,
    118,
    130,
    143,
    157,
    173,
    190,
    209,
    230,
    253,
    279,
    307,
    337,
    371,
    408,
    449,
    494,
    544,
    598,
    658,
    724,
    796,
    876,
    963,
    1060,
    1166,
    1282,
    1411,
    1552,
    1707,
    1878,
    2066,
    2272,
    2499,
    2749,
    3024,
    3327,
    3660,
    4026,
    4428,
    4871,
    5358,
    5894,
    6484,
    7132,
    7845,
    8630,
    9493,
    10442,
    11487,
    12635,
    13899,
    15289,
    16818,
    18500,
    20350,
    22385,
    24623,
    27086,
    29794,
    32767,
)
INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)
_MULAW_BIAS = 0x84
_MULAW_CLIP = 32635


def decode_ima_adpcm_chunk(data: bytes) -> bytes:
    if len(data) < 4:
        raise AudioFormatError("ima_adpcm chunk requires a 4-byte header")
    predictor, step_index, _reserved = struct.unpack_from("<hBB", data)
    step_index = min(88, step_index)
    samples = [predictor]

    for packed in data[4:]:
        for nibble in (packed & 0x0F, (packed >> 4) & 0x0F):
            step = STEP_TABLE[step_index]
            difference = step >> 3
            if nibble & 0x01:
                difference += step >> 2
            if nibble & 0x02:
                difference += step >> 1
            if nibble & 0x04:
                difference += step
            predictor += -difference if nibble & 0x08 else difference
            predictor = min(32767, max(-32768, predictor))
            step_index = min(88, max(0, step_index + INDEX_TABLE[nibble]))
            samples.append(predictor)

    return struct.pack(f"<{len(samples)}h", *samples)


def encode_ima_adpcm_chunk(pcm16_bytes: bytes) -> bytes:
    if len(pcm16_bytes) < 2 or len(pcm16_bytes) % 2:
        raise AudioFormatError("pcm16 data must contain whole samples")
    samples = struct.unpack(f"<{len(pcm16_bytes) // 2}h", pcm16_bytes)
    predictor = samples[0]
    step_index = 0
    nibbles: list[int] = []

    for target in samples[1:]:
        step = STEP_TABLE[step_index]
        difference = target - predictor
        nibble = 0
        if difference < 0:
            nibble = 8
            difference = -difference
        delta = step >> 3
        if difference >= step:
            nibble |= 4
            difference -= step
            delta += step
        if difference >= step >> 1:
            nibble |= 2
            difference -= step >> 1
            delta += step >> 1
        if difference >= step >> 2:
            nibble |= 1
            delta += step >> 2

        predictor += -delta if nibble & 0x08 else delta
        predictor = min(32767, max(-32768, predictor))
        step_index = min(88, max(0, step_index + INDEX_TABLE[nibble]))
        nibbles.append(nibble)

    encoded = bytearray(struct.pack("<hBB", samples[0], 0, 0))
    for offset in range(0, len(nibbles), 2):
        low = nibbles[offset]
        high = nibbles[offset + 1] if offset + 1 < len(nibbles) else 0
        encoded.append(low | (high << 4))
    return bytes(encoded)


def _linear_to_mulaw(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    magnitude = min(abs(sample), _MULAW_CLIP) + _MULAW_BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not magnitude & mask:
        exponent -= 1
        mask >>= 1
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def encode_mulaw(pcm16_bytes: bytes) -> bytes:
    if not pcm16_bytes or len(pcm16_bytes) % 2:
        raise AudioFormatError("pcm16 data must contain whole samples")
    return bytes(
        _linear_to_mulaw(sample)
        for (sample,) in struct.iter_unpack("<h", pcm16_bytes)
    )


def _mulaw_to_linear(value: int) -> int:
    value = (~value) & 0xFF
    magnitude = ((value & 0x0F) << 3) + _MULAW_BIAS
    magnitude <<= (value & 0x70) >> 4
    return _MULAW_BIAS - magnitude if value & 0x80 else magnitude - _MULAW_BIAS


def decode_audio_chunk(
    data: bytes, codec: str, sample_count: int | None = None
) -> bytes:
    if codec == "ima_adpcm":
        decoded = decode_ima_adpcm_chunk(data)
        decoded_samples = len(decoded) // 2
        if sample_count is not None:
            if sample_count < 1 or sample_count > decoded_samples:
                raise AudioFormatError("samples is outside decoded chunk length")
            return decoded[: sample_count * 2]
        return decoded
    if codec == "pcm16":
        if not data or len(data) % 2:
            raise AudioFormatError("pcm16 chunk must have an even byte count")
        decoded = data
    elif codec == "mulaw":
        if not data:
            raise AudioFormatError("mulaw chunk must not be empty")
        decoded = struct.pack(
            f"<{len(data)}h", *(_mulaw_to_linear(value) for value in data)
        )
    else:
        raise AudioFormatError("unsupported audio codec")

    if sample_count is not None and sample_count != len(decoded) // 2:
        raise AudioFormatError("samples does not match decoded chunk length")
    return decoded


def pcm16_to_wav(pcm_data: bytes, sample_rate: int = 16_000) -> bytes:
    if len(pcm_data) % 2:
        raise AudioFormatError("pcm16 data must contain whole samples")
    if not 8_000 <= sample_rate <= 48_000:
        raise AudioFormatError("sample rate must be between 8000 and 48000")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_data)
    return output.getvalue()
