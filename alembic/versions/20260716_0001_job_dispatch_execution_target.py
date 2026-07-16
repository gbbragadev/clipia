"""add immutable execution target to job dispatches

Revision ID: 20260716_0001
Revises: d7e8f9a0b1c2
Create Date: 2026-07-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260716_0001"
down_revision: str | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_dispatches", sa.Column("execution_target", sa.String(length=20), nullable=True))
    op.add_column("job_dispatches", sa.Column("route_decided_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_job_dispatch_execution_target",
        "job_dispatches",
        "execution_target IS NULL OR execution_target IN ('desktop', 'notebook')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_job_dispatch_execution_target", "job_dispatches", type_="check")
    op.drop_column("job_dispatches", "route_decided_at")
    op.drop_column("job_dispatches", "execution_target")
