"""Runbook format properties and the built-in Runbooks (tasks 33.2-33.4).

- Property 43: Runbook round trip, secret exclusion, and error paths (Req 22.3, 22.5, 22.8).
- Property 44: Runbook diff correctness (Req 22.6).
- Task 33.4: every built-in Runbook validates against the schema (Req 22.4).
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from ocm.audit import canonical_json
from ocm.plans.actions import validate_actions
from ocm.runbooks.builtin import load_builtin
from ocm.runbooks.format import (
    RunbookDoc,
    RunbookSecretError,
    RunbookUnsupportedError,
    apply_diff,
    canonical_actions,
    diff,
    document,
    dump,
    find_secrets,
    from_actions,
    json_schema,
    parse,
    to_actions,
)

REPO = Path(__file__).resolve().parents[2]
SRC, DST = uuid.UUID(int=1), uuid.UUID(int=2)
NAMES = {str(SRC): "gws prod", str(DST): "m365-prod"}
REQUIRED_BUILTINS = {
    "gws-to-m365-full-tenant",
    "m365-to-gws-full-tenant",
    "box-to-sharepoint",
    "dropbox-to-onedrive",
    "slack-to-teams",
}
SECRETS = (
    "ya29.a0AfH6SMBexampleexample",
    "ocm_pat_abcdefghijklmnop",
    "xoxb-1234567890-abcdefgh",
    "sk-abcdefghijklmnopqrstuv",
    "AKIAABCDEFGHIJKLMNOP",
    "-----BEGIN RSA PRIVATE KEY-----",
)

_words = st.text(alphabet="abcdefghij klm", min_size=0, max_size=12)
_emails = st.builds(
    "{}@{}.example".format,
    st.text(alphabet="abcdefgh", min_size=1, max_size=6),
    st.sampled_from(["src", "dst", "corp"]),
)
_local = st.builds(
    "2099-{:02d}-{:02d}T{:02d}:{:02d}".format,
    st.integers(1, 12),
    st.integers(1, 28),
    st.sampled_from([0, 1, *range(4, 24)]),  # no DST gap hours
    st.sampled_from([0, 15, 30, 45]),
)
_hhmm = st.builds("{:02d}:{:02d}".format, st.integers(0, 23), st.sampled_from([0, 30]))
_scalar = st.one_of(_words, st.booleans(), st.integers(-1000, 1000))


@st.composite
def runbooks(draw: st.DrawFn) -> dict[str, Any]:
    schedule: dict[str, Any] = {
        "tz": draw(st.sampled_from(["UTC", "Europe/Berlin", "America/New_York"]))
    }
    if draw(st.booleans()):
        schedule["initial"] = draw(_local)
    deltas = draw(st.sampled_from(["none", "cron", "list"]))
    if deltas == "cron":
        schedule["deltas"] = draw(st.sampled_from(["0 1 * * *", "30 22 * * 1-5", "*/15 * * * *"]))
    elif deltas == "list":
        schedule["deltas"] = draw(st.lists(_local, min_size=1, max_size=3))
    if draw(st.booleans()):
        schedule["cutover"] = draw(_local)
    schedule["windows"] = draw(
        st.lists(
            st.fixed_dictionaries(
                {"start": _hhmm, "end": _hhmm, "days": st.sampled_from(["*", "1-5", "0,6"])}
            ),
            max_size=2,
        ).filter(lambda ws: all(w["start"] != w["end"] for w in ws))
    )
    explicit_batches = draw(
        st.lists(
            st.fixed_dictionaries(
                {"name": st.text(alphabet="Wave 123", min_size=1, max_size=8),
                 "owners": st.lists(_emails, max_size=3)}
            ),
            max_size=3,
        )
    )  # fmt: skip
    cmin = draw(st.integers(1, 8))
    return {
        "apiVersion": "ocm/v1",
        "kind": "Runbook",
        "metadata": {"name": draw(st.from_regex(r"[a-z0-9]{1,12}", fullmatch=True)),
                     "version": draw(st.integers(1, 9))},
        "spec": {
            "kind": draw(st.sampled_from(["storage", "mail", "chat", "database"])),
            "source": {
                "connectorRef": NAMES[str(SRC)],
                "scope": draw(
                    st.dictionaries(
                        st.sampled_from(["users", "sharedDrives", "sites", "channels"]),
                        st.one_of(st.just("all"), st.lists(_emails, max_size=3), st.booleans()),
                        max_size=3,
                    )
                ),
            },
            "destination": {"connectorRef": NAMES[str(DST)]},
            "mappings": {
                "users": {"strategy": draw(st.lists(
                    st.sampled_from(["email", "ai", "csv", "manual"]),
                    min_size=1, max_size=4, unique=True))},
                "roles": draw(st.sampled_from(["default", "viewer-only"])),
                "explicit": draw(st.lists(
                    st.fixed_dictionaries({"source": _emails, "dest": _emails}), max_size=3)),
            },
            "batches": {
                "strategy": "explicit" if explicit_batches else "by-owner",
                "targetSizeGB": draw(st.sampled_from([10, 50, 25.5])),
                "explicit": explicit_batches,
            },
            "options": draw(
                st.dictionaries(
                    st.sampled_from(["conversion", "versions", "externalSharing",
                                     "notifications", "selfHealing", "adaptiveThroughput",
                                     "metadataColumns"]),
                    _scalar,
                    max_size=5,
                )
            ),
            "concurrency": {"min": cmin, "max": draw(st.integers(cmin, 32))},
            "schedule": schedule,
            "overwrite": draw(st.lists(st.sampled_from(["public.t1", "public.t2"]),
                                       max_size=2, unique=True)),
        },
    }  # fmt: skip


def _fix_flags(data: dict[str, Any]) -> dict[str, Any]:
    """selfHealing/adaptiveThroughput become job flags, so only ``true`` survives a round
    trip through actions; other values are dropped from the generated document."""
    options = data["spec"]["options"]
    for key in ("selfHealing", "adaptiveThroughput"):
        if key in options and options[key] is not True:
            del options[key]
    return data


# ----- Property 43 ------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(runbooks())
def test_property_43_runbook_round_trip(data: dict[str, Any]) -> None:
    """Feature: open-cloud-migration, Property 43: Runbook round trip, secret exclusion,
    and error paths (round trip and secret-free serialization)."""
    doc = RunbookDoc.model_validate(_fix_flags(data))
    text = dump(doc)
    assert find_secrets(yaml.safe_load(text)) == []
    parsed = parse(text)
    assert parsed.problems == [] and parsed.doc == doc

    # Runbook -> plan -> Runbook -> plan yields an equivalent plan.
    actions, problems = validate_actions(to_actions(doc, SRC, DST))
    assert problems == []
    exported = from_actions(actions, NAMES.get, name=doc.metadata.name, version=2)
    again, problems = validate_actions(to_actions(exported, SRC, DST))
    assert problems == []
    assert canonical_actions(again) == canonical_actions(actions)
    original, back = document(doc)["spec"], document(exported)["spec"]
    timed = ("initial", "deltas", "cutover", "windows")
    if not any(original["schedule"].get(k) for k in timed):
        back["schedule"]["tz"] = original["schedule"]["tz"]  # no schedule carries the zone
    assert back == original


@settings(max_examples=100, deadline=None)
@given(
    runbooks(),
    st.sampled_from(SECRETS),
    st.sampled_from(["options", "scope", "mapping", "key"]),
)
def test_property_43_secrets_are_rejected(data: dict[str, Any], secret: str, where: str) -> None:
    """Feature: open-cloud-migration, Property 43: Runbook round trip, secret exclusion,
    and error paths (secrets never serialize; each rejection names its path)."""
    data = copy.deepcopy(data)
    spec = data["spec"]
    if where == "options":
        spec["options"]["note"] = f"see {secret}"
        expected = "/spec/options/note"
    elif where == "scope":
        spec["source"]["scope"]["filter"] = [secret]
        expected = "/spec/source/scope/filter/0"
    elif where == "mapping":
        spec["mappings"]["explicit"] = [{"source": "a@src.example", "dest": secret}]
        expected = "/spec/mappings/explicit/0/dest"
    else:
        spec["source"]["scope"]["accessToken"] = "x"
        expected = "/spec/source/scope/accessToken"
    result = parse(yaml.safe_dump(data))
    assert result.doc is None
    assert expected in {p.path for p in result.problems}
    try:
        doc = RunbookDoc.model_validate(data)
    except ValueError:
        return  # also invalid against the schema
    with pytest.raises(RunbookSecretError) as raised:
        dump(doc)
    assert expected in raised.value.paths


_MUTATIONS: dict[str, tuple[Any, str]] = {
    "bad_name": (lambda d: d["metadata"].__setitem__("name", "Not A Name!"), "/metadata/name"),
    "bad_size": (
        lambda d: d["spec"]["batches"].__setitem__("targetSizeGB", -1),
        "/spec/batches/targetSizeGB",
    ),
    "unknown_key": (lambda d: d["spec"].__setitem__("surprise", 1), "/spec/surprise"),
    "missing_ref": (
        lambda d: d["spec"]["source"].pop("connectorRef"),
        "/spec/source/connectorRef",
    ),
    "bad_cron": (
        lambda d: d["spec"]["schedule"].__setitem__("deltas", "not a cron"),
        "/spec/schedule/deltas",
    ),
    "bad_min": (lambda d: d["spec"]["concurrency"].__setitem__("min", 0), "/spec/concurrency/min"),
    "bad_window": (
        lambda d: d["spec"]["schedule"].__setitem__(
            "windows", [{"start": "25:00", "end": "06:00"}]
        ),
        "/spec/schedule/windows/0/start",
    ),
    "bad_kind": (lambda d: d.__setitem__("kind", "Playbook"), "/kind"),
    "bad_mapping": (
        lambda d: d["spec"]["mappings"].__setitem__("explicit", [{"source": "", "dest": "x"}]),
        "/spec/mappings/explicit/0/source",
    ),
}


def _resolves(data: Any, path: str) -> bool:
    """The path names a node of ``data``, or a missing key of an existing mapping."""
    node = data
    parts = [p.replace("~1", "/").replace("~0", "~") for p in path.split("/")[1:] if p]
    for n, part in enumerate(parts):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return isinstance(node, dict) and n == len(parts) - 1
    return True


@settings(max_examples=100, deadline=None)
@given(
    runbooks(), st.lists(st.sampled_from(sorted(_MUTATIONS)), min_size=1, max_size=3, unique=True)
)
def test_property_43_errors_carry_yaml_paths(data: dict[str, Any], mutations: list[str]) -> None:
    """Feature: open-cloud-migration, Property 43: Runbook round trip, secret exclusion,
    and error paths (every error has the YAML path of the offending node)."""
    broken = copy.deepcopy(data)
    for name in mutations:
        _MUTATIONS[name][0](broken)
    text = yaml.safe_dump(broken, sort_keys=False)
    result = parse(text)
    assert result.doc is None and result.problems
    paths = {p.path for p in result.problems}
    original = yaml.safe_load(text)
    for p in result.problems:
        assert p.path.startswith("/") and _resolves(original, p.path), p
        assert p.line is not None and p.line >= 1
    # Schedule checks run only on a schema-valid document; the rest are always reported.
    if not ({"bad_cron"} >= set(mutations)):
        expected = {_MUTATIONS[m][1] for m in mutations if m != "bad_cron"}
        assert expected <= paths, (expected, paths)
    else:
        assert _MUTATIONS["bad_cron"][1] in paths


def test_invalid_yaml_and_non_mappings_report_the_root() -> None:
    broken = parse("apiVersion: [unclosed\n")
    assert broken.doc is None and broken.problems[0].path == "/"
    assert broken.problems[0].line is not None
    assert parse("- a\n- b\n").problems[0].path == "/"


def test_plans_without_a_runbook_form_are_reported() -> None:
    actions, _ = validate_actions(
        [
            {"type": "create_job", "ref": "a", "source_conn": str(SRC), "dest_conn": str(DST)},
            {"type": "create_job", "ref": "b", "source_conn": str(SRC), "dest_conn": str(DST)},
        ]
    )
    with pytest.raises(RunbookUnsupportedError):
        from_actions(actions, NAMES.get, name="x")
    single, _ = validate_actions(
        [
            {"type": "create_job", "ref": "a", "source_conn": str(SRC), "dest_conn": str(DST)},
            {"type": "schedule", "job": "a", "kind": "cron", "action": "run", "expr": "0 1 * * *"},
        ]
    )
    with pytest.raises(RunbookUnsupportedError) as raised:
        from_actions(single, NAMES.get, name="x")
    assert [p.path for p in raised.value.problems] == ["/actions/1"]


# ----- Property 44 ------------------------------------------------------------------------

_keys = st.text(alphabet="ab/~c", min_size=1, max_size=3)
_json = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.text(alphabet="xy", max_size=2)),
    lambda children: st.one_of(
        st.lists(children, max_size=3), st.dictionaries(_keys, children, max_size=3)
    ),
    max_leaves=12,
)


def _same(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


@settings(max_examples=200, deadline=None)
@given(_json, _json)
def test_property_44_diff_applies_to_the_target(state: Any, target: Any) -> None:
    """Feature: open-cloud-migration, Property 44: Runbook diff correctness."""
    before = copy.deepcopy(state)
    ops = diff(state, target)
    assert _same(apply_diff(state, ops), target)
    assert _same(state, before)  # diff and apply never change their input
    assert diff(state, state) == [] and diff(target, target) == []


@settings(max_examples=100, deadline=None)
@given(runbooks(), runbooks())
def test_property_44_runbook_diff(first: dict[str, Any], second: dict[str, Any]) -> None:
    """Feature: open-cloud-migration, Property 44: Runbook diff correctness (documents)."""
    a = document(RunbookDoc.model_validate(first))
    b = document(RunbookDoc.model_validate(second))
    assert canonical_json(apply_diff(a, diff(a, b))) == canonical_json(b)
    assert canonical_json(apply_diff({}, diff({}, b))) == canonical_json(b)
    assert diff(b, b) == []


# ----- task 33.4: built-in Runbooks -------------------------------------------------------


def test_builtin_runbooks_validate_against_the_schema() -> None:
    builtin = load_builtin(REPO / "runbooks" / "builtin")
    assert {b.name for b in builtin} >= REQUIRED_BUILTINS
    for runbook in builtin:
        result = parse(runbook.yaml_text)
        assert result.problems == [], (runbook.name, result.problems)
        assert find_secrets(yaml.safe_load(runbook.yaml_text)) == []
        # Converts to a valid plan once its connectors exist.
        _, problems = validate_actions(to_actions(runbook.doc, SRC, DST))
        assert problems == [], runbook.name


def test_published_schema_matches_the_model() -> None:
    published = json.loads((REPO / "runbooks" / "runbook.schema.json").read_text("utf-8"))
    assert published == json.loads(json.dumps(json_schema()))
    props = json.dumps(published).lower()
    for word in ('"token"', '"secret"', '"password"', '"content"'):
        assert word not in props
