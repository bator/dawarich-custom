#!/usr/bin/env python3
"""Remove the dawarich-custom overlay from CT 139 (standalone plan step 6, 2026-11-29).

Patched files get their pristine upstream version back (/opt/dawarich-custom/upstream/<base>/),
custom-only files are removed. Everything touched is first saved in a tar under
/var/lib/dawarich-custom/backup/<stamp>-uninstall/. The database (custom tables, migration
versions) is not touched: that is step 7. Usage: uninstall_custom.py [--dry-run]
"""
import json
import os
import shutil
import sys
import tarfile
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

patched = manifest["patched_files"]
custom = manifest["custom_files"]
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
    dst = APP / rel
    st = dst.stat() if dst.exists() else None
    shutil.copyfile(REPO / "upstream" / base / rel, dst)
    if st:
        os.chown(dst, st.st_uid, st.st_gid)
        os.chmod(dst, st.st_mode & 0o7777)

dirs = set()
for rel in present_custom:
    (APP / rel).unlink()
    dirs.update(p for p in (APP / rel).parents if p != APP and APP in p.parents)
removed_dirs = 0
for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
    try:
        d.rmdir()  # only empty ones
        removed_dirs += 1
    except OSError:
        pass
print(f"restored {len(patched)} patched file(s), removed {len(present_custom)} custom file(s) and {removed_dirs} empty dir(s)")
