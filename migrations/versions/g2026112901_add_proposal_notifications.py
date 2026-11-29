"""add proposal_notifications table for per-recipient delivery tracking

Revision ID: g2026112901
Revises: f2026112703
Create Date: 2026-11-29 08:36:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "g2026112901"
down_revision: str | None = "f2026112703"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "proposal_notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("draft_id", sa.Integer(), nullable=False),
        sa.Column("recipient_user_id", sa.Integer(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("telegram_message_id", sa.Integer(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["draft_id"],
            ["proposal_drafts.id"],
            name=op.f("fk_proposal_notifications_draft_id_proposal_drafts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"],
            ["telegram_users.id"],
            name=op.f("fk_proposal_notifications_recipient_user_id_telegram_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "draft_id",
            "recipient_user_id",
            name="uq_proposal_notification_draft_recipient",
        ),
    )
    op.create_index(
        op.f("ix_proposal_notifications_draft_id"),
        "proposal_notifications",
        ["draft_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_proposal_notifications_recipient_user_id"),
        "proposal_notifications",
        ["recipient_user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_proposal_notifications_chat_id"),
        "proposal_notifications",
        ["chat_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_proposal_notifications_chat_id"),
        table_name="proposal_notifications",
    )
    op.drop_index(
        op.f("ix_proposal_notifications_recipient_user_id"),
        table_name="proposal_notifications",
    )
    op.drop_index(
        op.f("ix_proposal_notifications_draft_id"),
        table_name="proposal_notifications",
    )
    op.drop_table("proposal_notifications")
