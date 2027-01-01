"""Phase 7 and 8 models: the mailbox Message-ID index and the chat message index.

- :class:`MailMessageIndex` (Req 15.6): one row per message present at the destination of
  a mail job, keyed by ``(job_id, mailbox, message_key)``. ``message_key`` is the
  normalized ``Message-ID`` (see :func:`ocm.mail.dedupe.normalize_message_id`); calendar
  events and contacts use ``event:<uid>`` and ``contact:<uid>``. A Delta_Pass transfers
  only messages whose key is absent, and the unique constraint keeps a concurrent pass
  from recording a message twice.
- :class:`ChatMessageIndex` (Req 16.2): source message id to destination message reference
  for a chat job, so replies written in a later pass find their parent thread and a
  re-run never posts a message twice.

Neither table stores Content; keys are message identifiers and destination ids.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped

__all__ = ["ChatMessageIndex", "MailMessageIndex"]

KEY_LENGTH = 1024


class MailMessageIndex(TenantScoped, Base):
    __tablename__ = "mail_message_index"
    __table_args__ = (
        UniqueConstraint(
            "job_id", "mailbox", "message_key", name="uq_mail_message_index_job_id_mailbox_key"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True
    )
    mailbox: Mapped[str] = mapped_column(String(320))
    message_key: Mapped[str] = mapped_column(String(KEY_LENGTH))
    dest_id: Mapped[str | None] = mapped_column(String(KEY_LENGTH))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatMessageIndex(TenantScoped, Base):
    __tablename__ = "chat_message_index"
    __table_args__ = (
        UniqueConstraint("job_id", "source_id", name="uq_chat_message_index_job_id_source_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True
    )
    source_id: Mapped[str] = mapped_column(String(KEY_LENGTH))
    dest_id: Mapped[str] = mapped_column(String(KEY_LENGTH))
    dest_path: Mapped[str] = mapped_column(String(2048))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
