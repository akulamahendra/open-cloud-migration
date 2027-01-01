"""The Runbook format: YAML ``apiVersion: ocm/v1``, ``kind: Runbook`` (Req 22.3, 22.5, 22.8).

Everything here is pure (no database):

- :class:`RunbookDoc` is the model; :func:`json_schema` is the published JSON Schema
  (``runbooks/runbook.schema.json``). Connectors are referenced by name
  (``connectorRef``); the schema has no field for a token, secret or Content.
- :func:`parse` returns the document or every problem with the JSON-pointer path of the
  offending YAML node (``/spec/batches/explicit/2/name``) and its line. Values matching
  secret patterns and keys naming secrets or Content are problems too.
- :func:`dump` serializes a document and refuses one that holds a secret
  (:class:`RunbookSecretError`).
- :func:`to_actions` turns a document into the PlannedActions of one new job;
  :func:`from_actions` is the inverse for plans of that shape (:class:`RunbookUnsupportedError`
  lists what does not fit).
- :func:`diff` lists add/change/remove operations from a state to a document;
  :func:`apply_diff` applies them (design Property 44).
"""

from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ocm.ai.allowlist import CONTENT_DENYLIST
from ocm.audit import canonical_json
from ocm.db.models import JobKind
from ocm.db.scheduling import ScheduleKind
from ocm.scheduling.spec import InvalidScheduleError, ScheduleSpec

__all__ = [
    "API_VERSION",
    "KIND",
    "MAX_YAML_BYTES",
    "DiffOp",
    "ParseResult",
    "RunbookDoc",
    "RunbookProblem",
    "RunbookSecretError",
    "RunbookUnsupportedError",
    "apply_diff",
    "canonical_actions",
    "diff",
    "document",
    "dump",
    "find_secrets",
    "from_actions",
    "json_schema",
    "parse",
    "to_actions",
]

API_VERSION: Final = "ocm/v1"
KIND: Final = "Runbook"
MAX_YAML_BYTES: Final = 1_000_000
JOB_REF: Final = "job"

_NAME: Final = r"^[a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?$"
_CONNECTOR: Final = r"^[^\x00-\x1f]{1,200}$"
_HHMM: Final = r"^([01]\d|2[0-3]):[0-5]\d$"

# Keys that name a credential, normalized (lowercase, no "_" or "-"); refused anywhere.
_SECRET_KEYS: Final = frozenset(
    {
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "secret",
        "clientsecret",
        "password",
        "passwd",
        "apikey",
        "credential",
        "credentials",
        "privatekey",
        "accesskey",
        "secretkey",
        "authorization",
        "deploykey",
    }
)
# Values that look like credentials of common providers.
_SECRET_PATTERNS: Final = (
    re.compile(r"ya29\.[0-9A-Za-z_-]{8,}"),  # Google OAuth access token
    re.compile(r"1//[0-9A-Za-z_-]{20,}"),  # Google refresh token
    re.compile(r"ocm_pat_[0-9A-Za-z_-]{8,}"),  # Platform API token
    re.compile(r"xox[abposr]-[0-9A-Za-z-]{8,}"),  # Slack
    re.compile(r"\bsk-[0-9A-Za-z_-]{16,}"),  # OpenAI / Anthropic keys
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}"),  # GitHub
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[0-9A-Za-z_-]{8,}\.eyJ[0-9A-Za-z_-]{8,}\."),  # JWT
    re.compile(r"(?i)\bbearer\s+[0-9A-Za-z._~+/-]{16,}"),
)
# Keys of ``spec.options`` that map to fields of the create_job action.
_JOB_FLAGS: Final = {"adaptiveThroughput": "adaptive", "selfHealing": "self_healing"}
_BATCHING: Final = "batching"
_USER_MAPPING: Final = "userMapping"


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


Name = Annotated[str, Field(pattern=_NAME)]
ConnectorRef = Annotated[str, Field(pattern=_CONNECTOR)]
Identity = Annotated[str, Field(min_length=1, max_length=320)]
Scalar = str | bool | int | float
LocalTime = Annotated[str, Field(min_length=1, max_length=40)]


class Metadata(_M):
    name: Name
    version: int = Field(default=1, ge=1)
    description: str | None = Field(default=None, max_length=1000)


class SourceSpec(_M):
    connector_ref: ConnectorRef = Field(alias="connectorRef")
    scope: dict[str, Any] = Field(default_factory=dict)


