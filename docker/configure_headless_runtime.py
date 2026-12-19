"""Configure the existing CUDA runtime without replacing its model assets."""

import os
import site
import sys
from pathlib import Path


def archive(path, destination):
    if path.exists() or path.is_symlink():
        if destination.exists() or destination.is_symlink():
            raise RuntimeError(f"Refusing to overwrite runtime backup: {destination}")
        path.rename(destination)


def make_filesystem_registration_repeatable(packages):
    """Let embedded ComfyUI set itself up again inside a warm worker.

    It reimports these modules for later requests, but fsspec's registry outlives
    them, so the class identity changes and the second registration is refused
    with a ValueError. Every role embeds ComfyUI, so every role needs this.
    """
    for name, old, new in (
        (
            "package_filesystem.py",
            "register_implementation(PkgResourcesFileSystem.protocol, PkgResourcesFileSystem)",
            "register_implementation(PkgResourcesFileSystem.protocol, PkgResourcesFileSystem, clobber=True)",
        ),
        (
            "setup.py",
            "        package_filesystem.PkgResourcesFileSystem,\n    )",
            "        package_filesystem.PkgResourcesFileSystem,\n        clobber=True,\n    )",
        ),
    ):
        module = packages / "comfy/component_model" / name
        text = module.read_text()
        if old not in text and new not in text:
            raise RuntimeError(f"Unsupported ComfyUI filesystem registration: {name}")
        module.write_text(text.replace(old, new))


STREAM_PACK_SERVICE_INIT = """\
\"\"\"Stream Pack nodes for embedded ComfyUI: services, video tools and media I/O.

Only stream_pack is imported here. ComfyStream drives the workflow from outside
the ComfyUI process and binds the tensor cache when the worker starts, so every
ComfyUI instance has its own I/O queues and pipelines run side by side.
\"\"\"
import logging

from stream_pack.nodes import NODE_CLASS_MAPPINGS as _SERVICES
from stream_pack.video_tools.nodes import NODE_CLASS_MAPPINGS as _VIDEO_TOOLS
from stream_pack.legacy.load_tensor import LoadTensor
from stream_pack.legacy.save_tensor import SaveTensor
from stream_pack.legacy.load_audio_tensor import LoadAudioTensor
from stream_pack.legacy.save_audio_tensor import SaveAudioTensor
from stream_pack.legacy.save_text_tensor import SaveTextTensor
from stream_pack.legacy.invert_image import InvertImage
from stream_pack.legacy.flux_klein_stream import FluxKleinStream

NODE_CLASS_MAPPINGS = {**_SERVICES, **_VIDEO_TOOLS}
NODE_CLASS_MAPPINGS.update({c.__name__: c for c in (LoadTensor, SaveTensor, LoadAudioTensor, SaveAudioTensor, SaveTextTensor, InvertImage, FluxKleinStream)})
try:
    from stream_pack.legacy.pitch_shift import PitchShifter
except ImportError as error:  # librosa is optional; the I/O nodes are not.
    logging.getLogger(__name__).warning("PitchShifter unavailable: %s", error)
else:
    NODE_CLASS_MAPPINGS["PitchShifter"] = PitchShifter
"""


def main():
    role = sys.argv[1]
    if role not in {"catalog", "live", "ffmpeg", "combined"}:
        raise ValueError("Unknown runner role")
    packages = Path(site.getsitepackages()[0])
    # A legacy loader takes precedence over the lockfile's NumPy-compatible wheel.
    loader = packages / "cv2" / f"config-{sys.version_info.major}.{sys.version_info.minor}.py"
    if loader.exists():
        archive(loader, loader.with_suffix(".py.legacy"))
    manager = Path("/workspace/ComfyUI/custom_nodes/ComfyUI-Manager/prestartup_script.py")
    if manager.exists():
        archive(manager, manager.with_suffix(".py.disabled-for-headless-runner"))
    custom = Path("/workspace/ComfyUI/custom_nodes")
    custom.mkdir(parents=True, exist_ok=True)
    archive(custom / "comfystream", Path("/opt/legacy-comfystream-custom-node"))
    canonical = custom / "ComfyStreamNodes"
    if canonical.is_symlink() and canonical.resolve() == Path("/opt/migration-source"):
        pass
    else:
        archive(canonical, Path("/opt/legacy-ComfyStreamNodes"))
        canonical.symlink_to("/opt/migration-source")
    # The live base ships ComfyUI-Stream-Pack (node_wrappers only), not the
    # stream_pack pip package's node surface. Register that surface, media I/O
    # included, through a custom-node wrapper so live workers can leave the
    # ComfyStream checkout (ComfyStreamNodes) out of ComfyUI entirely.
    service = custom / "stream_pack_service"
    service.mkdir(parents=True, exist_ok=True)
    (service / "__init__.py").write_text(STREAM_PACK_SERVICE_INIT)
    make_filesystem_registration_repeatable(packages)
    # File tools need this in grandchildren too. Other roles keep their own
    # request-specific input directories instead of forcing the FFmpeg paths.
    (packages / "comfystream-ffmpeg-paths.pth").write_text(
        "import os; os.environ.get('COMFYSTREAM_RUNNER_ROLE') == 'ffmpeg' and __import__('comfystream_ffmpeg_paths')\n"
    )
    selected = Path("/usr/local/bin/comfystream-selected-runner")
    if selected.is_symlink():
        selected.unlink()
    elif selected.exists():
        raise RuntimeError("Selected runner path is occupied")
    if role == "combined":
        # The combined image serves both surfaces from one container; the
        # supervisor starts the catalog app beside the live runner.
        selected.symlink_to(Path(sys.prefix) / "bin" / "comfystream-combined-runner")
    else:
        selected.symlink_to(Path(sys.prefix) / "bin" / f"comfystream-{role}-runner")
    for name in ("catalog", "live", "ffmpeg", "capability"):
        if not os.access(Path(sys.prefix) / "bin" / f"comfystream-{name}-runner", os.X_OK):
            raise RuntimeError(f"Missing installed {name} runner entrypoint")
    if role == "combined" and not os.access(
        Path(sys.prefix) / "bin" / "comfystream-combined-runner", os.X_OK
    ):
        raise RuntimeError("Missing installed combined runner entrypoint")


if __name__ == "__main__":
    main()
