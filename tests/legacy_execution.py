"""Create a pre-policy task for tests of the historical individual writer protocol."""
import json
from unittest.mock import patch

from pipeline import lifecycle as life


def start_legacy(self, mode, **kwargs):
    original = life._record

    def old_creation(registry, db, row, kind, details, current=None):
        if kind == "new":
            del row["details"]["execution"]
            db.execute("UPDATE tasks SET details=? WHERE id=?", (json.dumps(row["details"]), row["task_id"]))
            del details["execution"]
            details["requirements_digest"] = life._requirements(row["details"])[1]
        return original(registry, db, row, kind, details, current)

    with patch.object(life, "_record", old_creation):
        return self.run_task(mode, **kwargs)
