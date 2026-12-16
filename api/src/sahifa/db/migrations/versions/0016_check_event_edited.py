"""Check events: the action `edited` (spec 034).

A person changes a custom check (its condition, example column, dimension, severity or
tolerance); the change gets an `edited` event with the parameters before and after.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-16
"""

from __future__ import annotations

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

NAME = "ck_check_events_action"
BEFORE = (
    "created",
    "regenerated",
    "approve",
    "reject",
    "lock",
    "unlock",
    "retire",
    "restore",
    "imported",
)
AFTER = (*BEFORE, "edited")


def _allowed(actions: tuple[str, ...]) -> str:
    return "action IN (" + ", ".join(f"'{a}'" for a in actions) + ")"


def upgrade() -> None:
    op.drop_constraint(NAME, "check_events", type_="check")
    op.create_check_constraint(NAME, "check_events", _allowed(AFTER))


def downgrade() -> None:
    # The events of edits go with the action that names them. The table is under forced
    # row-level security (migration 0008): without the system setting the delete sees no row.
    op.execute("SELECT set_config('sahifa.system', 'on', true)")
    op.execute("DELETE FROM check_events WHERE action = 'edited'")
    op.drop_constraint(NAME, "check_events", type_="check")
    op.create_check_constraint(NAME, "check_events", _allowed(BEFORE))
