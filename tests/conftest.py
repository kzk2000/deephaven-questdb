"""Shared setup of the repository's Python tests (notebook libs, scripts): no server needed."""

import os
import sys
from pathlib import Path

# Never write __pycache__ next to imported sources: the notebook libs live in the folder the
# Deephaven IDE shows, so cached bytecode there would appear in its file explorer.
sys.dont_write_bytecode = True

# The notebook libs read config/ through lib/feeds_config.py (default folder /config, as in the
# containers): point it at the repository's copy.
os.environ.setdefault("FEEDS_CONFIG_DIR", str(Path(__file__).resolve().parents[1] / "config"))
