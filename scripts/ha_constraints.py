"""Print the path of the constraints file bundled with the installed Home Assistant."""

from importlib.util import find_spec
from pathlib import Path

spec = find_spec("homeassistant")
if spec is None or spec.origin is None:
    raise SystemExit("homeassistant is not installed; run: pip install --group dev")

constraints = Path(spec.origin).with_name("package_constraints.txt")
if not constraints.is_file():
    raise SystemExit(f"Missing constraints file: {constraints}")

print(constraints)
