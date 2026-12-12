"""Tests for .github/scripts/bump_version.py (used by release.yaml)."""
import importlib.util
import os
import shutil
import subprocess
import sys

import pytest
import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, ".github", "scripts", "bump_version.py")
ADDON = os.path.join(REPO, "unifi_protect_loxone_intercom")

spec = importlib.util.spec_from_file_location("bump_version", SCRIPT)
bump = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump)


def test_next_patch():
    assert bump.next_patch("1.0.9") == "1.0.10"
    assert bump.next_patch("2.3.0") == "2.3.1"


def test_bump_config_changes_only_the_version_line():
    text = "---\nversion: 1.0.9\nname: X\n# version: 0.0.1 in a comment\nimage: y\n"
    out = bump.bump_config(text, "1.0.10")
    assert out == text.replace("version: 1.0.9", "version: 1.0.10", 1)
    assert "# version: 0.0.1 in a comment" in out


def test_bump_config_accepts_quoted_version():
    assert bump.current_version('version: "1.2.3"\n') == "1.2.3"
    assert "version: 1.2.4" in bump.bump_config('version: "1.2.3"\n', "1.2.4")


def test_bump_config_rejects_missing_version():
    with pytest.raises(ValueError):
        bump.bump_config("name: X\n", "1.0.0")


def test_changelog_generated_entry_goes_on_top():
    text = "# Changelog\n\n## 1.0.9\n\n- old\n"
    out = bump.update_changelog(text, "1.0.10", ["Bump ubuntu (#12)", "", "Fix x"])
    assert out == "# Changelog\n\n## 1.0.10\n\n- Bump ubuntu (#12)\n- Fix x\n\n## 1.0.9\n\n- old\n"


def test_changelog_unreleased_heading_is_renamed():
    text = "# Changelog\n\n## Unreleased\n\n- hand-written note\n\n## 1.0.9\n\n- old\n"
    out = bump.update_changelog(text, "1.0.10", ["ignored commit subject"])
    assert out == "# Changelog\n\n## 1.0.10\n\n- hand-written note\n\n## 1.0.9\n\n- old\n"


def test_changelog_without_change_lines_still_gets_an_entry():
    out = bump.update_changelog("# Changelog\n\n## 1.0.9\n", "1.0.10", [])
    assert "## 1.0.10\n\n- Maintenance release.\n" in out


def test_cli_on_a_copy_of_the_real_addon(tmp_path):
    addon = tmp_path / "addon"
    addon.mkdir()
    for name in ("config.yaml", "CHANGELOG.md"):
        shutil.copy(os.path.join(ADDON, name), addon / name)
    old = yaml.safe_load((addon / "config.yaml").read_text())
    new_version = bump.next_patch(str(old["version"]))
    subprocess.run([sys.executable, SCRIPT, str(addon), new_version, "Bump x (#1)"], check=True)
    new = yaml.safe_load((addon / "config.yaml").read_text())
    assert new["version"] == new_version
    assert {k: v for k, v in new.items() if k != "version"} == \
           {k: v for k, v in old.items() if k != "version"}
    first = next(ln for ln in (addon / "CHANGELOG.md").read_text().splitlines() if ln.startswith("## "))
    assert first == f"## {new_version}"
