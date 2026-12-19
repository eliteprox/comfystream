"""Mutable heartbeat support for the exact gateway SDK pinned by this project."""

import asyncio


def _heartbeat_lock(registration) -> asyncio.Lock:
    # The pinned upstream SDK stores these values in its heartbeat payload but
    # exposes no public mutator; keep this adapter isolated and regression tested.
    if not hasattr(registration, "_send_heartbeat"):
        raise TypeError("Installed gateway SDK has no mutable heartbeat transport")
    lock = getattr(registration, "_comfystream_update_lock", None)
    if lock is None:
        lock = registration._comfystream_update_lock = asyncio.Lock()
    return lock


def _set_metadata(registration, raw) -> None:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1024:
        raise ValueError("Invalid heartbeat metadata")
    registration._metadata = raw


async def update_registration(registration, **changes):
    unsupported = set(changes) - {"metadata", "status"}
    if unsupported:
        raise ValueError("Unsupported heartbeat mutation")
    update = getattr(registration, "update", None)
    if callable(update):
        return await update(**changes)
    async with _heartbeat_lock(registration):
        if "metadata" in changes:
            _set_metadata(registration, changes["metadata"])
        if "status" in changes:
            if changes["status"] not in {"ready", "busy"}:
                raise ValueError("Invalid runner status")
            registration._status = changes["status"]
        await registration._send_heartbeat()


async def note_session_ended(registration, session_id: str, *, metadata: str | None = None):
    """Report a finished session in the next heartbeat, sent now.

    The heartbeat's session_ids is what discovery reports as capacity_used, and
    the pinned SDK drops a session from it only on the orchestrator's O2R
    release event. Sending the heartbeat as the session ends frees the slot
    and publishes the pipeline's current warm/cold metadata in one request.
    """
    note = getattr(registration, "note_session_ended", None)
    if callable(note):
        if metadata is not None:
            await update_registration(registration, metadata=metadata)
        return await note(session_id)
    async with _heartbeat_lock(registration):
        registration._active_sessions.pop(session_id, None)
        if metadata is not None:
            _set_metadata(registration, metadata)
        await registration._send_heartbeat()
