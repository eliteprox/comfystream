"""A workflow's input timeout must cross the pebble pool without breaking it."""

import pickle

import pytest

from comfystream.exceptions import (
    ComfyStreamAudioBufferError,
    ComfyStreamInputTimeoutError,
)


def test_input_timeout_round_trips_through_pickle():
    error = ComfyStreamInputTimeoutError("video", 2.5, {"node": "LoadTensor"})

    restored = pickle.loads(pickle.dumps(error))

    assert type(restored) is ComfyStreamInputTimeoutError
    assert str(restored) == str(error)
    assert restored.input_type == "video"
    assert restored.timeout_seconds == 2.5
    assert restored.details == {"node": "LoadTensor"}


def test_audio_buffer_error_round_trips_through_pickle():
    error = ComfyStreamAudioBufferError(1.0, needed_samples=480, available_samples=12)

    restored = pickle.loads(pickle.dumps(error))

    assert type(restored) is ComfyStreamAudioBufferError
    assert str(restored) == str(error)
    assert restored.needed_samples == 480
    assert restored.available_samples == 12


def test_pool_survives_an_input_timeout_raised_in_its_worker():
    pebble = pytest.importorskip("pebble")
    import multiprocessing

    raise_timeout = (
        "import comfystream.exceptions\n"
        "from stream_pack.legacy.exceptions import ComfyStreamInputTimeoutError as E\n"
        "raise E('video', 0.5)"
    )
    with pebble.ProcessPool(
        max_workers=1, context=multiprocessing.get_context("spawn")
    ) as pool:
        with pytest.raises(ComfyStreamInputTimeoutError):
            pool.schedule(exec, args=(raise_timeout,)).result(timeout=60)
        assert pool.schedule(sum, args=([1, 2, 3],)).result(timeout=60) == 6
