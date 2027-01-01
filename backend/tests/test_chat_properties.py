"""Feature: open-cloud-migration, Property 33: Chat threads, channel mapping, and fallback author.

For any conversation set and channel mapping, every message lands in its mapped destination
channel, every reply keeps its parent thread, and messages from authors without a valid
mapping are posted by the fallback account with the original author name included.

Validates: Requirements 16.2, 16.3, 16.6
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from ocm.chat.mapping import (
    AuthorResolver,
    ChannelMapper,
    ChannelTarget,
    fallback_text,
    write_order,
)
from ocm.chat.migrator import ChatMigrator, ChatOptions, InMemoryChatIndex
from ocm.chat.model import EXTRA_THREAD_PARENT, ChatMessage

from .messaging_fakes import MemoryChat, client

T0 = datetime(2024, 6, 1, tzinfo=UTC)
AUTHORS = [("U1", "Ann", "ann@src.example"), ("U2", "Bob", "bob@src.example"), ("U3", "Cy", None)]
FALLBACK = "migration-bot@dst.example"


@st.composite
def workspaces(draw: st.DrawFn) -> tuple[MemoryChat, dict[str, ChannelTarget], dict[str, str]]:
    source = MemoryChat()
    mapping: dict[str, ChannelTarget] = {}
    for c in range(draw(st.integers(1, 3))):
        channel = source.add_channel(f"C{c}", f"chan-{c}")
        if draw(st.booleans()):
            mapping[channel.source_id] = (
                ChannelTarget(dest_id=f"team/dest-{c}")
                if draw(st.booleans())
                else ChannelTarget(team_id="team", create=True)
            )
        messages: list[ChatMessage] = []
        for m in range(draw(st.integers(0, 8))):
            author_id, name, email = draw(st.sampled_from(AUTHORS))
            parent = None
            reply = draw(st.booleans())
            if messages and reply:
                root = draw(st.sampled_from(messages))
                parent = root.parent_id or root.source_id
            message = ChatMessage(
                source_id=f"C{c}/{m}",
                channel_id=channel.source_id,
                text=f"hello {m}",
                created_at=T0 + timedelta(seconds=draw(st.integers(0, 50))),
                author_id=author_id,
                author_name=name,
                author_email=email,
                parent_id=parent,
            )
            messages.append(message)
            meta = source.add_post(message, channel)
            if draw(st.booleans()) and m % 3 == 0:
                source.add_file(meta, f"f{m}.txt", b"data")
    mapped_users = draw(
        st.dictionaries(st.sampled_from(["ann@src.example", "bob@src.example", "u3"]), st.just(""))
    )
    users = {k: f"{k.split('@')[0]}@dst.example" for k in mapped_users}
    return source, mapping, users


@given(workspaces())
def test_chat_pass_threads_channels_and_fallback(
    workspace: tuple[MemoryChat, dict[str, ChannelTarget], dict[str, str]],
) -> None:
    source, mapping, users = workspace
    dest = MemoryChat()
    options = ChatOptions(mapper=ChannelMapper(mapping), fallback_account=FALLBACK)
    index = InMemoryChatIndex()
    resolver = AuthorResolver(users, FALLBACK)

    result = asyncio.run(ChatMigrator(client(source), client(dest), options, resolver, index).run())

    metas = {meta.source_id: meta for meta, _ in source.posts}
    expected = {sid for sid, meta in metas.items() if meta.parent_id in mapping}
    by_source = {p.message.source_id: p for p in dest.posted}
    assert set(by_source) == expected
    assert result.written == len(expected)
    opened = {source_id: target for target, source_id in dest.opened}
    assert set(opened) == {c.source_id for c in source.channels if c.source_id in mapping}
    for sid, posted in by_source.items():
        meta = metas[sid]
        target = mapping[str(meta.parent_id)]
        assert opened[str(meta.parent_id)] == ChannelTarget(
            dest_id=target.dest_id,
            team_id=target.team_id,
            name=None
            if target.dest_id
            else next(c.name for c in source.channels if c.source_id == meta.parent_id),
            create=target.create,
        )
        if target.dest_id is not None:
            assert posted.channel.dest_id == target.dest_id
        parent = meta.extra.get(EXTRA_THREAD_PARENT)
        if parent:
            assert posted.parent == by_source[parent].ref
            assert dest.posted.index(by_source[parent]) < dest.posted.index(posted)
        else:
            assert posted.parent is None
        email, author_id = meta.extra.get("author_email"), meta.extra.get("author_id")
        mapped = users.get(email or "") or users.get((author_id or "").lower())
        if mapped:
            assert (posted.identity, posted.fallback, posted.text) == (
                mapped,
                False,
                posted.message.text,
            )
        else:
            name = meta.extra.get("author_name")
            assert posted.identity == FALLBACK and posted.fallback
            assert posted.text.startswith(f"Originally posted by {name}")
            assert posted.message.text in posted.text
    # Top-level messages of a channel are written in timestamp order.
    for channel in {p.channel.dest_id for p in dest.posted}:
        tops = [
            p.message.created_at
            for p in dest.posted
            if p.channel.dest_id == channel and p.parent is None
        ]
        assert tops == sorted(tops)
    assert len(dest.completed) == len(opened)

    # A second pass writes nothing new.
    again = asyncio.run(ChatMigrator(client(source), client(dest), options, resolver, index).run())
    assert again.written == 0 and len(dest.posted) == len(expected)


@given(st.lists(st.tuples(st.integers(0, 20), st.integers(0, 5)), max_size=15))
def test_write_order_puts_parents_first(spec: list[tuple[int, int]]) -> None:
    source = MemoryChat()
    channel = source.add_channel("C", "c")
    metas = []
    for i, (offset, parent_pick) in enumerate(spec):
        parent = f"C/{parent_pick}" if parent_pick < i and parent_pick % 2 == 0 else None
        message = ChatMessage(
            source_id=f"C/{i}",
            channel_id="C",
            text="",
            created_at=T0 + timedelta(seconds=offset),
            parent_id=parent,
        )
        metas.append(source.add_post(message, channel))
    ordered = write_order(metas)
    assert sorted(m.source_id for m in ordered) == sorted(m.source_id for m in metas)
    position = {m.source_id: i for i, m in enumerate(ordered)}
    for meta in metas:
        parent = meta.extra.get(EXTRA_THREAD_PARENT)
        if parent:
            assert position[parent] < position[meta.source_id]


def test_fallback_text_names_the_original_author() -> None:
    resolver = AuthorResolver({}, FALLBACK)
    source = MemoryChat()
    channel = source.add_channel("C", "c")
    meta = source.add_post(
        ChatMessage("C/1", "C", "hi", T0, author_id="U9", author_name="Zed"), channel
    )
    post_as = resolver.resolve(meta)
    assert post_as.identity == FALLBACK
    assert fallback_text("hi", post_as) == "Originally posted by Zed\n\nhi"
