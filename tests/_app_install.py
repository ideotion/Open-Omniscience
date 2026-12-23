"""Row 1286: a throwaway folder the uninstall takes for the app's own install folder.

The uninstall removes an app folder whole only when it holds the app's ``install.sh`` and ``src/safety/uninstall.py``
and a ``pyproject.toml`` naming ``open-omniscience`` (``src.safety.uninstall.app_folder_refusal`` and the watcher's own
check); tests that build a fake app folder mark it here.
"""

from __future__ import annotations

import os
from pathlib import Path


def mark_app_install(app: Path) -> Path:
    """Give ``app`` the three files that identify the app's own install folder, and return it."""
    (app / "src" / "safety").mkdir(parents=True, exist_ok=True)
    if not (app / "install.sh").exists():
        (app / "install.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (app / "src" / "safety" / "uninstall.py").write_text("# the app's uninstall code\n", encoding="utf-8")
    if not (app / "pyproject.toml").exists():
        (app / "pyproject.toml").write_text('[project]\nname = "open-omniscience"\n', encoding="utf-8")
    return app


def with_app_ident(plan: dict) -> dict:
    """Give a hand-made watcher plan the planned app folder's identity, as ``plan_uninstall`` does (the watcher removes an app
    folder only when it is still the folder planned). Unchanged when there is no app folder or it is already given."""
    af = plan.get("app_folder")
    if af and "app_folder_ident" not in plan and os.path.exists(af):
        st = os.stat(os.path.realpath(af))
        plan = {**plan, "app_folder_ident": [st.st_dev, st.st_ino]}
    return plan
