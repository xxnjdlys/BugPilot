"""Print the same API contract as the installed server, without opening a database."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bugpilot.api import create_app  # noqa: E402

print(json.dumps(create_app().openapi(), ensure_ascii=False, sort_keys=True))
