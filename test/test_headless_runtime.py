import importlib
import runpy
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
configure = runpy.run_path(str(ROOT / "docker/configure_headless_runtime.py"))


@pytest.fixture
def packages(tmp_path):
    """The two installed ComfyUI modules the image build changes, as copies."""
    import comfy.component_model as component_model

    target = tmp_path / "comfy/component_model"
    target.mkdir(parents=True)
    for name in ("package_filesystem.py", "setup.py"):
        shutil.copy(Path(component_model.__path__[0]) / name, target / name)
    return tmp_path


@pytest.fixture
def registry():
    """fsspec's registry without ComfyUI's entry, put back as it was afterwards."""
    entries = importlib.import_module("fsspec.registry")._registry
    before = entries.pop("pkg", None)
    yield
    entries.pop("pkg", None)
    if before is not None:
        entries["pkg"] = before


def test_a_warm_worker_can_set_comfyui_up_again(packages, registry):
    module = packages / "comfy/component_model/package_filesystem.py"
    repeatable = configure["make_filesystem_registration_repeatable"]
    repeatable(packages)
    repeatable(packages)  # A rebuild starts from an image that already has the change.
    # Each run makes a new class, as ComfyUI's reimport does for each later request.
    runpy.run_path(str(module))
    runpy.run_path(str(module))
    assert (packages / "comfy/component_model/setup.py").read_text().count("clobber=True") == 1


def test_an_unknown_comfyui_stops_the_build(packages):
    (packages / "comfy/component_model/setup.py").write_text("")
    with pytest.raises(RuntimeError, match="setup.py"):
        configure["make_filesystem_registration_repeatable"](packages)


def test_stream_pack_node_pack_registers_media_io_without_comfystream(tmp_path):
    """Workers get the I/O nodes from Stream Pack, never from the ComfyStream checkout."""
    import subprocess
    import sys

    pack = tmp_path / "stream_pack_service"
    pack.mkdir()
    (pack / "__init__.py").write_text(configure["STREAM_PACK_SERVICE_INIT"])
    script = f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("stream_pack_service", {str(pack / "__init__.py")!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
names = set(module.NODE_CLASS_MAPPINGS)
expected = {{"LoadTensor", "SaveTensor", "LoadAudioTensor", "SaveAudioTensor", "SaveTextTensor",
            "InvertImage", "FluxKleinStream", "LoadVideoFrame", "StreamPackInput"}}
assert expected <= names, expected - names
assert module.NODE_CLASS_MAPPINGS["LoadTensor"].__module__ == "stream_pack.legacy.load_tensor"
leaked = sorted(name for name in sys.modules if name == "comfystream" or name.startswith("comfystream."))
assert not leaked, leaked
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-3000:]
