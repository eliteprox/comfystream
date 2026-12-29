"""Encode one synthesized speech WAV into the audio format a request asked for.

The batch speech capability always synthesizes a WAV. The ``openai.speech.v1``
profile answers with the format the caller named, so this turns that WAV into
the bytes and content type for each of the profile's formats. Everything is
mono; the ``pcm`` answer is 24 kHz, as the profile states and as the game uses.
"""

from __future__ import annotations

import io

import av
import numpy as np

# The profile's response formats, and what each encodes to.
SUPPORTED = ("mp3", "opus", "aac", "flac", "wav", "pcm")
# format name -> (muxer format, codec, content type, bit rate or None)
_ENCODE = {
    "mp3": ("mp3", "libmp3lame", "audio/mpeg", 128000),
    "opus": ("opus", "libopus", "audio/opus", 48000),
    "aac": ("adts", "aac", "audio/aac", 96000),
    "flac": ("flac", "flac", "audio/flac", None),
    "wav": ("wav", "pcm_s16le", "audio/wav", None),
}
_PCM = "pcm"
_RATE = 24000
_PCM_TYPE = "audio/L16;rate=24000"
# The lossy codecs take planar float frames; the rest read int16 directly.
_FLOATY = {"libmp3lame", "aac", "libopus"}


def content_type(response_format: str) -> str:
    if response_format == _PCM:
        return _PCM_TYPE
    return _ENCODE[response_format][2]


def load(wav: bytes) -> tuple[np.ndarray, int]:
    """The WAV's audio as 24 kHz mono int16, and its rate (always 24000 here)."""
    container = av.open(io.BytesIO(wav))
    try:
        stream = container.streams.audio[0]
        rate = int(stream.codec_context.sample_rate or _RATE)
        resampler = av.AudioResampler(format="s16", layout="mono", rate=_RATE)
        chunks = []
        for frame in container.decode(stream):
            chunks.extend(f.to_ndarray().reshape(-1) for f in _list(resampler.resample(frame)))
        chunks.extend(f.to_ndarray().reshape(-1) for f in _list(resampler.resample(None)))
    finally:
        container.close()
    if not chunks:
        return np.zeros(0, dtype=np.int16), _RATE
    return np.concatenate(chunks).astype(np.int16), _RATE


def encode(wav: bytes, response_format: str) -> tuple[bytes, str]:
    """The WAV's audio as ``response_format``: (bytes, content type)."""
    samples, rate = load(wav)
    return encode_samples(samples, rate, response_format)


def encode_samples(
    samples: np.ndarray, sample_rate: int, response_format: str
) -> tuple[bytes, str]:
    """Encode mono int16 samples as ``response_format``: (bytes, content type)."""
    if response_format == _PCM:
        return samples.astype(np.int16, copy=False).tobytes(), _PCM_TYPE
    return _mux(samples.astype(np.int16), sample_rate, response_format), content_type(
        response_format
    )


def _mux(samples: np.ndarray, sample_rate: int, response_format: str) -> bytes:
    muxer_format, codec, _, bit_rate = _ENCODE[response_format]
    buffer = io.BytesIO()
    container = av.open(buffer, mode="w", format=muxer_format)
    try:
        stream = container.add_stream(codec, rate=_RATE)
        if bit_rate:
            stream.bit_rate = bit_rate
        resampler = av.AudioResampler(format="s16", layout="mono", rate=_RATE)
        if sample_rate != _RATE:
            resampler = av.AudioResampler(format="s16", layout="mono", rate=_RATE)
        source_resampler = (
            av.AudioResampler(format="fltp", layout="mono", rate=_RATE)
            if codec in _FLOATY
            else None
        )
        for frame in _frames(samples, sample_rate):
            stage = _list(resampler.resample(frame)) if sample_rate != _RATE else [frame]
            for item in stage:
                out = _list(source_resampler.resample(item)) if source_resampler else [item]
                for piece in out:
                    for packet in stream.encode(piece):
                        container.mux(packet)
        for resampler_out in _tail(resampler, sample_rate):
            out = (
                _list(source_resampler.resample(resampler_out))
                if source_resampler
                else [resampler_out]
            )
            for piece in out:
                for packet in stream.encode(piece):
                    container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    finally:
        container.close()
    return buffer.getvalue()


def _frames(samples: np.ndarray, sample_rate: int):
    step = 1024
    for start in range(0, samples.size, step):
        chunk = samples[start : start + step]
        frame = av.AudioFrame.from_ndarray(chunk.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = sample_rate
        yield frame


def _tail(resampler, sample_rate: int):
    if sample_rate == _RATE:
        return []
    flushed = _list(resampler.resample(None))
    return flushed


def _list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]
