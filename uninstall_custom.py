#!/usr/bin/env python3
"""Remove the dawarich-custom overlay from CT 139 (standalone plan step 6, 2026-11-29).

Patched files get their pristine upstream version back (/opt/dawarich-custom/upstream/<base>/),
custom-only files are removed. Everything touched is first saved in a tar under
/var/lib/dawarich-custom/backup/<stamp>-uninstall/. The database (custom tables, migration
versions) is not touched: that is step 7. Usage: uninstall_custom.py [--dry-run]

Runs as root on CT 139, whose app tree is root's and has no untrusted local users; paths are
checked (no absolute/'..', no symlinks, inside the app) but not held open by directory fd, so a
concurrent attacker with write access to the app tree is out of scope.
"""
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
from pathlib import Path

REPO = Path("/opt/dawarich-custom")
APP = Path("/opt/dawarich/app")
DRY = "--dry-run" in sys.argv

manifest = json.loads((REPO / "manifest.json").read_text())
base = manifest["base_version"]
version = (APP / ".app_version").read_text().strip() if (APP / ".app_version").exists() else "?"
if version.lstrip("v") != base.lstrip("v"):
    sys.exit(f"app version {version} != overlay base {base}; refusing")

APP_REAL = APP.resolve()


def safe_target(rel: str) -> Path:
    """APP/rel, refusing absolute or '..' paths and any symlink on the way (no writes outside APP)."""
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        sys.exit(f"refusing manifest path {rel!r}")
    target = APP / p
    cur = APP
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            sys.exit(f"refusing symlink in path: {cur}")
    if APP_REAL not in target.resolve().parents:
        sys.exit(f"refusing path outside the app: {rel!r}")
    return target


patched = manifest["patched_files"]
custom = manifest["custom_files"]
for rel in patched + custom:
    safe_target(rel)
missing_base = [r for r in patched if not (REPO / "upstream" / base / r).is_file()]
if missing_base:
    sys.exit(f"pristine copy missing for: {missing_base[:5]}")

present_custom = [r for r in custom if (APP / r).exists()]
print(f"base {base}: {len(patched)} patched file(s) to restore, {len(present_custom)}/{len(custom)} custom file(s) to remove")
if DRY:
    sys.exit(0)

stamp = time.strftime("%Y%m%d-%H%M%S")
bdir = Path(f"/var/lib/dawarich-custom/backup/{stamp}-uninstall")
bdir.mkdir(parents=True, exist_ok=False)
with tarfile.open(bdir / "app-files.tar.gz", "w:gz") as tar:
    for rel in patched + present_custom:
        if (APP / rel).exists():
            tar.add(APP / rel, arcname=rel)
print(f"backup: {bdir}/app-files.tar.gz")

for rel in patched:
    dst = safe_target(rel)
    st = dst.stat() if dst.exists() else None
    # a fresh temp file in the same directory (mkstemp: O_CREAT|O_EXCL, no link followed), owner
    # and mode set on the open fd, then renamed over the entry: never writes through a link
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write((REPO / "upstream" / base / rel).read_bytes())
            if st:
                os.fchown(out.fileno(), st.st_uid, st.st_gid)
                os.fchmod(out.fileno(), st.st_mode & 0o7777)
        os.replace(tmp, dst)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

dirs = set()
for rel in present_custom:
    safe_target(rel).unlink()
    dirs.update(p for p in (APP / rel).parents if p != APP and APP in p.parents)
removed_dirs = 0
for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
    try:
        d.rmdir()  # only empty ones
        removed_dirs += 1
    except OSError:
        pass
print(f"restored {len(patched)} patched file(s), removed {len(present_custom)} custom file(s) and {removed_dirs} empty dir(s)")
