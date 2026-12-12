#!/usr/bin/env python3
"""Version bump for release.yaml: config.yaml + CHANGELOG.md.

Usage: bump_version.py ADDON_DIR NEW_VERSION [CHANGE_LINE ...]

- config.yaml: rewrites only the top-level `version:` line (comments and
  formatting stay as they are).
- CHANGELOG.md: if the first entry is `## Unreleased`, it is renamed to the
  new version (hand-written notes win). Otherwise a new entry is inserted
  with CHANGE_LINEs (the release workflow passes the commit subjects since
  the previous release).

Stdlib only; tested by tests/test_release_bump.py.
"""
import os
import re
import sys

VERSION_RE = re.compile(r'^version:\s*["\']?(\d+)\.(\d+)\.(\d+)["\']?\s*$', re.M)


def current_version(config_text):
    m = VERSION_RE.search(config_text)
    if not m:
        raise ValueError("no top-level 'version: X.Y.Z' line in config.yaml")
    return ".".join(m.groups())


def next_patch(version):
    major, minor, patch = (int(x) for x in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def bump_config(config_text, new_version):
    out, n = VERSION_RE.subn(f"version: {new_version}", config_text, count=1)
    if n != 1:
        raise ValueError("no top-level 'version: X.Y.Z' line in config.yaml")
    return out


def update_changelog(text, new_version, change_lines):
    m = re.search(r"^## .*$", text, re.M)
    if m and m.group(0).strip().lower() == "## unreleased":
        return text[:m.start()] + f"## {new_version}" + text[m.end():]
    lines = [ln.strip() for ln in change_lines if ln.strip()] or ["Maintenance release."]
    entry = f"## {new_version}\n\n" + "".join(f"- {ln}\n" for ln in lines) + "\n"
    if m:
        return text[:m.start()] + entry + text[m.start():]
    return text.rstrip("\n") + "\n\n" + entry


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    addon, new_version, changes = argv[1], argv[2], argv[3:]
    if not re.fullmatch(r"\d+\.\d+\.\d+", new_version):
        raise ValueError(f"bad version {new_version!r}")
    cfg = os.path.join(addon, "config.yaml")
    log = os.path.join(addon, "CHANGELOG.md")
    with open(cfg) as f:
        config_text = f.read()
    with open(log) as f:
        changelog = f.read()
    with open(cfg, "w") as f:
        f.write(bump_config(config_text, new_version))
    with open(log, "w") as f:
        f.write(update_changelog(changelog, new_version, changes))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
