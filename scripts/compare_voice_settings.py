"""Name everything that recreating the voice agent would change. Prints names, never values.

usage: scripts/compare_voice_settings.py RUNNING.json NEW.json
  RUNNING.json  docker inspect voice-runner-comfystream
  NEW.json      docker compose ... config --format json
Both files hold secrets: keep them mode 0600 on the host and delete them afterwards.
The image is checked separately, by ID.
"""

import json
import sys

EXPECTED = {"VOICE_LLM_URL", "VOICE_LLM_MODEL", "VOICE_LLM_API_KEY"}


def flags(command):
    return dict(part.split("=", 1) if "=" in part else (part, "") for part in command or [])


def differing(old, new):
    return {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}


def main(running_path, new_path):
    running = json.load(open(running_path))[0]
    new = json.load(open(new_path))["services"]["comfystream-voice-runner"]
    new_env = {name: value or "" for name, value in new["environment"].items()}
    old_env = dict(item.split("=", 1) for item in running["Config"]["Env"])
    # The image sets variables of its own, so only compare what compose or the voice agent owns.
    old_env = {n: v for n, v in old_env.items() if n in new_env or n.startswith("VOICE_")}
    changed = differing(old_env, new_env)
    changed |= differing(flags(running["Config"]["Cmd"]), flags(new["command"]))
    old_mounts = {m["Destination"]: m["Source"] for m in running["Mounts"] if m["Type"] == "bind"}
    new_mounts = {m["target"]: m["source"] for m in new.get("volumes", []) if m["type"] == "bind"}
    changed |= {f"mount {target}" for target in differing(old_mounts, new_mounts)}
    unexpected = sorted(changed - EXPECTED)
    print("expected changes:", ", ".join(sorted(changed & EXPECTED)) or "none")
    print("UNEXPECTED changes:", ", ".join(unexpected) or "none")
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
