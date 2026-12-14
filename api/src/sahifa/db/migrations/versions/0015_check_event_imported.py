"""Check events: the action `imported` (spec 033).

An imported data contract creates or changes checks; each gets an `imported` event, next to
the scanner's `created` and `regenerated` and people's lifecycle actions.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-14
"""

from __future__ import annotations

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

NAME = "ck_check_events_action"
BEFORE = ("created", "regenerated", "approve", "reject", "lock", "unlock", "retire", "restore")
AFTER = (*BEFORE, "imported")


def _allowed(actions: tuple[str, ...]) -> str:
    return "action IN (" + ", ".join(f"'{a}'" for a in actions) + ")"


def upgrade() -> None:
    op.drop_constraint(NAME, "check_events", type_="check")
    op.create_check_constraint(NAME, "check_events", _allowed(AFTER))


def downgrade() -> None:
    # The events of imports go with the action that names them. The table is under forced
    # row-level security (migration 0008): without the system setting the delete sees no row.
    op.execute("SELECT set_config('sahifa.system', 'on', true)")
    op.execute("DELETE FROM check_events WHERE action = 'imported'")
    op.drop_constraint(NAME, "check_events", type_="check")
    op.create_check_constraint(NAME, "check_events", _allowed(BEFORE))
