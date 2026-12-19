"""The loaded workflow worker and its node cache survive prompt swaps."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from comfystream.client import ComfyStreamClient

REPO = Path(__file__).resolve().parents[1]


class SlowComfy:
    """A queue_prompt that runs until released, like LoadTensor waiting for input."""

    def __init__(self):
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.cancelled = False
        self.finished = 0

    async def queue_prompt(self, prompt):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            # A cancelled pebble future kills the worker process.
            self.cancelled = True
            raise
        self.finished += 1
        return {}


def _client(comfy) -> ComfyStreamClient:
    client = ComfyStreamClient.__new__(ComfyStreamClient)
    client.comfy_client = comfy
    client.current_prompts = [{"1": {"class_type": "LoadTensor", "inputs": {}}}]
    client._prompt_update_lock = asyncio.Lock()
    client._shutdown_event = asyncio.Event()
    client._run_enabled_event = asyncio.Event()
    client._input_waiting = asyncio.Event()
    client._runner_task = None
    client._execution = None
    return client


@pytest.mark.asyncio
async def test_stopping_prompts_lets_the_running_workflow_finish():
    comfy = SlowComfy()
    client = _client(comfy)
    await client.resume_prompts()
    await asyncio.wait_for(comfy.started.wait(), 1)

    stop = asyncio.create_task(client.stop_prompts_immediately())
    await asyncio.sleep(0.05)
    assert not stop.done(), "stop must wait for the running workflow"
    comfy.release.set()
    await asyncio.wait_for(stop, 1)

    assert comfy.cancelled is False
    assert comfy.finished == 1
    assert client._runner_task is None


@pytest.mark.asyncio
async def test_a_wedged_workflow_is_stopped_after_the_timeout():
    comfy = SlowComfy()
    client = _client(comfy)
    await client.resume_prompts()
    await asyncio.wait_for(comfy.started.wait(), 1)
    client._run_enabled_event.clear()
    client._runner_task.cancel()

    await client.wait_for_execution(timeout=0.05)

    assert comfy.cancelled is True


def test_node_pack_import_keeps_the_running_comfy_modules():
    """Importing the node pack must not swap out the executor that holds the cache."""
    pytest.importorskip("comfy.cmd.execution")
    pytest.importorskip("comfy_compatibility")
    script = f"""
import importlib.util, sys
import comfy.cmd.execution as execution
import comfy.nodes_context as nodes_context
import types
# ComfyUI provides the vanilla ``nodes`` module to custom nodes; a stub will do.
sys.modules["nodes"] = types.SimpleNamespace(LoadImage=type("LoadImage", (), {{}}))
spec = importlib.util.spec_from_file_location(
    "comfystream_node_pack", {str(REPO / "nodes" / "__init__.py")!r},
    submodule_search_locations=[{str(REPO / "nodes")!r}],
)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
try:
    spec.loader.exec_module(module)
except ModuleNotFoundError as error:
    # The UI and API nodes need ComfyUI's server; the media nodes come first.
    assert error.name == "server", error
tensor_nodes = sys.modules["comfystream_node_pack.tensor_utils"]
assert "LoadTensor" in tensor_nodes.NODE_CLASS_MAPPINGS
assert sys.modules["comfy.cmd.execution"] is execution, "comfy.cmd.execution was reloaded"
assert sys.modules["comfy.nodes_context"] is nodes_context, "comfy.nodes_context was reloaded"
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, cwd=REPO / "test"
    )
    assert result.returncode == 0, result.stderr[-3000:]


def test_live_workers_never_load_the_comfystream_checkout():
    from comfystream.realtime.comfy_backend import excluded_custom_nodes

    assert "ComfyStreamNodes" in excluded_custom_nodes()
    # A pipeline that sets its own blacklist still keeps the checkout out.
    assert {"ComfyStreamNodes", "ComfyUI-Manager", "Other"} <= set(excluded_custom_nodes(["Other"]))
