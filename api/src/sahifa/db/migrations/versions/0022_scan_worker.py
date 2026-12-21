"""The worker and node that ran a scan (spec 050).

- `scans.worker`: nullable text, the identity written when a process claims a `queued` scan
  (`<commit>@<node>` for a worker, `api@<node>` in inline mode).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

SCANS = "scans"
WORKER = "worker"


def upgrade() -> None:
    op.add_column(SCANS, sa.Column(WORKER, sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column(SCANS, WORKER)
