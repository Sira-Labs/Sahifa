"""API tokens for reading a workspace's reports without a browser session (spec 046).

- `api_tokens`: one row per token an admin created for a workspace: its name, the first 12
  characters (for lists), the SHA-256 of the token (never the token), who created it, when it
  was last used and when it was revoked. Under forced row-level security; the API sets the
  workspace. Deleted with its workspace.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-20
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

TOKENS = "api_tokens"


def upgrade() -> None:
    op.create_table(
        TOKENS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_api_tokens_workspace_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_api_tokens_workspace_id", TOKENS, ["workspace_id"])
    op.create_index("ix_api_tokens_workspace_created", TOKENS, ["workspace_id", sa.text("created_at DESC")])
    op.execute(f"ALTER TABLE {TOKENS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TOKENS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {TOKENS} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )


def downgrade() -> None:
    op.drop_table(TOKENS)