class DestinationSpec(_M):
    connector_ref: ConnectorRef = Field(alias="connectorRef")


MappingStrategy = Literal["email", "ai", "csv", "manual"]


def _email_first() -> list[MappingStrategy]:
    return ["email"]


class UserMappingSpec(_M):
    strategy: list[MappingStrategy] = Field(
        default_factory=_email_first, min_length=1, max_length=4
    )


class ExplicitMapping(_M):
    source: Identity
    dest: Identity


class MappingsSpec(_M):
    users: UserMappingSpec = Field(default_factory=UserMappingSpec)
    roles: str = Field(default="default", min_length=1, max_length=64)
    explicit: list[ExplicitMapping] = Field(default_factory=list, max_length=20_000)


class ExplicitBatch(_M):
    name: str = Field(min_length=1, max_length=200)
    owners: list[Annotated[str, Field(max_length=320)]] = Field(
        default_factory=list, max_length=20_000
    )


class BatchesSpec(_M):
    strategy: Literal["by-owner", "explicit"] = "by-owner"
    target_size_gb: float = Field(default=50, gt=0, le=1_000_000, alias="targetSizeGB")
    explicit: list[ExplicitBatch] = Field(default_factory=list, max_length=1000)


class ConcurrencySpec(_M):
    min: int = Field(default=1, ge=1, le=256)
    max: int = Field(default=8, ge=1, le=256)


class WindowSpec(_M):
    start: str = Field(pattern=_HHMM)
    end: str = Field(pattern=_HHMM)
    days: str = Field(default="*", min_length=1, max_length=100)


class ScheduleSection(_M):
    tz: str = Field(default="UTC", min_length=1, max_length=64)
    initial: LocalTime | None = None
    # A cron expression (one recurring Delta_Pass schedule) or a list of local date-times.
    deltas: str | list[LocalTime] | None = None
    cutover: LocalTime | None = None
    windows: list[WindowSpec] = Field(default_factory=list, max_length=50)


class Spec(_M):
    kind: JobKind = JobKind.STORAGE
    source: SourceSpec
    destination: DestinationSpec
    mappings: MappingsSpec = Field(default_factory=MappingsSpec)
    batches: BatchesSpec = Field(default_factory=BatchesSpec)
    options: dict[Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")], Scalar] = Field(
        default_factory=dict, max_length=100
    )
    concurrency: ConcurrencySpec = Field(default_factory=ConcurrencySpec)
    schedule: ScheduleSection = Field(default_factory=ScheduleSection)
    # Destination objects a database migration may overwrite (destructive, Req 29.7).
    overwrite: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=10_000
    )

    @field_validator("options")
    @classmethod
    def _no_reserved(cls, value: dict[str, Scalar]) -> dict[str, Scalar]:
        for key in value:
            if key in (_BATCHING, _USER_MAPPING):
                raise ValueError(f"{key} is set by spec.batches / spec.mappings")
        return value


class RunbookDoc(_M):
    api_version: Literal["ocm/v1"] = Field(alias="apiVersion")
    kind: Literal["Runbook"]
    metadata: Metadata
    spec: Spec


def json_schema() -> dict[str, Any]:
    """The published JSON Schema of the Runbook format."""
    schema = RunbookDoc.model_json_schema(by_alias=True, mode="validation")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://open-cloud-migration.dev/schemas/runbook-v1.json",
        **schema,
    }


def document(doc: RunbookDoc) -> dict[str, Any]:
    """The document as plain JSON data (aliases, no ``None`` values)."""
    data: dict[str, Any] = doc.model_dump(mode="json", by_alias=True, exclude_none=True)
    return data


# ----- problems and secrets ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunbookProblem:
    path: str
    message: str
    line: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "message": self.message, "line": self.line}


class RunbookSecretError(ValueError):
    def __init__(self, paths: Sequence[str]) -> None:
        super().__init__(f"Runbook holds secret or Content values at {', '.join(paths)}")
        self.paths = list(paths)


class RunbookUnsupportedError(ValueError):
    def __init__(self, problems: Sequence[RunbookProblem]) -> None:
        super().__init__("the plan cannot be expressed as a Runbook")
        self.problems = list(problems)


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _unescape(part: str) -> str:
    return part.replace("~1", "/").replace("~0", "~")


def _pointer(parts: Iterable[str | int]) -> str:
    return "".join(f"/{_escape(str(p))}" for p in parts) or "/"


