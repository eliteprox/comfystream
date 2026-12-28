"""Catch drift between runner registration calls and the pinned SDK."""

import ast
import importlib.util
import inspect
from pathlib import Path

import pytest
from livepeer_gateway.live_runner import register_runner


@pytest.mark.parametrize(
    "module",
    [
        "comfystream.realtime.worker",
        "comfystream.server.live_runner",
        "comfystream.server.ffmpeg_runner",
        "comfystream.server.manifest_runner",
    ],
)
def test_registration_keywords_match_installed_sdk(module):
    source = Path(importlib.util.find_spec(module).origin).read_text()
    calls = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "register_runner"
    ]
    assert calls
    for call in calls:
        assert all(keyword.arg is not None for keyword in call.keywords)
        inspect.signature(register_runner).bind(
            None, **{keyword.arg: None for keyword in call.keywords}
        )


@pytest.mark.asyncio
async def test_pinned_sdk_mutations_reach_heartbeat_payload(monkeypatch):
    from livepeer_gateway.live_runner import LiveRunnerRegistration

    from comfystream.sdk_compat import update_registration

    registration = object.__new__(LiveRunnerRegistration)
    seen = []

    async def send():
        seen.append((registration._metadata, registration._status))

    monkeypatch.setattr(registration, "_send_heartbeat", send)
    await update_registration(registration, metadata='{"runner_contract":1}', status="busy")
    await update_registration(registration, status="ready")
    assert seen == [('{"runner_contract":1}', "busy"), ('{"runner_contract":1}', "ready")]


@pytest.mark.asyncio
async def test_pinned_sdk_session_end_frees_capacity_in_heartbeat(monkeypatch):
    from livepeer_gateway.live_runner import LiveRunnerRegistration

    from comfystream.sdk_compat import note_session_ended

    registration = object.__new__(LiveRunnerRegistration)
    registration._active_sessions = {"session_a": "token", "session_b": ""}
    registration._metadata = '{"compute":"loading"}'
    seen = []

    async def send():
        seen.append((registration.active_session_ids, registration._metadata))

    monkeypatch.setattr(registration, "_send_heartbeat", send)
    await note_session_ended(registration, "session_a", metadata='{"compute":"warm"}')
    await note_session_ended(registration, "session_a")
    assert seen == [
        (("session_b",), '{"compute":"warm"}'),
        (("session_b",), '{"compute":"warm"}'),
    ]


def test_realtime_worker_calls_only_methods_the_pinned_sdk_has():
    from livepeer_gateway.live_runner import LiveRunnerRegistration

    source = Path(importlib.util.find_spec("comfystream.realtime.worker").origin).read_text()
    called = {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "registration"
        or isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "registration"
    }
    assert called
    missing = {name for name in called if not hasattr(LiveRunnerRegistration, name)}
    assert not missing, f"worker calls registration methods the pinned SDK lacks: {missing}"
