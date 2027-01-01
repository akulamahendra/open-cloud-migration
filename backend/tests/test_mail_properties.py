"""Feature: open-cloud-migration, Property 32: Mail mapping, filters, and Message-ID idempotence.

For any mailbox: each label maps deterministically to one folder under the chosen strategy;
selected messages equal those matching the date and folder filters; sender, recipients,
timestamps, and read state are preserved; and running a Delta_Pass twice adds no duplicate
Message-IDs.

Validates: Requirements 15.3, 15.4, 15.5, 15.6
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from ocm.mail.dedupe import InMemoryMessageIdIndex, message_key, normalize_message_id
from ocm.mail.filters import MailFilter, message_folders
from ocm.mail.labels import SYSTEM_FOLDERS, LabelStrategy, folder_for_label, place_message
from ocm.mail.migrator import MailMigrator, MailOptions
from ocm.mail.model import MessageInfo, message_info

from .messaging_fakes import MemoryMailbox, client

T0 = datetime(2025, 1, 1, tzinfo=UTC)
USER_LABELS = ["Work", "Work/Clients", "Personal", "Travel/2025/Q1", "Receipts", " a / b "]
SYSTEM_LABELS = [*SYSTEM_FOLDERS, "UNREAD", "STARRED", "IMPORTANT", "CATEGORY_SOCIAL"]
ALL_LABELS = USER_LABELS + SYSTEM_LABELS

emails = st.sampled_from(["ann@a.example", "bob@b.example", "cy@c.example", "dee@d.example"])
times = st.integers(min_value=0, max_value=60 * 24).map(lambda h: T0 + timedelta(hours=h))


@st.composite
def messages(draw: st.DrawFn) -> list[tuple[MessageInfo, bytes]]:
    count = draw(st.integers(min_value=0, max_value=12))
    out: list[tuple[MessageInfo, bytes]] = []
    for i in range(count):
        received = draw(times)
        info = MessageInfo(
            message_id=f"<Msg-{i}@Example.COM>",
            sender=draw(emails),
            recipients=tuple(draw(st.lists(emails, min_size=1, max_size=3))),
            cc=tuple(draw(st.lists(emails, max_size=2))),
            sent_at=received - timedelta(minutes=draw(st.integers(0, 120))),
            received_at=received,
            read=draw(st.booleans()),
            labels=tuple(draw(st.lists(st.sampled_from(ALL_LABELS), max_size=4, unique=True))),
        )
        out.append((info, f"Message-ID: {info.message_id}\r\n\r\nbody {i}".encode()))
    return out


@st.composite
def filters(draw: st.DrawFn) -> MailFilter:
    after = draw(st.none() | times)
    before = draw(st.none() | times)
    if after is not None and before is not None and after >= before:
        after, before = before - timedelta(hours=1), after + timedelta(hours=1)
    folder_names = ["/Inbox", "/Work", "/Personal", "/Sent Items", "/Travel"]
    return MailFilter(
        received_after=after,
        received_before=before,
        include_folders=tuple(draw(st.lists(st.sampled_from(folder_names), max_size=2))),
        exclude_folders=tuple(draw(st.lists(st.sampled_from(folder_names), max_size=1))),
    )


@given(
    st.lists(st.sampled_from(ALL_LABELS), max_size=6), st.sampled_from(LabelStrategy), st.randoms()
)
def test_labels_map_deterministically_to_one_folder(
    labels: list[str], strategy: LabelStrategy, rnd: random.Random
) -> None:
    for label in labels:
        assert folder_for_label(label, strategy) == folder_for_label(label, strategy)
    placement = place_message(labels, strategy)
    shuffled = list(labels)
    rnd.shuffle(shuffled)
    assert place_message(shuffled, strategy) == placement
    assert placement.folder.startswith("/")
    if strategy is LabelStrategy.CATEGORY_PLUS_INBOX:
        assert placement.folder in {*SYSTEM_FOLDERS.values(), "/Archive"}
    user = [lbl for lbl in labels if folder_for_label(lbl, strategy) not in SYSTEM_FOLDERS.values()]
    if strategy is not LabelStrategy.CATEGORY_PLUS_INBOX and any(
        folder_for_label(lbl, strategy) for lbl in user
    ):
        assert placement.folder in {folder_for_label(lbl, strategy) for lbl in user}


def _run(
    source: MemoryMailbox, dest: MemoryMailbox, options: MailOptions, index: InMemoryMessageIdIndex
) -> int:
    migrator = MailMigrator(client(source), client(dest), options, index)
    return asyncio.run(migrator.run()).written


@given(messages(), filters(), st.sampled_from(LabelStrategy), messages())
def test_mail_pass_filters_preserves_and_is_idempotent(
    mailbox: list[tuple[MessageInfo, bytes]],
    mail_filter: MailFilter,
    strategy: LabelStrategy,
    later: list[tuple[MessageInfo, bytes]],
) -> None:
    source, dest = MemoryMailbox(), MemoryMailbox()
    for label in USER_LABELS:
        source.add_label(label)
    for info, raw in mailbox:
        source.add_message(info, raw)
    options = MailOptions(strategy=strategy, filter=mail_filter, seed_from_destination=False)
    index = InMemoryMessageIdIndex()

    _run(source, dest, options, index)

    expected = {
        normalize_message_id(info.message_id): (info, raw)
        for info, raw in mailbox
        if mail_filter.matches(info.received_at, message_folders(info.labels, None))
    }
    written = {normalize_message_id(message_info(m.meta).message_id): m for m in dest.messages}
    assert set(written) == set(expected)
    for key, stored in written.items():
        info, raw = expected[key]
        got = message_info(stored.meta)
        assert stored.raw == raw
        assert (got.sender, got.recipients, got.cc) == (info.sender, info.recipients, info.cc)
        assert (got.sent_at, got.received_at, got.read) == (
            info.sent_at,
            info.received_at,
            info.read,
        )
        assert stored.folder.casefold() == place_message(info.labels, strategy).folder.casefold()

    # Delta_Pass twice, with new mail (some re-using old Message-IDs) arriving in between.
    for info, raw in later:
        source.add_message(info, raw)
    _run(source, dest, options, index)
    _run(source, dest, options, index)
    keys = [message_key(m.meta) for m in dest.messages]
    assert len(keys) == len(set(keys))
    selected_later = {
        normalize_message_id(info.message_id)
        for info, _ in later
        if mail_filter.matches(info.received_at, message_folders(info.labels, None))
    }
    assert set(normalize_message_id(message_info(m.meta).message_id) for m in dest.messages) == (
        set(expected) | selected_later
    )


@given(messages())
def test_seeding_skips_messages_already_at_the_destination(
    mailbox: list[tuple[MessageInfo, bytes]],
) -> None:
    source, dest = MemoryMailbox(), MemoryMailbox()
    for info, raw in mailbox:
        source.add_message(info, raw)
        dest.add_message(info, raw)  # migrated before, by other means
    before = len(dest.messages)
    written = _run(source, dest, MailOptions(), InMemoryMessageIdIndex())
    assert written == 0 and len(dest.messages) == before


@given(
    st.text(min_size=1, max_size=20).filter(lambda s: s.strip() and "<" not in s and ">" not in s)
)
def test_message_id_normalization(value: str) -> None:
    key = normalize_message_id(value)
    assert normalize_message_id(f"  <{value.upper()}>  ") == normalize_message_id(value.upper())
    assert key is None or key == key.casefold()
