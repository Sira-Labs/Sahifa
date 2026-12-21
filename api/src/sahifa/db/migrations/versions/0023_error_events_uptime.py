"""Error events and the uptime state (spec 052).

- `error_events`: one row per cause of an error (API or job), instance-wide and NOT under
  row-level security: it stores no workspace's data. `fingerprint` is unique.
- `uptime_state`: the health probe's streak and alert state, one row with id 1.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

ERRORS = "error_events"
UPTIME = "uptime_state"


def upgrade() -> None:
    op.create_table(
        ERRORS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("error_type", sa.Text(), nullable=False),
        sa.Column("task", sa.Text(), nullable=True),
        sa.Column("location", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("frames", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=True),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("commit", sa.Text(), nullable=True),
        sa.Column("fingerprint", sa.Text(), nullable=False, unique=True),
        sa.Column("count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("source IN ('api', 'job')", name="ck_error_events_source"),
    )
    op.create_index("ix_error_events_last_seen", ERRORS, [sa.text("last_seen_at DESC")])

    op.create_table(
        UPTIME,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("consecutive_failures", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("down_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("down_owed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("alert_failures", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table(UPTIME)
    op.drop_table(ERRORS)