def _norm(key: str) -> str:
    return re.sub(r"[_\-\s]", "", key).lower()


def find_secrets(data: Any, path: tuple[str | int, ...] = ()) -> list[RunbookProblem]:
    """Keys naming a secret or Content and values matching a secret pattern."""
    found: list[RunbookProblem] = []
    if isinstance(data, Mapping):
        for key, value in data.items():
            name = str(key)
            child = (*path, name)
            if _norm(name) in _SECRET_KEYS:
                found.append(RunbookProblem(_pointer(child), "secrets are not allowed in Runbooks"))
                continue
            if name.lower() in CONTENT_DENYLIST:
                found.append(RunbookProblem(_pointer(child), "Content is not allowed in Runbooks"))
                continue
            found += find_secrets(value, child)
    elif isinstance(data, list | tuple):
        for n, value in enumerate(data):
            found += find_secrets(value, (*path, n))
    elif isinstance(data, str) and any(p.search(data) for p in _SECRET_PATTERNS):
        found.append(RunbookProblem(_pointer(path), "value looks like a secret or token"))
    return found


# ----- parse and dump ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParseResult:
    doc: RunbookDoc | None
    problems: list[RunbookProblem]
    data: Any = None


def _node_lines(text: str) -> dict[str, int]:
    """JSON pointer -> 1-based line of every node of the YAML text."""
    lines: dict[str, int] = {}
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return lines

    def walk(node: yaml.Node, parts: tuple[str | int, ...]) -> None:
        lines[_pointer(parts)] = node.start_mark.line + 1
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                walk(value, (*parts, str(key.value)))
        elif isinstance(node, yaml.SequenceNode):
            for n, value in enumerate(node.value):
                walk(value, (*parts, n))

    if root is not None:
        walk(root, ())
    return lines


def _error_path(data: Any, loc: Sequence[str | int], missing: bool) -> tuple[str | int, ...]:
    """Pointer parts of a pydantic error location, following only keys present in the
    document (union member tags are skipped); a missing field ends the path."""
    parts: list[str | int] = []
    node = data
    for n, seg in enumerate(loc):
        last = n == len(loc) - 1
        if isinstance(node, Mapping) and str(seg) in node:
            node = node[str(seg)]
            parts.append(str(seg))
        elif isinstance(node, list) and isinstance(seg, int) and 0 <= seg < len(node):
            node = node[seg]
            parts.append(seg)
        elif isinstance(node, Mapping) and (last or missing) and isinstance(seg, str):
            parts.append(seg)  # a missing key, or an extra key's name
            break
    return tuple(parts)


def _schedule_problems(spec: Spec) -> list[RunbookProblem]:
    problems: list[RunbookProblem] = []
    s = spec.schedule
    base = "/spec/schedule"

    def check(spec_: ScheduleSpec, path: str) -> None:
        try:
            spec_.validate()
        except InvalidScheduleError as exc:
            target = f"{base}/tz" if exc.field == "tz" else path
            problems.append(RunbookProblem(target, str(exc)))

    if s.initial is not None:
        check(ScheduleSpec(ScheduleKind.AT, s.initial, s.tz), f"{base}/initial")
    if isinstance(s.deltas, str):
        check(ScheduleSpec(ScheduleKind.CRON, s.deltas, s.tz), f"{base}/deltas")
    elif s.deltas is not None:
        for n, at in enumerate(s.deltas):
            check(ScheduleSpec(ScheduleKind.AT, at, s.tz), f"{base}/deltas/{n}")
    if s.cutover is not None:
        check(ScheduleSpec(ScheduleKind.AT, s.cutover, s.tz), f"{base}/cutover")
    for n, w in enumerate(s.windows):
        check(
            ScheduleSpec(ScheduleKind.WINDOW, w.days, s.tz, w.start, w.end), f"{base}/windows/{n}"
        )
    if spec.concurrency.min > spec.concurrency.max:
        problems.append(RunbookProblem("/spec/concurrency/min", "min must not exceed max"))
    if spec.batches.strategy == "explicit" and not spec.batches.explicit:
        problems.append(
            RunbookProblem("/spec/batches/explicit", "the explicit strategy needs Batches")
        )
    return problems


def _dedupe(problems: Iterable[RunbookProblem]) -> list[RunbookProblem]:
    seen: set[tuple[str, str]] = set()
    out = []
    for p in problems:
        if (p.path, p.message) not in seen:
            seen.add((p.path, p.message))
            out.append(p)
    return out


