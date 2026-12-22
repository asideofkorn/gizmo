#!/usr/bin/env python3
"""Read-only checks of Gizmo's guiding principles, and a deterministic audit sample of the agent's own changes.

  gizmo_invariants.py check [--workspace PATH] [--save]
  gizmo_invariants.py sample --count N --seed S --since YYYY-MM-DD [--workspace PATH]

check reads the stored Core and evolution state through the reader profile and reports every violation of:

  cited_source_resolves   every current observation, decision, improvement proposal and claim cites at least one
                          source that resolves: a workspace record (or its withdrawal tombstone), a URL or external:<id>.
  not_only_withdrawn      no current observation, decision or improvement proposal rests only on withdrawn sources.
  approval_not_lowered    no claim value approved at the explicit or standing level was replaced, or retired, by a
                          change at a lower level. A relabel or undo the owner approved explicitly may lower it.
  standing_rule_applied   every claim change made under a standing rule names a rule that was in force when it was
                          recorded and cites each kind of evidence that rule requires, of the type it requires.

Where the runtime already enforces them: Core refuses a record whose sources don't resolve or include a withdrawn
one (Core._check_sources); update_claim and retire_claims refuse a lower level on an approved claim
(evolution_updates.may_change, claim_history._authorized); and a standing change must fit a rule in force with its
evidence (standing_rules.applied). But withdraw_input leaves the records that cite the input in place unless asked
to withdraw them too, so not_only_withdrawn can break in normal use. This reads the stored data for all four anyway,
so a bug, an older release, a restore or a hand edit can't leave a violation unnoticed. A claim whose evidence was
withdrawn is not a violation: reads already withhold it, and it is counted as withheld. A claim that still rests
on a correction saved before approval levels recorded no sources; it is counted as needing a relabel.

sample draws a seeded random sample of the changes made at the agent's own approval level (claim versions and
claim changes at level none, and Core records that carry no approval of the owner's) on or after --since, for a
later review. The same workspace, seed and date give the same sample.

Output is JSON on stdout and content-free: record IDs, kinds, domains, invariant names, reason codes and counts,
never record text, subjects or values. check exits 1 when it finds a violation. --save also writes the result to
<GIZMO_LOCAL_ROOT>/invariants/latest.json, which the weekly report (gizmo_report.py) shows. Nothing here writes
to the workspace.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import re
import sys

ROOT = Path(os.environ.get("GIZMO_LOCAL_ROOT", "~/.gizmo/local-postgres")).expanduser()
READER = ROOT / "runtime" / "profiles" / "reader"
RESULT = ROOT / "invariants" / "latest.json"
RELEASE_PYTHON = ROOT / "runtime" / "releases" / "current" / "venv" / "bin" / "python"

INVARIANTS = ("cited_source_resolves", "not_only_withdrawn", "approval_not_lowered", "standing_rule_applied")
RECORD_KINDS = ("observation", "decision", "improvement_proposal")
RANK = {"none": 0, "proposed": 0, "standing": 1, "explicit": 2}
# Versions that copy an earlier version's approval rather than make a change of their own.
COPIES = ("relabel", "undo", "split")
LIVE, WITHDRAWN = "live", "withdrawn"
URL = re.compile(r"https?://\S+$")
EXTERNAL = re.compile(r"external:\S")


def _runtime():
    """gizmo_core's module loader, from this interpreter or the installed release's."""
    try:
        import gizmo_core
    except ImportError:
        if RELEASE_PYTHON.is_file() and Path(sys.executable).resolve() != RELEASE_PYTHON.resolve():
            os.execv(str(RELEASE_PYTHON), [str(RELEASE_PYTHON), *sys.argv])
        raise SystemExit("gizmo_core is not installed here; run with the release's python")
    return gizmo_core.load


# ---- reading -----------------------------------------------------------------------------------------------
def load(workspace):
    """(core state, evolution state, sources that resolve to a task, inventory row or recipe revision)."""
    module = _runtime()
    backend = module("backend")
    revision, core = backend.open_store(workspace, role="reader").read()
    _, evolution = backend.open_store(workspace, "evolution", role="reader").read()
    return dict(core), dict(evolution), _domain_sources(module, core, revision)


def _domain_sources(module, core, revision):
    """Sources a record may cite that live in a domain's own files, as Core resolves them when it saves one."""
    quick = set(core.get("inputs", {})) | set(core.get("events", {}))
    unknown = {source for row in core.get("events", {}).values() for source in row.get("sources") or []
               if isinstance(source, str) and source not in quick and not URL.match(source) and not EXTERNAL.match(source)}
    if not unknown:
        return frozenset()
    ids = set()
    try:
        tasks = module("task_domain").rows(core, revision)
        ids |= set(tasks) | {row["source_id"] for row in tasks.values()}
    except (ValueError, KeyError, OSError):
        pass
    try:
        tables = module("inventory_domain")._snapshot(core)[0]
        ids |= {row["id"] for name in ("items", "locations", "observations") for row in tables.get(name, [])}
    except (ValueError, KeyError, OSError, AttributeError):
        pass
    recipes = module("recipe_domain")
    for source in unknown - ids:
        recipe, at, revision_id = source.partition("@")
        if at:
            try:
                recipes.validate_ref(core, revision, recipe, revision_id)
                ids.add(source)
            except (ValueError, KeyError, OSError):
                pass
    return frozenset(ids & unknown)


