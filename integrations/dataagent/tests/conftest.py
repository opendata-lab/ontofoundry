"""Put packaging and offline budget scripts on sys.path for every test."""

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
for path in (BASE, BASE / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