def parse(text: str) -> ParseResult:
    """The document of a Runbook YAML text, or every problem with its path (module doc)."""
    if len(text.encode("utf-8")) > MAX_YAML_BYTES:
        return ParseResult(None, [RunbookProblem("/", f"at most {MAX_YAML_BYTES} bytes")])
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else None
        problem = getattr(exc, "problem", None) or str(exc)
        return ParseResult(None, [RunbookProblem("/", f"invalid YAML: {problem}", line)])
    if not isinstance(data, dict):
        return ParseResult(None, [RunbookProblem("/", "a Runbook is a YAML mapping", 1)], data)
    lines = _node_lines(text)
    problems: list[RunbookProblem] = []
    doc: RunbookDoc | None = None
    try:
        doc = RunbookDoc.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            loc = list(err.get("loc", ()))
            parts = _error_path(data, loc, err.get("type") == "missing")
            problems.append(RunbookProblem(_pointer(parts), err.get("msg", "invalid value")))
    problems += find_secrets(data)
    if doc is not None:
        problems += _schedule_problems(doc.spec)
    problems = [
        RunbookProblem(p.path, p.message, p.line or _line_of(lines, p.path)) for p in problems
    ]
    problems = _dedupe(problems)
    return ParseResult(None if problems else doc, problems, data)


def _line_of(lines: Mapping[str, int], path: str) -> int | None:
    while True:
        if path in lines:
            return lines[path]
        if path in ("", "/"):
            return lines.get("/")
        path = path.rsplit("/", 1)[0] or "/"


def dump(doc: RunbookDoc) -> str:
    """YAML of ``doc``; raises :class:`RunbookSecretError` for a secret or Content value."""
    data = document(doc)
    secrets = find_secrets(data)
    if secrets:
        raise RunbookSecretError([p.path for p in secrets])
    text: str = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    return text


# ----- Runbook <-> PlannedActions ---------------------------------------------------------


def to_actions(
    doc: RunbookDoc, source_conn: uuid.UUID, dest_conn: uuid.UUID
) -> list[dict[str, Any]]:
    """PlannedActions of one new job (ref ``job``) built from ``doc``."""
    spec = doc.spec
    options: dict[str, Any] = {k: v for k, v in spec.options.items() if k not in _JOB_FLAGS}
    options[_BATCHING] = {
        "strategy": spec.batches.strategy,
        "targetSizeGB": spec.batches.target_size_gb,
    }
    options[_USER_MAPPING] = {
        "strategy": list(spec.mappings.users.strategy),
        "roles": spec.mappings.roles,
    }
    flags = {field: bool(spec.options.get(key, False)) for key, field in _JOB_FLAGS.items()}
    actions: list[dict[str, Any]] = [
        {
            "id": JOB_REF,
            "type": "create_job",
            "ref": JOB_REF,
            "kind": spec.kind.value,
            "source_conn": str(source_conn),
            "dest_conn": str(dest_conn),
            "scope": copy.deepcopy(spec.source.scope),
            "options": options,
            "concurrency_min": spec.concurrency.min,
            "concurrency_max": spec.concurrency.max,
            **flags,
        }
    ]
    actions += [
        {"id": f"batch-{n}", "type": "create_batch", "job": JOB_REF, "name": b.name,
         "owners": list(b.owners)}
        for n, b in enumerate(spec.batches.explicit, start=1)
    ]  # fmt: skip
    actions += [
        {"id": f"map-{n}", "type": "map_user", "job": JOB_REF, "source_identity": m.source,
         "dest_identity": m.dest}
        for n, m in enumerate(spec.mappings.explicit, start=1)
    ]  # fmt: skip
    s = spec.schedule

    def schedule(id_: str, kind: str, action: str, expr: str, **extra: Any) -> dict[str, Any]:
        return {"id": id_, "type": "schedule", "job": JOB_REF, "kind": kind, "action": action,
                "expr": expr, "tz": s.tz, **extra}  # fmt: skip

    if s.initial is not None:
        actions.append(schedule("initial-pass", "at", "run", s.initial))
    if isinstance(s.deltas, str):
        actions.append(schedule("deltas", "cron", "delta", s.deltas))
    elif s.deltas is not None:
        actions += [
            schedule(f"delta-{n}", "at", "delta", at) for n, at in enumerate(s.deltas, start=1)
        ]
    actions += [
        schedule(f"window-{n}", "window", "run", w.days, window_start=w.start, window_end=w.end)
        for n, w in enumerate(s.windows, start=1)
    ]
    if s.cutover is not None:
        actions.append(
            {"id": "cutover", "type": "cutover", "job": JOB_REF, "at": s.cutover, "tz": s.tz}
        )
    if spec.overwrite:
        actions.append(
            {"id": "overwrite", "type": "database_overwrite", "job": JOB_REF,
             "objects": list(spec.overwrite)}
        )  # fmt: skip
    return actions


