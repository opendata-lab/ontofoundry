"""Make both regression and full-flow scripts importable from any test directory."""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2]
for import_dir in (SCRIPTS_DIR, SCRIPTS_DIR.parent):
    if str(import_dir) not in sys.path:
        sys.path.insert(0, str(import_dir))