# ---- check -------------------------------------------------------------------------------------------------
def _when(stamp):
    try:
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _level(version):
    return version.get("approval") or ("explicit" if version.get("protected") else "none")


def _decision_level(row):
    return row.get("approval") or ("proposed" if row.get("status") == "proposed" else "explicit")


def _record_source(source, core, domain_sources):
    if not isinstance(source, str):
        return None
    if source in core.get("withdrawn_inputs", {}) or source in core.get("withdrawn_records", {}):
        return WITHDRAWN
    if (source in core.get("inputs", {}) or source in core.get("events", {}) or source in domain_sources
            or URL.match(source) or EXTERNAL.match(source)):
        return LIVE
    return None


def _claim_source(binding, core):
    source = binding.get("source_id") if isinstance(binding, dict) else None
    if source in core.get("withdrawn_inputs", {}) or source in core.get("withdrawn_records", {}):
        return WITHDRAWN
    if source in core.get("inputs", {}) or source in core.get("events", {}):
        return LIVE
    return None


def _supporting(version):
    """The bindings a claim version depends on, as evolution_approval.supporting reads them."""
    updates = version.get("field_updates")
    if not updates:
        own = list(version.get("sources") or [])
    else:
        value = version.get("value")
        fields = set(value) if isinstance(value, dict) else {"*"}
        own = list(version.get("base_sources", version.get("sources") or [])) if fields - set(updates) else []
        for item in sorted(updates.values(), key=lambda entry: entry.get("version", 0)):
            own.extend(item.get("sources") or [])
    return [*own, *(version.get("approval_sources") or [])]


def _needs_relabel(version):
    """A claim that still rests on a correction saved before approval levels, which recorded no sources."""
    updates = version.get("field_updates") or {}
    value = version.get("value")
    fields = set(value) if isinstance(value, dict) else {"*"}
    return ((bool(version.get("protected")) and "approval" not in version)
            or bool(updates and fields - set(updates) and not version.get("base_sources")))


def _violation(invariant, kind, record_id, domain, reason, **ids):
    return {"invariant": invariant, "kind": kind, "id": record_id, "domain": domain, "reason": reason, **ids}


def _check_records(core, domain_sources, found):
    events = core.get("events", {})
    checked = 0
    for record_id, row in sorted(events.items()):
        if row.get("kind") not in RECORD_KINDS or row.get("superseded_by") in events:
            continue
        checked += 1
        states = [_record_source(source, core, domain_sources) for source in row.get("sources") or []]
        resolving = [state for state in states if state]
        if not resolving:
            found.append(_violation("cited_source_resolves", row["kind"], record_id, row.get("domain"),
                                    "no_sources" if not states else "no_source_resolves"))
        elif all(state == WITHDRAWN for state in resolving):
            found.append(_violation("not_only_withdrawn", row["kind"], record_id, row.get("domain"), "only_withdrawn"))
    return checked


