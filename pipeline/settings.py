"""Resolve registry verification settings against the bound workspace."""
import hashlib
import json
from pathlib import Path

from . import acceptance, config, lifecycle as life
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


def pins(layers, requirements):
    names = {entry["step"] for entry in acceptance.criteria(requirements)}
    return [dict(scope=scope, step=step) for scope in SCOPES for step in layers[scope].get("steps", [])
            if "inventory" in step or step["name"] in names]


def script_digest(root, details):
    """Pin dependencies separately so external scripts cannot satisfy repository pins."""
    steps = [pin["step"] for pin in details.get("check_pins", [])]
    steps.extend(step for step in details["restrictions"].get("steps", []) if not step.get("optional"))
    inputs = set(config._script_inputs(root, {step["cmd"] for step in steps}))
    inputs.update(("protected", config.protected_digest(root, step))
                  for step in steps if "protected_inputs" in step)
    return layers_digest(sorted(inputs))


def check_pins(registry, row):
    """Check both creation and binding records. Pre-upgrade records may lack these keys."""
    life.requirements(registry, row["task_id"])
    for record in registry.db.execute("SELECT details FROM events WHERE task_id=? AND kind IN ('new','bind')",
                                      (row["task_id"],)):
        event = json.loads(record[0])
        for key, field in (("baseline_digest", "verification_requirements"), ("pins_digest", "check_pins")):
            if key in event and layers_digest(row["details"].get(field, [])) != event[key]:
                raise ValueError("verification requirements digest mismatch")
        if "scripts_digest" in event and script_digest(Path(row["path"]), row["details"]) != event["scripts_digest"]:
            raise ValueError("mandatory verification script inputs changed")


def check_inventory(db, task_id, resolved):
    """Bootstrap and later additions become mandatory once submitted to the parent runner."""
    prior = db.execute("""SELECT DISTINCT pin.value FROM events e, json_each(e.details,'$.inventory_pins') pin
                          WHERE e.task_id=? AND e.kind='check_started'""", (task_id,))
    current = set(config.check_pins(resolved))
    if any(pin[0] not in current for pin in prior):
        raise ValueError("mandatory inventory changed")


def layers_digest(layers):
    return hashlib.sha256(json.dumps(layers, sort_keys=True, allow_nan=False).encode()).hexdigest()


def effective_config(registry, task_id):
    row = life.state(registry.db, task_id)
    life.bound_proof(row)
    return checked_config(registry, row)


def checked_config(registry, row):
    """Resolve external inputs after the caller has inspected this bound row."""
    check_pins(registry, row)
    result = resolve_layers(row, load_layers(registry.db, row))
    check_inventory(registry.db, row["task_id"], result)
    return result


def protected_paths(registry, row):
    """Return repository-relative paths to exclude from writer scopes and patch application."""
    return resolved_protected_paths(Path(row["path"]), checked_config(registry, row))


def resolved_protected_paths(root, resolved):
    """Use the caller's checked config without resolving registry layers again."""
    steps = [s for s in resolved["steps"] if not s.get("optional")]
    paths = set(resolved["instruction_digests"])
    if config._file(root, ".llm/verify.json"):
        paths.add(".llm/verify.json")
    paths.update(name for step in steps for name in step.get("protected_inputs", []))
    paths.update(item[1] for item in config._script_inputs(root, {s["cmd"] for s in steps})
                 if item[0] in ("file", "script"))
    return frozenset(paths)


def resolve_layers(row, layers):
    if "verification_requirements" not in row["details"]:
        raise ValueError("missing repository verification baseline")
    project, local = layers["project"], layers["local"]
    merged = {**project, **local}
    for field in ("instructions", "required_steps"):
        merged[field] = local.get(field, []) + project.get(field, [])
    for field in ("steps", "local_checks"):
        selected = {item["name"]: item for item in project.get(field, [])}
        for item in local.get(field, []):
            existing = selected.get(item["name"])
            if existing and "inventory" in existing and existing != item:
                raise ValueError("cannot override project inventory")
            selected[item["name"]] = item
        merged[field] = list(selected.values())
    names = {entry["step"] for entry in acceptance.criteria(row["details"].get("acceptance", {}))}
    pinned = row["details"].get("check_pins", [])
    resolved = config.resolve_config(Path(row["path"]), local=merged, acceptance_names=names,
                                     pinned_steps=[pin["step"] for pin in pinned],
                                     company=layers["organization"], global_config=layers["global"],
                                     restrictions=row["details"]["restrictions"],
                                     baseline=row["details"]["verification_requirements"])
    for pin in pinned:
        if pin["step"] not in layers[pin["scope"]].get("steps", []) or pin["step"] not in resolved["steps"]:
            raise ValueError("mandatory verification input changed")
    if redact(resolved) != resolved:
        raise ValueError("unsafe verification configuration")
    return resolved
