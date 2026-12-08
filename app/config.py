"""Runtime configuration for the migration web app."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

#: Container image sets MIGRATE_DATA_DIR=/data (a named volume).  Local runs
#: without the variable keep all state inside the repository (git-ignored).
DEFAULT_DATA_DIR = Path(
    os.environ.get("MIGRATE_DATA_DIR", str(BASE_DIR / ".runtime-data"))
)

APP_TITLE = "Rootless 卷权限迁移页"
APP_VERSION = "1.0.0"