def _is_scalar(value: Any) -> bool:
    return isinstance(value, str | bool | int | float)


def from_actions(
    actions: Sequence[Mapping[str, Any]],
    connector_name: Callable[[str], str | None],
    *,
    name: str,
    version: int = 1,
    description: str | None = None,
) -> RunbookDoc:
    """The Runbook of a plan with one ``create_job`` and actions on that job only.

    ``connector_name`` maps a connector id to its name (``None``: unknown). Raises
    :class:`RunbookUnsupportedError` listing each action that does not fit.
    """
    problems: list[RunbookProblem] = []

    def bad(n: int, message: str, field: str = "") -> None:
        problems.append(RunbookProblem(f"/actions/{n}{'/' + field if field else ''}", message))

    jobs = [(n, a) for n, a in enumerate(actions) if a.get("type") == "create_job"]
    if len(jobs) != 1:
        raise RunbookUnsupportedError(
            [RunbookProblem("/actions", "a Runbook describes exactly one create_job action")]
        )
    job_n, job = jobs[0]
    ref = str(job.get("ref"))
    refs: dict[str, str | None] = {}
    for field in ("source_conn", "dest_conn"):
        refs[field] = connector_name(str(job.get(field)))
        if refs[field] is None:
            bad(job_n, "connector not found", field)
    raw_options = dict(job.get("options") or {})
    batching = raw_options.pop(_BATCHING, None) or {}
    user_mapping = raw_options.pop(_USER_MAPPING, None) or {}
    options: dict[str, Any] = {}
    for key, value in raw_options.items():
        if key in _JOB_FLAGS or not _is_scalar(value):
            bad(job_n, f"option {key} has no Runbook form", f"options/{key}")
        else:
            options[key] = value
    for key, field in _JOB_FLAGS.items():
        if job.get(field):
            options[key] = True

    explicit_batches: list[dict[str, Any]] = []
    mappings: list[dict[str, str]] = []
    schedule: dict[str, Any] = {}
    delta_list: list[str] = []
    windows: list[dict[str, str]] = []
    overwrite: list[str] = []
    zones: set[str] = set()
    for n, action in enumerate(actions):
        kind = action.get("type")
        if kind == "create_job":
            continue
        if action.get("job") != ref:
            bad(n, "the action targets another job", "job")
            continue
        if kind == "create_batch":
            explicit_batches.append({"name": action["name"], "owners": list(action["owners"])})
        elif kind == "map_user":
            mappings.append({"source": action["source_identity"], "dest": action["dest_identity"]})
        elif kind == "schedule":
            zones.add(str(action.get("tz", "UTC")))
            shape = (action.get("kind"), action.get("action", "run"))
            if shape == ("at", "run") and "initial" not in schedule:
                schedule["initial"] = action["expr"]
            elif shape == ("cron", "delta") and "deltas" not in schedule and not delta_list:
                schedule["deltas"] = action["expr"]
            elif shape == ("at", "delta") and "deltas" not in schedule:
                delta_list.append(action["expr"])
            elif shape == ("window", "run"):
                windows.append(
                    {"start": action["window_start"], "end": action["window_end"],
                     "days": action["expr"]}
                )  # fmt: skip
            else:
                bad(n, f"a {shape[0]}/{shape[1]} schedule has no Runbook form")
        elif kind == "cutover" and "cutover" not in schedule:
            zones.add(str(action.get("tz", "UTC")))
            schedule["cutover"] = action["at"]
        elif kind == "database_overwrite" and not overwrite:
            overwrite = list(action["objects"])
        else:
            bad(n, f"a {kind} action has no Runbook form", "type")
    if len(zones) > 1:
        problems.append(RunbookProblem("/actions", "all schedules must use one time zone"))
    if problems:
        raise RunbookUnsupportedError(problems)
    if delta_list:
        schedule["deltas"] = delta_list
    if windows:
        schedule["windows"] = windows
    schedule["tz"] = zones.pop() if zones else "UTC"
    metadata: dict[str, Any] = {"name": name, "version": version}
    if description:
        metadata["description"] = description
    data = {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": metadata,
        "spec": {
            "kind": job.get("kind", JobKind.STORAGE.value),
            "source": {"connectorRef": refs["source_conn"], "scope": dict(job.get("scope") or {})},
            "destination": {"connectorRef": refs["dest_conn"]},
            "mappings": {
                "users": {"strategy": user_mapping.get("strategy", ["email"])},
                "roles": user_mapping.get("roles", "default"),
                "explicit": mappings,
            },
            "batches": {
                "strategy": batching.get(
                    "strategy", "explicit" if explicit_batches else "by-owner"
                ),
                "targetSizeGB": batching.get("targetSizeGB", 50),
                "explicit": explicit_batches,
            },
            "options": options,
            "concurrency": {
                "min": job.get("concurrency_min", 1),
                "max": job.get("concurrency_max", 8),
            },
            "schedule": schedule,
            "overwrite": overwrite,
        },
    }
    try:
        return RunbookDoc.model_validate(data)
    except ValidationError as exc:
        raise RunbookUnsupportedError(
            [
                RunbookProblem(_pointer(err.get("loc", ())), err.get("msg", "invalid value"))
                for err in exc.errors()
            ]
        ) from None


