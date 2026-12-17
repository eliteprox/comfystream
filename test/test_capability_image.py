"""The capability image installs extras under a lock, so the two have to agree before a host builds it."""

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def test_the_lock_allows_everything_the_image_installs():
    dockerfile = (ROOT / "docker/Dockerfile.capability-runtime").read_text()
    [lock] = re.findall(r"--constraint /opt/migration-source/(\S+)", dockerfile)
    [extras] = re.findall(r'"/opt/migration-source\[([^]]+)\]"', dockerfile)
    pins = {
        canonicalize_name(name): version
        for name, version in re.findall(r"^([\w.-]+)==([^\s;]+)", (ROOT / lock).read_text(), re.M)
    }
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wanted = list(project["dependencies"])
    for extra in extras.split(","):
        wanted += project["optional-dependencies"][extra]
    refused = [
        f"{text} (locked at {pin})"
        for text in wanted
        if (pin := pins.get(canonicalize_name((need := Requirement(text)).name)))
        and not need.specifier.contains(pin, prereleases=True)
    ]
    assert pins and not refused