def _check_claim_sources(core, evolution, found):
    withheld = relabel = 0
    for claim_id, row in sorted(evolution.get("claims", {}).items()):
        latest = row["versions"][-1] if row.get("versions") else {}
        bindings = _supporting(latest)
        if not bindings and _needs_relabel(latest):
            relabel += 1
            continue
        states = [_claim_source(binding, core) for binding in bindings]
        if not any(states):
            found.append(_violation("cited_source_resolves", "claim", claim_id, row.get("domain"),
                                    "no_sources" if not states else "no_source_resolves"))
        elif not all(state == LIVE for state in states):
            withheld += 1  # reads withhold a claim when any source it rests on is withdrawn or gone
    return withheld, relabel


def _explicit_change(evolution, version):
    changes = evolution.get("claim_changes", {})
    if version.get("capture_method") == "relabel":
        record = changes.get(version.get("change_id")) or {}
    else:
        record = next((c for c in changes.values()
                       if c.get("action") == "undo" and c.get("undoes") == version.get("undo_of")), {})
    return record.get("approval") == "explicit"


def _rows(evolution):
    return sorted([*evolution.get("claims", {}).items(), *evolution.get("retired_claims", {}).items()])


def _check_approval(evolution, found):
    for claim_id, row in _rows(evolution):
        versions = [v for v in row.get("versions", []) if "value" in v]  # an erased version shows no level
        for before, after in zip(versions, versions[1:]):
            if RANK[_level(after)] >= RANK[_level(before)]:
                continue
            if after.get("capture_method") in ("relabel", "undo") and _explicit_change(evolution, after):
                continue
            found.append(_violation("approval_not_lowered", "claim", claim_id, row.get("domain"),
                                    f"{_level(before)}_to_{_level(after)}", version=after.get("version")))
    retired = evolution.get("retired_claims", {})
    for change_id, change in sorted(evolution.get("claim_changes", {}).items()):
        if change.get("action") != "retire" or change.get("approval") == "explicit":
            continue
        for claim_id in change.get("claims") or []:
            row = retired.get(claim_id)
            if not row or (row.get("retired") or {}).get("change_id") != change_id or not row.get("versions"):
                continue
            level = _level(row["versions"][-1])
            if RANK[level] > 0:
                found.append(_violation("approval_not_lowered", "claim_change", change_id, row.get("domain"),
                                        f"retired_{level}_with_{change.get('approval') or 'none'}", claim=claim_id))


def _evidence_type(core, source_id, required):
    row = core.get("inputs", {}).get(source_id)
    if row:
        return (row.get("type") in required.get("input_types", []) and row.get("coverage") != "reference"
                and ("author" not in required or row.get("author") == required["author"]))
    row = core.get("events", {}).get(source_id)
    return bool(row) and row.get("kind") in required.get("record_kinds", [])


def _in_force(rule, at):
    start, moment = _when(rule.get("recorded_at")), _when(at)
    if start is None or moment is None or moment < start:
        return False
    if rule.get("status") == "active":
        return True
    ended = _when((rule.get("ended") or {}).get("recorded_at"))
    return ended is not None and moment < ended


def _standing_reason(core, rules, version):
    reference = version.get("standing_rule")
    if not isinstance(reference, dict) or not reference.get("rule_id"):
        return "no_rule_named"
    rule = rules.get(reference["rule_id"])
    if not rule:
        return "unknown_rule"
    if not _in_force(rule, version.get("recorded_at")):
        return "rule_not_in_force"
    given = reference.get("evidence") if isinstance(reference.get("evidence"), dict) else {}
    required = {item.get("name"): item for item in rule.get("evidence") or []}
    if set(given) != set(required):
        return "evidence_not_as_required"
    words = {source.get("source_id") for source in rule.get("approval_sources") or [] if isinstance(source, dict)}
    for name, binding in sorted(given.items()):
        if binding not in (version.get("sources") or []):
            return "evidence_not_in_sources"
        state = _claim_source(binding, core)
        if state is None:
            return "evidence_missing"
        if binding.get("source_id") in words:
            return "evidence_is_rule_approval"
        if state == LIVE and not _evidence_type(core, binding["source_id"], required[name]):
            return "evidence_wrong_type"
    return None


def _check_standing(core, evolution, found):
    rules, applications = evolution.get("standing_rules", {}), 0
    for claim_id, row in _rows(evolution):
        for version in row.get("versions", []):
            if (version.get("approval") != "standing" or version.get("capture_method") in COPIES
                    or version.get("rollback_of")):
                continue
            applications += 1
            reason = _standing_reason(core, rules, version)
            if reason:
                rule_id = (version.get("standing_rule") or {}).get("rule_id") if isinstance(
                    version.get("standing_rule"), dict) else None
                found.append(_violation("standing_rule_applied", "claim", claim_id, row.get("domain"), reason,
                                        version=version.get("version"), rule=rule_id))
    return applications


