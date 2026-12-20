"""Column lineage edges per connection (spec 044, sprint 11 story S11-1).

- `lineage_edges`: one row per column whose value comes from another column: the source the
  edge was read from (`view` SQL read by a scan, `dbt` model SQL, `openlineage` event), the
  downstream column of a view or model and the upstream column it derives from, with the SQL
  projection when it computes the value. The workspace is filled from the connection by
  migration 0008's `sahifa_fill_workspace` trigger, under forced row-level security. Deleted
  with the connection (and its workspace); `scan_id` is set null when the scan is deleted.
  Unique per connection, source and both ends of the edge; indexed for the connection.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-20
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

EDGES = "lineage_edges"


def upgrade() -> None:
    op.create_table(
        EDGES,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_lineage_edges_workspace_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "connection_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("downstream_namespace", sa.Text(), server_default="", nullable=False),
        sa.Column("downstream_asset", sa.Text(), nullable=False),
        sa.Column("downstream_column", sa.Text(), nullable=False),
        sa.Column("upstream_namespace", sa.Text(), server_default="", nullable=False),
        sa.Column("upstream_asset", sa.Text(), nullable=False),
        sa.Column("upstream_column", sa.Text(), nullable=False),
        sa.Column("expression", sa.Text(), nullable=True),
        sa.Column(
            "scan_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scans.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("source IN ('view', 'dbt', 'openlineage')", name="ck_lineage_edges_source"),
        sa.UniqueConstraint(
            "connection_id",
            "source",
            "downstream_namespace",
            "downstream_asset",
            "downstream_column",
            "upstream_namespace",
            "upstream_asset",
            "upstream_column",
            name="uq_lineage_edges_edge",
        ),
    )
    op.create_index("ix_lineage_edges_workspace_id", EDGES, ["workspace_id"])
    op.create_index("ix_lineage_edges_connection_id", EDGES, ["connection_id"])
    op.execute(
        f"CREATE TRIGGER trg_{EDGES}_workspace BEFORE INSERT ON {EDGES} "
        "FOR EACH ROW EXECUTE FUNCTION sahifa_fill_workspace('connections', 'connection_id')"
    )
    op.execute(f"ALTER TABLE {EDGES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {EDGES} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {EDGES} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )


def downgrade() -> None:
    op.drop_table(EDGES)
