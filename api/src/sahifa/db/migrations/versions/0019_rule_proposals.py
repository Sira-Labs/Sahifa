"""Rule proposals from a table's profile (spec 040, sprint 9 story S9-2).

- `rule_proposals`: one row per rule the LLM proposed for a table: the reasoning behind the
  proposed check it belongs to (the check is a `checks` row with status `proposed` and origin
  `suggested`), the model that proposed it and who asked. Workspace-owned through its asset
  (migration 0008's `sahifa_fill_workspace` trigger), under forced row-level security. Deleted
  with the asset, the check or the workspace.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-19
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

PROPOSALS = "rule_proposals"


def upgrade() -> None:
    op.create_table(
        PROPOSALS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_rule_proposals_workspace_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("assets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "check_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("reasoning", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_rule_proposals_workspace_id", PROPOSALS, ["workspace_id"])
    op.create_index("ix_rule_proposals_asset_created", PROPOSALS, ["asset_id", sa.text("created_at DESC")])
    op.execute(
        f"CREATE TRIGGER trg_{PROPOSALS}_workspace BEFORE INSERT ON {PROPOSALS} "
        "FOR EACH ROW EXECUTE FUNCTION sahifa_fill_workspace('assets', 'asset_id')"
    )
    op.execute(f"ALTER TABLE {PROPOSALS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {PROPOSALS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {PROPOSALS} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )


def downgrade() -> None:
    op.drop_table(PROPOSALS)
