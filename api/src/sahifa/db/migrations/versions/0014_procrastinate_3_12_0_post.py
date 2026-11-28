"""Procrastinate 3.12.0, second half: drop what only 3.11.0 called.

The two "post" scripts of Procrastinate 3.12.0, applied as released
(`0014_procrastinate_3_12_0_post_*.sql` next to this file), one release after migration 0013
brought the "pre" scripts, so that no api or worker of 3.11.0 is left to call what they drop:

1. `procrastinate_defer_jobs_v1`, its type `procrastinate_job_to_defer_v1` and
   `procrastinate_defer_periodic_job_v2`.
2. The index on (id, lock), which `procrastinate_jobs_todo_doing_lock_idx_v1` replaced. It is
   dropped concurrently, hence outside a transaction, and first, as 0013 builds its index.

Every statement is `IF EXISTS`, so migrating again after an interruption completes. With this
the schema is the one Procrastinate 3.12.0 installs.

The downgrade puts the three objects and the index back as migrations 0004 and 0013 left
them: the type, the function and the index of 3.10.0, and the `defer_periodic_job_v2` that
0013's first script installed.

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-28
"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

VERSIONS = Path(__file__).parent
DROP_OLD_DEFER_SQL = VERSIONS / "0014_procrastinate_3_12_0_post_01.sql"
DROP_INDEX_SQL = VERSIONS / "0014_procrastinate_3_12_0_post_02.sql"
SCHEMA_3_10_SQL = VERSIONS / "0004_procrastinate_3_10_0.sql"
PRE_3_12_SQL = VERSIONS / "0013_procrastinate_3_12_0_pre_01.sql"

FUNCTION_END = "\n$$;"


def statement(script: Path) -> str:
    """The one statement of a script, without its comments: it must run on its own."""
    lines = script.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.startswith("--")).strip()


def section(script: Path, head: str, end: str) -> str:
    """The statement of a released script that starts with `head`, up to and with `end`."""
    text = script.read_text(encoding="utf-8")
    start = text.index(head)
    return text[start : text.index(end, start) + len(end)]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(statement(DROP_INDEX_SQL)))
    op.execute(sa.text(DROP_OLD_DEFER_SQL.read_text(encoding="utf-8")))


def downgrade() -> None:
    op.execute(sa.text(section(SCHEMA_3_10_SQL, "CREATE TYPE procrastinate_job_to_defer_v1 AS (", "\n);")))
    op.execute(
        sa.text(section(SCHEMA_3_10_SQL, "CREATE FUNCTION procrastinate_defer_jobs_v1(", FUNCTION_END))
    )
    op.execute(
        sa.text(
            section(
                PRE_3_12_SQL, "CREATE OR REPLACE FUNCTION procrastinate_defer_periodic_job_v2(", FUNCTION_END
            )
        )
    )
    op.execute(sa.text(section(SCHEMA_3_10_SQL, "CREATE INDEX procrastinate_jobs_id_lock_idx_v1 ON", ";")))
