"""Integration tests, runnable with the harness of every supported HA release."""

from importlib import import_module
from importlib.util import find_spec
import sys

# pytest-homeassistant starts with HA 2026.11. The minimum version 2026.10.4 is
# tested with its predecessor, which has the same helpers under another name.
LEGACY_HARNESS = find_spec("pytest_homeassistant") is None
if LEGACY_HARNESS:
    _LEGACY = "pytest_homeassistant_custom_component"
    sys.modules["pytest_homeassistant"] = import_module(_LEGACY)
    sys.modules["pytest_homeassistant.common"] = import_module(f"{_LEGACY}.common")
