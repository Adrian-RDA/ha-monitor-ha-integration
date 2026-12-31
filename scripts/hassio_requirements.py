"""Print the requirements of the hassio integration in the installed Home Assistant.

The tests simulate the Supervisor with aiohasupervisor. Its API changes between
Home Assistant releases, so the version has to match the installed one.
"""

from importlib.util import find_spec
import json
from pathlib import Path

spec = find_spec("homeassistant")
if spec is None or spec.origin is None:
    raise SystemExit("homeassistant is not installed")

manifest = Path(spec.origin).with_name("components") / "hassio" / "manifest.json"
print("\n".join(json.loads(manifest.read_text())["requirements"]))
