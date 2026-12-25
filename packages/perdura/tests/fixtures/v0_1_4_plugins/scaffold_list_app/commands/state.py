"""Read a workspace list and record when it was refreshed."""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

SAMPLE = json.loads('{\n  "updated_at": null,\n  "items": [\n    {\n      "title": "Project overview",\n      "url": "https://example.com/",\n      "details": ["Reference", "Ready to review"]\n    },\n    {\n      "title": "Upcoming milestones",\n      "details": ["Planning", "Waiting for dates"]\n    }\n  ]\n}')


def read_list(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return SAMPLE


def save_list(path, snapshot):
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(snapshot, stream, allow_nan=False)
            stream.flush()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def main():
    call = json.load(sys.stdin)
    path = Path(call["data_dir"]) / "state.json"
    snapshot = read_list(path)
    if os.environ.get("APP_ACTION") == "refresh":
        # Fetch or recompute items here, then record when they were updated.
        snapshot["updated_at"] = datetime.now(timezone.utc).isoformat()
        save_list(path, snapshot)
    print(json.dumps(snapshot, allow_nan=False))


if __name__ == "__main__":
    main()
