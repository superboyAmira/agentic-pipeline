"""Resolve registry verification settings against the bound workspace."""
import hashlib
import json
from pathlib import Path

from . import config, lifecycle as life
from .privacy import redact


SCOPES = ("local", "project", "organization", "global")


def scope_id(row, scope):
    # Local overrides belong to this checkout. Project defaults follow worktrees.
    return {"project": row["project_id"], "local": row["workspace_id"],
            "organization": "", "global": ""}[scope]


def load_layers(db, row):
    # Read shared and checkout-specific settings in a single SQLite snapshot.
    items = db.execute("""SELECT scope,value FROM config WHERE key='verify' AND
                          (scope,scope_id) IN (('local',?),('project',?),('organization',''),('global',''))""",
                       (row["workspace_id"], row["project_id"]))
    values = dict(items)
    return {scope: json.loads(values.get(scope, "{}")) for scope in SCOPES}


def layers_digest(layers):
    return hashlib.sha256(json.dumps(layers, sort_keys=True, allow_nan=False).encode()).hexdigest()


def effective_config(registry, task_id):
    row = life.state(registry.db, task_id)
    life.inspect_bound(row)
    return resolve_layers(row, load_layers(registry.db, row))


def resolve_layers(row, layers):
    if "verification_requirements" not in row["details"]:
        raise ValueError("missing repository verification baseline")
    project, local = layers["project"], layers["local"]
    merged = {**project, **local}
    for field in ("instructions", "required_steps"):
        merged[field] = local.get(field, []) + project.get(field, [])
    for field in ("steps", "local_checks"):
        selected = {item["name"]: item for item in project.get(field, [])}
        selected.update({item["name"]: item for item in local.get(field, [])})
        merged[field] = list(selected.values())
    resolved = config.resolve_config(Path(row["path"]), local=merged,
                                     company=layers["organization"], global_config=layers["global"],
                                     restrictions=row["details"]["restrictions"],
                                     baseline=row["details"]["verification_requirements"])
    if redact(resolved) != resolved:
        raise ValueError("unsafe verification configuration")
    return resolved
