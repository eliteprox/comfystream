"""ComfyStream nodes package"""

import contextlib
import os
import sys

from comfy_compatibility.imports import MAIN_PY, SITE_PACKAGES, ImportContext


def _comfy_import_context():
    """Prefer the installed comfy package while importing the media nodes.

    ImportContext deletes every ``comfy.*`` module from ``sys.modules`` on enter and
    exit. When ``comfy`` already is the installed package (the embedded runtime that
    runs every live workflow), that purge is all it does: the next lazy import loads
    a second copy of ``comfy.cmd.execution`` and ``comfy.nodes_context``, so the
    running worker gets a new PromptExecutor with an empty node cache and imports
    every custom node again. Model loaders then rerun on every prompt.
    """
    comfy = sys.modules.get("comfy")
    location = os.path.normpath(getattr(comfy, "__file__", None) or "")
    if any(part in ("site-packages", "dist-packages") for part in location.split(os.sep)):
        return contextlib.nullcontext()
    return ImportContext("comfy", "comfy_extras", order=[SITE_PACKAGES, MAIN_PY])


with _comfy_import_context():
    from .audio_utils import *
    from .tensor_utils import *
    from .video_stream_utils import *
from . import api, audio_utils, tensor_utils, video_stream_utils, video_tools, web
from .api import *
from .video_tools import *
from .web import *

# Collect all NODE_CLASS_MAPPINGS and NODE_DISPLAY_NAME_MAPPINGS from submodules
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

# Import and update mappings from submodules
for module in [audio_utils, tensor_utils, video_stream_utils, video_tools, api, web]:
    if hasattr(module, "NODE_CLASS_MAPPINGS"):
        NODE_CLASS_MAPPINGS.update(module.NODE_CLASS_MAPPINGS)
    if hasattr(module, "NODE_DISPLAY_NAME_MAPPINGS"):
        NODE_DISPLAY_NAME_MAPPINGS.update(module.NODE_DISPLAY_NAME_MAPPINGS)

# Web directory for UI components
WEB_DIRECTORY = os.path.join(os.path.dirname(os.path.realpath(__file__)), "web")

NODE_DISPLAY_NAME_MAPPINGS["ComfyStreamLauncher"] = "Launch ComfyStream 🚀"

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
