"""Shifts time.time() by FLEET_TEST_OFFSET seconds in every Python process that has this folder on PYTHONPATH (see tests/helpers.py)."""
import os
import time

_off = float(os.environ.get("FLEET_TEST_OFFSET") or 0)
if _off:
    _real = time.time
    time.time = lambda: _real() + _off
