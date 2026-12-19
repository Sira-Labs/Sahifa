"""The LLM gateway's budget per workspace and its ledger of requests (spec 039).

- `llm_budgets`: one row per workspace with the monthly token budget an admin set (`0` without a
  row means the gateway sends nothing). Deleted with its workspace and under row-level security.
- `llm_requests`: one row per request the gateway sent: who asked, the purpose, the model, the
  tokens the endpoint reported and, for a failure, one sentence. No prompt, answer or key. Deleted
  with its workspace and under row-level security.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-19
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

BUDGETS = "llm_budgets"
REQUESTS = "llm_requests"


def upgrade() -> None:
    op.create_table(
        BUDGETS,
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_llm_budgets_workspace_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("monthly_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.CheckConstraint("monthly_tokens >= 0", name="ck_llm_budgets_monthly_tokens"),
    )
    op.execute(f"ALTER TABLE {BUDGETS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {BUDGETS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {BUDGETS} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )

    op.create_table(
        REQUESTS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_llm_requests_workspace_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("purpose", sa.String(40), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("tokens_in", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("tokens_out", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('ok', 'error')", name="ck_llm_requests_status"),
        sa.CheckConstraint("tokens_in >= 0 AND tokens_out >= 0", name="ck_llm_requests_tokens"),
    )
    op.create_index("ix_llm_requests_workspace_id", REQUESTS, ["workspace_id"])
    op.create_index(
        "ix_llm_requests_workspace_created", REQUESTS, ["workspace_id", sa.text("created_at DESC")]
    )
    op.create_index(
        "ix_llm_requests_workspace_status_created", REQUESTS, ["workspace_id", "status", "created_at"]
    )
    op.execute(f"ALTER TABLE {REQUESTS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {REQUESTS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {REQUESTS} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )


def downgrade() -> None:
    op.drop_table(REQUESTS)
    op.drop_table(BUDGETS)
