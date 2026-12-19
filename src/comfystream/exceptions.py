"""Compatibility imports for migrated stream exceptions."""
from stream_pack.legacy.exceptions import (
    ComfyStreamAudioBufferError,
    ComfyStreamInputTimeoutError,
    ComfyStreamTimeoutFilter,
    log_comfystream_error,
)


def _rebuild_exception(cls, args, state):
    exc = cls.__new__(cls)
    Exception.__init__(exc, *args)
    exc.__dict__.update(state)
    return exc


def _reduce_exception(self):
    return _rebuild_exception, (type(self), self.args, dict(self.__dict__))


# A live session's workflow runs in a pebble pool worker, and LoadTensor raises
# ComfyStreamInputTimeoutError there whenever no frame arrives in time. The
# stream_pack class passes only the formatted message to Exception.__init__, so
# the default pickling calls cls(message) in the parent and fails. pebble treats
# a result it cannot unpickle as a broken pool and fails every later task.
# Rebuilding from the instance state keeps the subclasses' own fields too.
ComfyStreamInputTimeoutError.__reduce__ = _reduce_exception
