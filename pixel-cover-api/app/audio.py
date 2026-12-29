from __future__ import annotations

import io
import wave


class AudioFormatError(ValueError):
    pass


def pcm16_to_wav(pcm_data: bytes) -> bytes:
    if len(pcm_data) % 2:
        raise AudioFormatError("pcm16 data must contain whole samples")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16_000)
        wav_file.writeframes(pcm_data)
    return output.getvalue()
