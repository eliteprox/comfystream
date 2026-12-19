import asyncio
import contextlib
import logging
import queue
from typing import List

from comfy.api.components.schema.prompt import PromptDictInput
from comfy.cli_args_types import Configuration
from comfy.client.embedded_comfy_client import EmbeddedComfyClient
from comfy.distributed.process_pool_executor import ProcessPoolExecutor
from stream_pack.channels import SessionChannels, bind_worker_channels
from stream_pack.reset import scrub_worker

from comfystream.exceptions import ComfyStreamInputTimeoutError
from comfystream.utils import convert_prompt, get_default_workflow

logger = logging.getLogger(__name__)

# How long a stop waits for the running workflow before killing its worker.
# LoadTensor gives up on input after about a second; a model warmup can run longer.
EXECUTION_DRAIN_TIMEOUT_S = 60.0


def _init_workflow_worker(channels) -> None:
    # Importing this module in the worker loads comfystream.exceptions, which
    # makes the input-timeout error picklable before any workflow can raise it.
    bind_worker_channels(channels)


def _consume_result(future: asyncio.Future) -> None:
    # The runner may have stopped waiting; read the outcome so asyncio does not
    # report it as never retrieved.
    if not future.cancelled():
        future.exception()


class ComfyStreamClient:
    def __init__(self, max_workers: int = 1, **kwargs):
        config = Configuration(**kwargs)
        if max_workers != 1:
            raise ValueError("A live session owns exactly one workflow worker")
        self._session_channels = SessionChannels()
        self._closed = False
        self.channels = self._session_channels.io
        self._process_executor = ProcessPoolExecutor(
            max_workers=1, initializer=_init_workflow_worker, initargs=(self.channels,)
        )
        self.comfy_client = EmbeddedComfyClient(config, executor=self._process_executor)
        self.current_prompts = []
        self._cleanup_lock = asyncio.Lock()
        self._prompt_update_lock = asyncio.Lock()

        # PromptRunner state
        self._shutdown_event = asyncio.Event()
        self._run_enabled_event = asyncio.Event()
        self._input_waiting = asyncio.Event()
        self._runner_task = None
        # The prompt running in the worker process. Cancelling it makes the pebble
        # pool kill and respawn the worker, which drops every loaded model and the
        # node cache, so stops let it finish instead.
        self._execution: asyncio.Future | None = None

    async def set_prompts(self, prompts: List[PromptDictInput]):
        """Set new prompts, replacing any existing ones.

        Args:
            prompts: List of prompt dictionaries to set

        Raises:
            ValueError: If prompts list is empty
            Exception: If prompt conversion or validation fails
        """
        if not prompts:
            raise ValueError("Cannot set empty prompts list")

        # Pause runner while swapping prompts to avoid interleaving
        was_running = self._run_enabled_event.is_set()
        self._run_enabled_event.clear()
        self.current_prompts = [convert_prompt(prompt) for prompt in prompts]
        logger.info(f"Configured {len(self.current_prompts)} prompt(s)")
        # Ensure runner exists (IDLE until resumed)
        await self.ensure_prompt_tasks_running()
        if was_running:
            self._run_enabled_event.set()

    async def update_prompts(self, prompts: List[PromptDictInput]):
        async with self._prompt_update_lock:
            # TODO: currently under the assumption that only already running prompts are updated
            if len(prompts) != len(self.current_prompts):
                raise ValueError(
                    "Number of updated prompts must match the number of currently running prompts."
                )
            # Validation step before updating the prompt, only meant for a single prompt for now
            for idx, prompt in enumerate(prompts):
                converted_prompt = convert_prompt(prompt)
                try:
                    # Lightweight validation by queueing is retained for compatibility
                    await self.comfy_client.queue_prompt(converted_prompt)
                    self.current_prompts[idx] = converted_prompt
                except Exception as e:
                    raise Exception(f"Prompt update failed: {str(e)}") from e

    async def ensure_prompt_tasks_running(self):
        # Ensure the single runner task exists (does not force running)
        if self._runner_task and not self._runner_task.done():
            return
        if not self.current_prompts:
            return
        self._shutdown_event.clear()
        self._runner_task = asyncio.create_task(self._runner_loop())

    async def _runner_loop(self):
        try:
            while not self._shutdown_event.is_set():
                # IDLE until running is enabled
                await self._run_enabled_event.wait()
                # Snapshot prompts without holding the lock during network I/O
                async with self._prompt_update_lock:
                    prompts_snapshot = list(self.current_prompts)
                for prompt_index, prompt in enumerate(prompts_snapshot):
                    if self._shutdown_event.is_set() or not self._run_enabled_event.is_set():
                        break
                    try:
                        await self._execute(prompt)
                    except asyncio.CancelledError:
                        raise
                    except ComfyStreamInputTimeoutError:
                        # Park until a frame arrives. Re-queueing here re-runs the whole
                        # graph once a second and never stops when nobody is sending video.
                        logger.info(
                            "Input for prompt %s timed out; waiting for the next frame",
                            prompt_index,
                        )
                        await self._park_until_input()
                        continue
                    except Exception as e:
                        logger.error("Workflow execution failed")
                        logger.info("Stopping prompt execution and returning to passthrough mode")

                        # Stop running and switch to default passthrough workflow
                        await self._fallback_to_passthrough()
                        break
        except asyncio.CancelledError:
            pass

    async def _execute(self, prompt) -> None:
        execution = asyncio.ensure_future(self.comfy_client.queue_prompt(prompt))
        execution.add_done_callback(_consume_result)
        self._execution = execution
        # A cancelled runner stops waiting here; the worker finishes the prompt.
        await asyncio.shield(execution)

    async def wait_for_execution(self, timeout: float = EXECUTION_DRAIN_TIMEOUT_S) -> None:
        """Wait for the prompt running in the worker, killing the worker only on timeout."""
        execution = self._execution
        if execution is None or execution.done():
            return
        done, _ = await asyncio.wait({execution}, timeout=timeout)
        if not done:
            logger.warning(
                "Workflow still running after %.0fs; stopping its worker process", timeout
            )
            execution.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await execution

    async def cleanup(self):
        if self._closed:
            return
        # Signal runner to shutdown
        self._shutdown_event.set()
        if self._runner_task:
            self._runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner_task
            self._runner_task = None

        # Pause running
        self._run_enabled_event.clear()

        async with self._cleanup_lock:
            if getattr(self.comfy_client, "is_running", False):
                try:
                    await self.comfy_client.__aexit__()
                except Exception as e:
                    logger.error(f"Error during ComfyClient cleanup: {e}")

            await self.cleanup_queues()
            self._process_executor.stop()
            await asyncio.to_thread(self._process_executor.join)
            self._session_channels.close()
            self._closed = True
            logger.info("Client cleanup complete")

    def pause_prompts(self):
        """Pause prompt execution loops without canceling underlying tasks."""
        self._run_enabled_event.clear()
        logger.debug("Prompt execution paused")

    async def resume_prompts(self):
        """Resume prompt execution loops."""
        await self.ensure_prompt_tasks_running()
        self._run_enabled_event.set()
        logger.debug("Prompt execution resumed")

    async def stop_prompts(self, cleanup: bool = False):
        """Stop running prompts by canceling their tasks.

        Args:
            cleanup: If True, perform full cleanup including queue clearing and
                client shutdown. If False, only cancel prompt tasks.
        """
        await self.stop_prompts_immediately()

        if cleanup:
            await self.cleanup()
            logger.info("Prompts stopped with full cleanup")
        else:
            logger.debug("Prompts stopped (tasks cancelled)")

    async def cleanup_queues(self, *, clear_node_cache: bool = True):
        # Clear prompt/node caches in the process that owns them, keeping model
        # weights reusable without retaining a previous customer's frame history.
        # Without clear_node_cache, loader outputs (models, engines) stay cached and
        # only nodes whose inputs changed run again.
        if clear_node_cache:
            await self.comfy_client.clear_cache(unload_models=False)
        self.comfy_client.history.clear()
        await self.scrub_worker()
        while not self.channels.image_inputs.empty():
            self.channels.image_inputs.get()

        while not self.channels.audio_inputs.empty():
            self.channels.audio_inputs.get()

        while not self.channels.image_outputs.empty():
            await self.channels.image_outputs.get()

        while not self.channels.audio_outputs.empty():
            await self.channels.audio_outputs.get()

        while not self.channels.text_outputs.empty():
            await self.channels.text_outputs.get()

    async def scrub_worker(self) -> None:
        """Reset per-customer node state inside the ComfyUI worker process."""
        await asyncio.get_running_loop().run_in_executor(self._process_executor, scrub_worker)

    async def stop_prompts_immediately(self):
        """Stop scheduling prompts and wait for the one in the worker to finish."""
        self._run_enabled_event.clear()
        if self._runner_task:
            self._runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner_task
            self._runner_task = None
        await self.wait_for_execution()

    async def _fallback_to_passthrough(self):
        """Switch to default passthrough workflow when an error occurs."""
        try:
            if self.current_prompts == [convert_prompt(get_default_workflow())]:
                self._run_enabled_event.clear()
                return
            # Pause the runner
            self._run_enabled_event.clear()

            # Set to default passthrough workflow
            default_workflow = get_default_workflow()
            async with self._prompt_update_lock:
                self.current_prompts = [convert_prompt(default_workflow)]

            logger.info("Switched to default passthrough workflow")

            # Resume the runner with passthrough workflow
            self._run_enabled_event.set()

        except Exception as e:
            logger.error(f"Failed to fallback to passthrough: {str(e)}")
            # If fallback fails, just pause execution
            self._run_enabled_event.clear()

    def put_video_input(self, frame):
        if self.channels.image_inputs.full():
            with contextlib.suppress(queue.Empty):
                self.channels.image_inputs.get_nowait()
        self.channels.image_inputs.put(frame)
        self._input_waiting.set()

    def put_audio_input(self, frame):
        self.channels.audio_inputs.put(frame)
        self._input_waiting.set()

    async def _park_until_input(self) -> None:
        """Block the runner until a frame is queued or streaming is paused.

        The loaded model stays resident. Pausing or stopping streaming ends the
        wait so an idle pipeline does not keep executing.
        """
        while self._run_enabled_event.is_set() and not self._shutdown_event.is_set():
            if not self.channels.image_inputs.empty() or not self.channels.audio_inputs.empty():
                return
            self._input_waiting.clear()
            if not self.channels.image_inputs.empty() or not self.channels.audio_inputs.empty():
                return
            try:
                await asyncio.wait_for(self._input_waiting.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

    async def get_video_output(self):
        return await self.channels.image_outputs.get()

    async def get_audio_output(self):
        return await self.channels.audio_outputs.get()

    async def get_text_output(self):
        try:
            return self.channels.text_outputs.get_nowait()
        except (asyncio.QueueEmpty, queue.Empty):
            # Expected case - queue is empty, no text available
            return None
        except Exception as e:
            # Unexpected errors logged for debugging
            logger.warning(f"Unexpected error in get_text_output: {e}")
            return None

    async def get_available_nodes(self):
        """Get metadata and available nodes info in a single pass"""
        # TODO: make it for for multiple prompts
        if not self.current_prompts:
            return {}

        try:
            from comfy.nodes.package import import_all_nodes_in_workspace

            nodes = import_all_nodes_in_workspace()

            all_prompts_nodes_info = {}

            for prompt_index, prompt in enumerate(self.current_prompts):
                # Get set of class types we need metadata for, excluding LoadTensor and SaveTensor
                needed_class_types = {node.get("class_type") for node in prompt.values()}
                remaining_nodes = {node_id for node_id, node in prompt.items()}
                nodes_info = {}

                # Only process nodes until we've found all the ones we need
                for class_type, node_class in nodes.NODE_CLASS_MAPPINGS.items():
                    if not remaining_nodes:  # Exit early if we've found all needed nodes
                        break

                    if class_type not in needed_class_types:
                        continue

                    # Get metadata for this node type (same as original get_node_metadata)
                    input_data = (
                        node_class.INPUT_TYPES() if hasattr(node_class, "INPUT_TYPES") else {}
                    )
                    input_info = {}

                    # Process required inputs
                    if "required" in input_data:
                        for name, value in input_data["required"].items():
                            if isinstance(value, tuple):
                                if len(value) == 1 and isinstance(value[0], list):
                                    # Handle combo box case where value is ([option1, option2, ...],)
                                    input_info[name] = {
                                        "type": "combo",
                                        "value": value[0],  # The list of options becomes the value
                                    }
                                elif len(value) == 2:
                                    input_type, config = value
                                    input_info[name] = {
                                        "type": input_type,
                                        "required": True,
                                        "min": config.get("min", None),
                                        "max": config.get("max", None),
                                        "widget": config.get("widget", None),
                                    }
                                elif len(value) == 1:
                                    # Handle simple type case like ('IMAGE',)
                                    input_info[name] = {"type": value[0]}
                            else:
                                logger.error(
                                    f"Unexpected structure for required input {name}: {value}"
                                )

                    # Process optional inputs with same logic
                    if "optional" in input_data:
                        for name, value in input_data["optional"].items():
                            if isinstance(value, tuple):
                                if len(value) == 1 and isinstance(value[0], list):
                                    # Handle combo box case where value is ([option1, option2, ...],)
                                    input_info[name] = {
                                        "type": "combo",
                                        "value": value[0],  # The list of options becomes the value
                                    }
                                elif len(value) == 2:
                                    input_type, config = value
                                    input_info[name] = {
                                        "type": input_type,
                                        "required": False,
                                        "min": config.get("min", None),
                                        "max": config.get("max", None),
                                        "widget": config.get("widget", None),
                                    }
                                elif len(value) == 1:
                                    # Handle simple type case like ('IMAGE',)
                                    input_info[name] = {"type": value[0]}
                            else:
                                logger.error(
                                    f"Unexpected structure for optional input {name}: {value}"
                                )

                    # Now process any nodes in our prompt that use this class_type
                    for node_id in list(remaining_nodes):
                        node = prompt[node_id]
                        if node.get("class_type") != class_type:
                            continue

                        node_info = {"class_type": class_type, "inputs": {}}

                        if "inputs" in node:
                            for input_name, input_value in node["inputs"].items():
                                input_metadata = input_info.get(input_name, {})
                                node_info["inputs"][input_name] = {
                                    "value": input_value,
                                    "type": input_metadata.get("type", "unknown"),
                                    "min": input_metadata.get("min", None),
                                    "max": input_metadata.get("max", None),
                                    "widget": input_metadata.get("widget", None),
                                }
                                # For combo type inputs, include the list of options
                                if input_metadata.get("type") == "combo":
                                    node_info["inputs"][input_name]["value"] = input_metadata.get(
                                        "value", []
                                    )

                        nodes_info[node_id] = node_info
                        remaining_nodes.remove(node_id)

                    all_prompts_nodes_info[prompt_index] = nodes_info

            return all_prompts_nodes_info

        except Exception as e:
            logger.error(f"Error getting node info: {str(e)}")
            return {}
