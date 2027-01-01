"""DirectoryImporter and UserMapper against SQLite and FakeStorage (Req 5.1, 5.2, 5.5)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.connectors.client import ConnectorClient, ConnectorRef, RetryPolicy
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import CapabilityNotSupportedError, TokenSet
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    DirectoryKind,
    DirectoryRecord,
    JobKind,
    MappingMethod,
    MigrationJob,
    Tenant,
    UserMapping,
)
from ocm.mapping import DirectoryImporter, InvalidIdentityError, UserMapper

ACTOR = "admin@example.com"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        yield session


def make_job(session: Session) -> MigrationJob:
    conns = [
        ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"{n}-{uuid.uuid4()}", type="fake")
        for n in ("src", "dst")
    ]
    session.add_all(conns)
    session.flush()
    job = MigrationJob(
        tenant_id=DEFAULT_TENANT_ID,
        kind=JobKind.STORAGE,
        source_conn=conns[0].id,
        dest_conn=conns[1].id,
    )
    session.add(job)
    session.flush()
    return job


def entries(session: Session, connector_id: uuid.UUID) -> dict[tuple[str, str], DirectoryRecord]:
    rows = session.scalars(
        select(DirectoryRecord).where(DirectoryRecord.connector_id == connector_id)
    )
    return {(r.kind.value, r.principal_id): r for r in rows}


def actions(session: Session) -> list[str]:
    return [e.action for e in AuditLog(session).entries()]


def import_job(session: Session, job: MigrationJob, src: FakeStorage, dst: FakeStorage) -> None:
    asyncio.run(DirectoryImporter(session).import_job(job, src, dst, actor=ACTOR))


# ----- DirectoryImporter ------------------------------------------------------------------


def test_import_job_stores_users_and_groups_of_both_sides(session: Session) -> None:
    job = make_job(session)
    src, dst = FakeStorage(), FakeStorage()
    src.add_user(" Ann@Old.com ", principal_id="u1", display_name="Ann")
    src.add_user("bob@old.com", principal_id="u2", active=False)
    src.add_group("team@old.com", principal_id="g1", display_name="Team")
    dst.add_user("ann@new.com", principal_id="n1")

    results = asyncio.run(DirectoryImporter(session).import_job(job, src, dst, actor=ACTOR))

    assert [(r.users, r.groups, r.added) for r in results] == [(2, 1, 3), (1, 0, 1)]
    stored = entries(session, job.source_conn)
    ann = stored[("user", "u1")]
    assert (ann.email, ann.email_key, ann.display_name, ann.active) == (
        "Ann@Old.com",
        "ann@old.com",
        "Ann",
        True,
    )
    assert stored[("user", "u2")].active is False
    assert stored[("group", "g1")].kind is DirectoryKind.GROUP
    assert set(entries(session, job.dest_conn)) == {("user", "n1")}
    assert actions(session) == ["directory.import", "directory.import"]


def test_reimport_updates_adds_and_removes_and_keeps_row_ids(session: Session) -> None:
    job = make_job(session)
    src, dst = FakeStorage(), FakeStorage()
    src.add_user("a@x.com", principal_id="u1")
    src.add_user("b@x.com", principal_id="u2")
    import_job(session, job, src, dst)
    first_id = entries(session, job.source_conn)[("user", "u1")].id

    src.add_user("a2@x.com", principal_id="u1")  # renamed
    src.remove_principal("u2")
    src.add_user("c@x.com", principal_id="u3")
    instance = session.get(ConnectorInstance, job.source_conn)
    assert instance is not None
    result = asyncio.run(DirectoryImporter(session).import_connector(instance, src, actor=ACTOR))

    assert (result.added, result.updated, result.removed) == (1, 1, 1)
    stored = entries(session, job.source_conn)
    assert set(stored) == {("user", "u1"), ("user", "u3")}
    assert stored[("user", "u1")].id == first_id
    assert stored[("user", "u1")].email == "a2@x.com"


def test_failed_listing_changes_nothing(session: Session) -> None:
    job = make_job(session)
    src = FakeStorage()
    src.add_user("a@x.com", principal_id="u1")
    src.add_user("b@x.com", principal_id="u2")
    import_job(session, job, src, FakeStorage())
    src.remove_principal("u1")
    src.faults.fail("list_users", lambda: RuntimeError("boom"), after=0)
    with pytest.raises(RuntimeError):
        import_job(session, job, src, FakeStorage())
    assert set(entries(session, job.source_conn)) == {("user", "u1"), ("user", "u2")}


def test_import_without_directory_capability_raises(session: Session) -> None:
    job = make_job(session)
    with pytest.raises(CapabilityNotSupportedError):
        import_job(session, job, FakeStorage(capabilities=[]), FakeStorage())
    assert session.scalars(select(DirectoryRecord)).all() == []


def test_import_through_connector_client_retries_rate_limits(session: Session) -> None:
    job = make_job(session)
    src = FakeStorage()
    src.add_user("a@x.com", principal_id="u1")
    src.faults.rate_limit("list_users", retry_after=0.0)
    instance = session.get(ConnectorInstance, job.source_conn)
    assert instance is not None

    async def sleep(_: float) -> None:
        return None

    client = ConnectorClient(
        src,
        TokenSet("t", "r"),
        ConnectorRef(DEFAULT_TENANT_ID, instance.id),
        policy=RetryPolicy(max_retries=2),
        sleep=sleep,
    )
    result = asyncio.run(DirectoryImporter(session).import_connector(instance, client, actor=ACTOR))
    assert result.users == 1
    assert src.calls["list_users"] == 2


# ----- UserMapper -------------------------------------------------------------------------


def directories(session: Session, job: MigrationJob) -> None:
    src, dst = FakeStorage(), FakeStorage()
    for email in ("Ann@Old.com", "bob@old.com", "carl@old.com", "dana@old.com"):
        src.add_user(email)
    for email in ("ann@old.com", "BOB@old.com", "carl@new.com", "dana@old.com"):
        dst.add_user(email)
    src.add_group("dana@old.com")  # groups never match users
    import_job(session, job, src, dst)


def test_auto_match_creates_unconfirmed_email_mappings(session: Session) -> None:
    job = make_job(session)
    directories(session, job)
    result = UserMapper(session).auto_match(job, actor=ACTOR)
    assert (result.created, result.updated, result.unchanged) == (3, 0, 0)
    got = {
        (m.source_identity, m.dest_identity, m.method, m.confirmed, m.valid)
        for m in UserMapper(session).mappings(job)
    }
    assert got == {
        ("Ann@Old.com", "ann@old.com", MappingMethod.AUTO_EMAIL, False, None),
        ("bob@old.com", "BOB@old.com", MappingMethod.AUTO_EMAIL, False, None),
        ("dana@old.com", "dana@old.com", MappingMethod.AUTO_EMAIL, False, None),
    }
    assert UserMapper(session).auto_match(job, actor=ACTOR).unchanged == 3


def test_auto_match_never_replaces_csv_or_manual_mappings(session: Session) -> None:
    job = make_job(session)
    directories(session, job)
    mapper = UserMapper(session)
    mapper.set(job, "ann@old.com", "someone@new.com", actor=ACTOR)
    mapper.import_csv(
        job, "source_identity,dest_identity\nbob@old.com,robert@new.com\n", actor=ACTOR
    )
    result = mapper.auto_match(job, actor=ACTOR)
    assert (result.created, result.kept_explicit) == (1, 2)
    by_source = {m.source_key: m for m in mapper.mappings(job)}
    assert by_source["ann@old.com"].dest_identity == "someone@new.com"
    assert by_source["bob@old.com"].dest_identity == "robert@new.com"


def test_csv_import_is_all_or_nothing(session: Session) -> None:
    job = make_job(session)
    mapper = UserMapper(session)
    bad = "source_identity,dest_identity\na@x.com,a@y.com\nbroken,b@y.com\n"
    result = mapper.import_csv(job, bad, actor=ACTOR)
    assert not result.ok
    assert [(e.line, e.code) for e in result.errors] == [(3, "INVALID_IDENTITY")]
    assert mapper.mappings(job) == []
    assert actions(session) == []


def test_csv_import_replaces_mappings_and_resets_validity(session: Session) -> None:
    job = make_job(session)
    mapper = UserMapper(session)
    mapping = mapper.set(job, "a@x.com", "a@y.com", actor=ACTOR)
    mapping.valid = True
    mapper.set(job, "c@x.com", "c@y.com", actor=ACTOR)
    data = (
        "source_identity,dest_identity,confirmed\n"
        "A@X.com,other@y.com,false\nb@x.com,b@y.com,true\nc@x.com,c@y.com,true\n"
    )
    result = mapper.import_csv(job, data, actor=ACTOR)
    assert (result.created, result.updated, result.unchanged) == (1, 1, 1)
    a = mapper.get(job, "a@x.com")
    assert a is not None
    assert (a.source_identity, a.dest_identity, a.method, a.confirmed, a.valid) == (
        "A@X.com",
        "other@y.com",
        MappingMethod.CSV,
        False,
        None,
    )


def test_manual_set_unset_and_confirm(session: Session) -> None:
    job = make_job(session)
    directories(session, job)
    mapper = UserMapper(session)
    mapper.auto_match(job, actor=ACTOR)
    assert mapper.confirm(job, ["ANN@old.com", "nobody@x.com"], actor=ACTOR) == 1
    ann = mapper.get(job, "ann@old.com")
    assert ann is not None and ann.confirmed

    manual = mapper.set(job, " carl@old.com ", "carl@new.com", actor=ACTOR)
    assert (manual.source_identity, manual.method, manual.confirmed) == (
        "carl@old.com",
        MappingMethod.MANUAL,
        True,
    )
    with pytest.raises(InvalidIdentityError):
        mapper.set(job, "carl@old.com", "not an email", actor=ACTOR)

    assert mapper.unset(job, "BOB@old.com", actor=ACTOR)
    assert not mapper.unset(job, "bob@old.com", actor=ACTOR)
    assert mapper.get(job, "bob@old.com") is None
    assert actions(session)[-4:] == [
        "user_mapping.auto_email",
        "user_mapping.confirm",
        "user_mapping.set",
        "user_mapping.unset",
    ]


def test_mappings_are_unique_per_job_ignoring_case(session: Session) -> None:
    job = make_job(session)
    other = make_job(session)
    mapper = UserMapper(session)
    mapper.set(job, "a@x.com", "a@y.com", actor=ACTOR)
    mapper.set(job, "A@X.COM", "b@y.com", actor=ACTOR)
    mapper.set(other, "a@x.com", "c@y.com", actor=ACTOR)
    assert [(m.source_identity, m.dest_identity) for m in mapper.mappings(job)] == [
        ("A@X.COM", "b@y.com")
    ]
    assert len(session.scalars(select(UserMapping)).all()) == 2


def test_export_csv_reimports_to_the_same_mappings(session: Session) -> None:
    job = make_job(session)
    directories(session, job)
    mapper = UserMapper(session)
    mapper.auto_match(job, actor=ACTOR)
    mapper.set(job, "=carl@old.com", "carl@new.com", actor=ACTOR)
    exported = mapper.export_csv(job)
    assert exported.startswith("source_identity,dest_identity,confirmed\r\n")

    copy = make_job(session)
    assert mapper.import_csv(copy, exported, actor=ACTOR).created == 4

    def state(j: MigrationJob) -> set[tuple[str, str, bool]]:
        return {(m.source_identity, m.dest_identity, m.confirmed) for m in mapper.mappings(j)}

    assert state(copy) == state(job)
    assert mapper.export_csv(copy) == exported
