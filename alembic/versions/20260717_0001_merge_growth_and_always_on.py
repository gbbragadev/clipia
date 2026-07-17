"""merge growth and always-on migration branches

Revision ID: 20260717_0001
Revises: 20260716_0002, fa0b1c2d3e4f
Create Date: 2026-07-17
"""

from collections.abc import Sequence

revision: str = "20260717_0001"
down_revision: tuple[str, str] = ("20260716_0002", "fa0b1c2d3e4f")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join both already-applied branches without changing the schema."""


def downgrade() -> None:
    """Split the graph back into its two parent heads without schema changes."""
