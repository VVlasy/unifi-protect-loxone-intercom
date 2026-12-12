"""Tests for the Home Assistant add-on glue: run.sh and the add-on manifest.

run.sh is executed for real (bash + jq) with a temp options.json and a stub
entrypoint that dumps the environment it was handed. The manifest checks catch
release mistakes that would otherwise only show up in the Supervisor: an
option the UI offers but run.sh never maps, a missing help text, or a version
without a CHANGELOG entry.
"""
import json
import os
import re
import subprocess

import pytest
import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDON = os.path.join(REPO, "unifi_protect_loxone_intercom")
RUN_SH = os.path.join(ADDON, "run.sh")


def load_yaml(name):
    with open(os.path.join(ADDON, name)) as f:
        return yaml.safe_load(f)


CONFIG = load_yaml("config.yaml")
TRANSLATIONS = load_yaml(os.path.join("translations", "en.yaml"))


def run_sh(tmp_path, options=None, env=None):
    stub = tmp_path / "entrypoint.sh"
    dump = tmp_path / "env.json"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"python3 -c 'import json,os; json.dump(dict(os.environ), open(\"{dump}\", \"w\"))'\n")
    stub.chmod(0o755)
    e = {"PATH": os.environ["PATH"], "ENTRYPOINT": str(stub),
         "OPTIONS_JSON": str(tmp_path / "options.json")}
    if options is not None:
        (tmp_path / "options.json").write_text(json.dumps(options))
    e.update(env or {})
    p = subprocess.run(["bash", RUN_SH], env=e, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stdout + p.stderr
    with open(dump) as f:
        return json.load(f), p.stdout


def production_like_options():
    opts = dict(CONFIG["options"])
    opts.update({
        "protect_camera_path": "rtspx://192.168.1.10:7441/abc",
        "protect_base": "https://192.168.1.10",
        "protect_api_key": "key",
        "camera_id": "cam1",
        "sip_external_address": "sip.example.com",
        "sip_local_net": "192.168.1.0/24,192.168.2.0/24",
        "mjpeg_auth_user": "root",
        "mjpeg_auth_pass": "secret",
        "max_call_secs": 900,
    })
    return opts


def test_options_map_to_env(tmp_path):
    env, out = run_sh(tmp_path, production_like_options())
    assert "Home Assistant mode" in out
    assert env["PROTECT_CAMERA_PATH"] == "rtspx://192.168.1.10:7441/abc"
    assert env["PROTECT_BASE"] == "https://192.168.1.10"
    assert env["PROTECT_API_KEY"] == "key"
    assert env["CAMERA_ID"] == "cam1"
    assert env["SIP_EXTERNAL_ADDRESS"] == "sip.example.com"
    assert env["SIP_LOCAL_NET"] == "192.168.1.0/24,192.168.2.0/24"
    assert env["MJPEG_AUTH_USER"] == "root"
    assert env["MJPEG_AUTH_PASS"] == "secret"
    assert env["MJPEG_FPS"] == "10"
    assert env["MAX_CALL_SECS"] == "900"
    assert env["DOORBELL_EXTENSION"] == "9900"
    # bool false is exported as the string "false", which entrypoint.sh treats as off
    assert env["DEBUG_SIP"] == "false"


def test_empty_and_absent_options_keep_image_defaults(tmp_path):
    opts = production_like_options()
    opts["sip_external_address"] = ""
    del opts["mjpeg_auth_user"]
    del opts["max_call_secs"]
    env, _ = run_sh(tmp_path, opts, env={"MAX_CALL_SECS": "600"})
    assert "SIP_EXTERNAL_ADDRESS" not in env      # empty -> LAN-only, not relay mode
    assert "MJPEG_AUTH_USER" not in env
    assert env["MAX_CALL_SECS"] == "600"          # Dockerfile ENV default survives


@pytest.mark.parametrize("rotation,transpose", [
    ("none", None), ("90cw", "1"), ("90ccw", "2"), ("180", "1,1"), ("bogus", None)])
def test_rotation_dropdown(tmp_path, rotation, transpose):
    opts = production_like_options()
    opts["mjpeg_rotation"] = rotation
    env, out = run_sh(tmp_path, opts)
    assert env.get("MJPEG_TRANSPOSE") == transpose
    if rotation == "bogus":
        assert "unknown mjpeg_rotation" in out


def test_standalone_mode_passes_env_through(tmp_path):
    env, out = run_sh(tmp_path, None, env={"PROTECT_BASE": "https://x", "MJPEG_TRANSPOSE": "2"})
    assert "standalone mode" in out
    assert env["PROTECT_BASE"] == "https://x"
    assert env["MJPEG_TRANSPOSE"] == "2"


# --- manifest consistency ----------------------------------------------------

def mapped_option_keys():
    with open(RUN_SH) as f:
        src = f.read()
    keys = set(re.findall(r"^\s*setenv\s+\w+\s+(\w+)\s*$", src, re.M))
    keys.update(re.findall(r"opt\s+(\w+)\)", src))
    return keys


def test_every_schema_option_is_mapped_by_run_sh():
    missing = set(CONFIG["schema"]) - mapped_option_keys()
    assert not missing, f"options the UI offers but run.sh ignores: {sorted(missing)}"


def test_every_default_option_is_in_schema():
    assert set(CONFIG["options"]) <= set(CONFIG["schema"])


def test_every_schema_option_has_a_translation():
    missing = set(CONFIG["schema"]) - set(TRANSLATIONS["configuration"])
    assert not missing, f"options without help text: {sorted(missing)}"


def test_manifest_essentials():
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(CONFIG["version"]))
    assert CONFIG["host_network"] is True     # SIP/RTP break behind Docker NAT
    assert CONFIG["image"] == "ghcr.io/vvlasy/unifi-protect-loxone-intercom"
    assert set(CONFIG["arch"]) == {"amd64", "aarch64"}


def test_changelog_matches_current_version():
    """Top entry is the current version, or `## Unreleased` above it (notes that
    release.yaml turns into the next version's entry)."""
    with open(os.path.join(ADDON, "CHANGELOG.md")) as f:
        heads = [line.strip() for line in f if line.startswith("## ")]
    if heads[0].lower() == "## unreleased":
        heads = heads[1:]
    assert heads[0] == f"## {CONFIG['version']}"
