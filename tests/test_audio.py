from __future__ import annotations

import math
import struct

import pytest

from app.audio import (
    AudioFormatError,
    decode_audio_chunk,
    decode_ima_adpcm_chunk,
    encode_ima_adpcm_chunk,
)


def _pcm16(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def test_ima_adpcm_sine_round_trip_has_acceptable_snr() -> None:
    sample_rate = 16_000
    samples = [
        round(12_000 * math.sin(2 * math.pi * 440 * index / sample_rate))
        for index in range(8_001)
    ]

    encoded = encode_ima_adpcm_chunk(_pcm16(samples))
    decoded = decode_ima_adpcm_chunk(encoded)
    actual = struct.unpack(f"<{len(samples)}h", decoded)
    signal_power = sum(sample * sample for sample in samples) / len(samples)
    noise_power = (
        sum((sample - restored) ** 2 for sample, restored in zip(samples, actual))
        / len(samples)
    )

    assert 20 * math.log10(signal_power**0.5 / noise_power**0.5) > 20


def test_ima_adpcm_odd_and_even_sample_counts() -> None:
    odd_samples = [100, 500, -250]
    odd_encoded = encode_ima_adpcm_chunk(_pcm16(odd_samples))
    odd_decoded = decode_ima_adpcm_chunk(odd_encoded)
    assert len(odd_decoded) == len(odd_samples) * 2

    even_samples = [100, 500, -250, 900]
    even_encoded = encode_ima_adpcm_chunk(_pcm16(even_samples))
    even_decoded = decode_ima_adpcm_chunk(even_encoded)
    assert len(even_decoded) == (len(even_samples) + 1) * 2
    trimmed = decode_audio_chunk(even_encoded, "ima_adpcm", len(even_samples))
    assert len(trimmed) == len(even_samples) * 2
    assert trimmed == even_decoded[: len(even_samples) * 2]

    nibble_order = encode_ima_adpcm_chunk(_pcm16([0, 1000, -1000]))
    assert nibble_order[4] == 0xF7
    padded = encode_ima_adpcm_chunk(_pcm16([0, 1000]))
    assert padded[4] == 0x07


def test_ima_adpcm_clamps_step_index_and_rejects_short_header() -> None:
    decoded = decode_ima_adpcm_chunk(struct.pack("<hBB", 1234, 255, 0) + b"\x00")
    assert struct.unpack_from("<h", decoded)[0] == 1234
    assert len(decoded) == 6

    with pytest.raises(AudioFormatError, match="header"):
        decode_ima_adpcm_chunk(b"\x00\x00\x00")


def test_pcm16_and_mulaw_decode_validate_chunks() -> None:
    from app.audio import decode_audio_chunk, encode_mulaw

    samples = [0, 1000, -1000]
    pcm_data = _pcm16(samples)
    assert decode_audio_chunk(pcm_data, "pcm16") == pcm_data
    assert len(decode_audio_chunk(encode_mulaw(pcm_data), "mulaw")) == len(pcm_data)

    with pytest.raises(AudioFormatError, match="even"):
        decode_audio_chunk(b"\x00", "pcm16")