def check(core, evolution, domain_sources=frozenset()):
    found = []
    records = _check_records(core, domain_sources, found)
    withheld, relabel = _check_claim_sources(core, evolution, found)
    _check_approval(evolution, found)
    applications = _check_standing(core, evolution, found)
    counts = Counter(v["invariant"] for v in found)
    return {"violations": len(found), "by_invariant": {name: counts.get(name, 0) for name in INVARIANTS},
            "checked": {"records": records, "claims": len(evolution.get("claims", {})),
                        "retired_claims": len(evolution.get("retired_claims", {})),
                        "standing_rules": len(evolution.get("standing_rules", {})),
                        "standing_applications": applications},
            "withheld_claims": withheld, "claims_needing_relabel": relabel, "details": found}


# ---- sample ------------------------------------------------------------------------------------------------
def _day(stamp):
    moment = _when(stamp)
    return moment.astimezone(timezone.utc).date().isoformat() if moment else None


def candidates(core, evolution, since):
    """Changes made at the agent's own approval level on or after since (YYYY-MM-DD, UTC)."""
    rows = []
    for record_id, row in core.get("events", {}).items():
        own = row.get("kind") != "decision" or _decision_level(row) == "none"
        day = _day(row.get("saved_at"))
        if own and day and day >= since:
            rows.append({"id": record_id, "kind": row.get("kind"), "domain": row.get("domain"), "day": day})
    for claim_id, row in _rows(evolution):
        for version in row.get("versions", []):
            day = _day(version.get("recorded_at"))
            if "value" in version and _level(version) == "none" and day and day >= since:
                rows.append({"id": claim_id, "version": version.get("version"), "kind": "claim_version",
                             "domain": row.get("domain"), "day": day})
    claims = {**evolution.get("retired_claims", {}), **evolution.get("claims", {})}
    for change_id, change in evolution.get("claim_changes", {}).items():
        day = _day(change.get("recorded_at"))
        if (change.get("approval") or "none") == "none" and day and day >= since:
            domains = sorted({claims[c].get("domain") for c in change.get("claims") or [] if c in claims} - {None})
            rows.append({"id": change_id, "kind": "claim_change", "domain": domains[0] if len(domains) == 1 else None,
                         "day": day})
    return sorted(rows, key=lambda r: (r["kind"] or "", r["id"], r.get("version") or 0))


def sample(core, evolution, count, seed, since):
    population = candidates(core, evolution, since)
    chosen = random.Random(seed).sample(population, min(max(count, 0), len(population)))
    return {"since": since, "seed": seed, "population": len(population),
            "by_kind": dict(sorted(Counter(r["kind"] for r in population).items())), "count": len(chosen),
            "sample": sorted(chosen, key=lambda r: (r["kind"] or "", r["id"], r.get("version") or 0))}


# ---- command line ------------------------------------------------------------------------------------------
def save(result, path=None, now=None):
    path = path or RESULT
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamped = {"checked_at": (now or datetime.now().astimezone()).isoformat(timespec="seconds"), **result}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(stamped, indent=2) + "\n")
    temporary.replace(path)


def _since(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    checking = sub.add_parser("check", help="report every invariant violation; exit 1 if there is one")
    checking.add_argument("--save", action="store_true", help=f"also write the result to {RESULT}")
    sampling = sub.add_parser("sample", help="a seeded sample of the agent's own recent changes")
    sampling.add_argument("--count", type=int, required=True)
    sampling.add_argument("--seed", type=int, required=True)
    sampling.add_argument("--since", type=_since, required=True)
    for command in (checking, sampling):
        command.add_argument("--workspace", type=Path, default=READER, help="workspace or profile folder to read")
    args = parser.parse_args(argv)
    core, evolution, domain_sources = load(args.workspace)
    if args.command == "sample":
        print(json.dumps(sample(core, evolution, args.count, args.seed, args.since), indent=2))
        return 0
    result = check(core, evolution, domain_sources)
    if args.save:
        save(result)
    print(json.dumps(result, indent=2))
    return 1 if result["violations"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
