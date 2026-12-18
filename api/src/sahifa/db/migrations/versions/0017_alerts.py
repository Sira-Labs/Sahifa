"""Alert channels and the alert outbox (spec 035).

- `alert_channels`: where a workspace's alerts go (an email address or a webhook URL), with
  the name of the environment variable that signs a webhook (`SAHIFA_ALERT_*`), never the secret.
  One row per workspace, kind and target. Deleted with its workspace and under row-level security.
- `alert_deliveries`: one row per alert, channel and change, written in the scan's transaction
  (an outbox). `dedupe_key` names the change; the unique constraint on (channel, dedupe_key) keeps
  a scan from alerting twice. The workspace is filled from the scan by trigger. Deleted with its
  channel and scan, and under row-level security.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

CHANNELS = "alert_channels"
DELIVERIES = "alert_deliveries"


def upgrade() -> None:
    op.create_table(
        CHANNELS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_alert_channels_workspace_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("secret_ref", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.CheckConstraint("kind IN ('email', 'webhook')", name="ck_alert_channels_kind"),
        sa.UniqueConstraint("workspace_id", "kind", "target", name="uq_alert_channels_workspace_kind_target"),
    )
    op.create_index("ix_alert_channels_workspace_id", CHANNELS, ["workspace_id"])
    op.execute(f"ALTER TABLE {CHANNELS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {CHANNELS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {CHANNELS} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )

    op.create_table(
        DELIVERIES,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", name="fk_alert_deliveries_workspace_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "channel_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("alert_channels.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "scan_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scans.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "finding_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("findings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("event", sa.String(30), nullable=False),
        sa.Column("dedupe_key", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(20), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "event IN ('finding_opened', 'finding_reopened', 'score_drop')",
            name="ck_alert_deliveries_event",
        ),
        sa.CheckConstraint("status IN ('pending', 'sent', 'failed')", name="ck_alert_deliveries_status"),
        sa.UniqueConstraint("channel_id", "dedupe_key", name="uq_alert_deliveries_channel_dedupe"),
    )
    op.create_index("ix_alert_deliveries_workspace_id", DELIVERIES, ["workspace_id"])
    op.create_index("ix_alert_deliveries_scan_id", DELIVERIES, ["scan_id"])
    op.create_index("ix_alert_deliveries_pending", DELIVERIES, ["status", "last_attempt_at"])
    op.create_index(
        "ix_alert_deliveries_workspace_created", DELIVERIES, ["workspace_id", sa.text("created_at DESC")]
    )
    op.execute(
        f"CREATE TRIGGER trg_{DELIVERIES}_workspace BEFORE INSERT ON {DELIVERIES} "
        "FOR EACH ROW EXECUTE FUNCTION sahifa_fill_workspace('scans', 'scan_id')"
    )
    op.execute(f"ALTER TABLE {DELIVERIES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {DELIVERIES} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY workspace_isolation ON {DELIVERIES} "
        "USING (sahifa_visible(workspace_id)) WITH CHECK (sahifa_visible(workspace_id))"
    )


def downgrade() -> None:
    op.drop_table(DELIVERIES)
    op.drop_table(CHANNELS)
