"""The voice agent's compose file belongs to no host, and each host's settings are complete."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = (ROOT / "docker-compose.voice-runner.yml").read_text()
REQUIRED = set(re.findall(r"\$\{(\w+):\?", COMPOSE))
SECRETS = {"LIVEPEER_ORCH_SECRET", "VOICE_LLM_API_KEY"}
HOSTS = sorted((ROOT / "deploy/voice").glob("*.env"))


def settings(path):
    lines = [line for line in path.read_text().splitlines() if line and not line.startswith("#")]
    return dict(line.split("=", 1) for line in lines)


def test_the_compose_file_names_no_host():
    services = "\n".join(line.split(" #")[0] for line in COMPOSE.splitlines())
    assert not re.search(r"GPU-[0-9a-f]{8}|eliteencoder|192\.168\.", services)
    assert "build" not in yaml.safe_load(COMPOSE)["services"]["comfystream-voice-runner"]


@pytest.mark.parametrize("path", HOSTS, ids=lambda path: path.stem)
def test_a_host_sets_everything_but_its_secrets(path):
    values = settings(path)
    assert REQUIRED - SECRETS <= {name for name, value in values.items() if value}
    assert not SECRETS & set(values)
    assert re.fullmatch(r"[0-9a-f]{40}", values["VOICE_REVISION"])


def test_the_secret_is_not_on_a_command_line():
    for service in yaml.safe_load(COMPOSE)["services"].values():
        assert "ORCH_SECRET" not in str(service["command"])