_DEFAULT_OPTIONS: Final = {
    _BATCHING: {"strategy": "by-owner", "targetSizeGB": 50},
    _USER_MAPPING: {"strategy": ["email"], "roles": "default"},
}


def canonical_actions(actions: Sequence[Mapping[str, Any]]) -> list[str]:
    """A comparable form of a plan's actions: ids and ``ai_proposed`` dropped, the Runbook
    defaults of batching and user mapping filled in, sorted. Two plans are equivalent when
    their canonical forms are equal."""
    out = []
    for action in actions:
        item = {k: v for k, v in action.items() if k not in ("id", "ai_proposed")}
        if item.get("type") == "create_job":
            item["options"] = {**_DEFAULT_OPTIONS, **dict(item.get("options") or {})}
            batching = item["options"][_BATCHING]
            item["options"][_BATCHING] = {
                **batching,
                "targetSizeGB": float(batching.get("targetSizeGB", 50)),
            }
        out.append(canonical_json(item))
    return sorted(out)


# ----- diff -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DiffOp:
    op: Literal["add", "change", "remove"]
    path: str
    value: Any = None
    before: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {"op": self.op, "path": self.path, "value": self.value, "before": self.before}


def _same(a: Any, b: Any) -> bool:
    return type(a) is type(b) and canonical_json(a) == canonical_json(b)


def diff(state: Any, target: Any, _parts: tuple[str | int, ...] = ()) -> list[DiffOp]:
    """Operations that turn ``state`` into ``target`` (both plain JSON data)."""
    if isinstance(state, dict) and isinstance(target, dict):
        ops: list[DiffOp] = []
        for key in sorted(set(state) | set(target)):
            child = (*_parts, key)
            if key not in target:
                ops.append(DiffOp("remove", _pointer(child), before=copy.deepcopy(state[key])))
            elif key not in state:
                ops.append(DiffOp("add", _pointer(child), value=copy.deepcopy(target[key])))
            else:
                ops += diff(state[key], target[key], child)
        return ops
    if isinstance(state, list) and isinstance(target, list) and len(state) == len(target):
        return [op for n in range(len(state)) for op in diff(state[n], target[n], (*_parts, n))]
    if _same(state, target):
        return []
    return [
        DiffOp("change", _pointer(_parts), value=copy.deepcopy(target), before=copy.deepcopy(state))
    ]


def apply_diff(state: Any, ops: Iterable[DiffOp]) -> Any:
    """``state`` with ``ops`` applied (a copy; ``state`` is unchanged)."""
    result = copy.deepcopy(state)
    for op in ops:
        if op.path == "/":
            result = copy.deepcopy(op.value) if op.op != "remove" else None
            continue
        parts = [_unescape(p) for p in op.path.split("/")[1:]]
        node = result
        for part in parts[:-1]:
            node = node[int(part)] if isinstance(node, list) else node[part]
        last: str | int = int(parts[-1]) if isinstance(node, list) else parts[-1]
        if op.op == "remove":
            del node[last]
        else:
            node[last] = copy.deepcopy(op.value)
    return result
