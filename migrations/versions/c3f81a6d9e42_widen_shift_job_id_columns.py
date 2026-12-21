"""widen shifts/jobs_history job_id to match free-typed job_title

Revision ID: c3f81a6d9e42
Revises: 237fad67e7cd
Create Date: 2026-12-01 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3f81a6d9e42"
down_revision: str | None = "237fad67e7cd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "shifts",
        "job_id",
        existing_type=sa.String(length=64),
        type_=sa.String(length=80),
        existing_nullable=False,
    )
    op.alter_column(
        "jobs_history",
        "job_id",
        existing_type=sa.String(length=64),
        type_=sa.String(length=80),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "jobs_history",
        "job_id",
        existing_type=sa.String(length=80),
        type_=sa.String(length=64),
        existing_nullable=False,
    )
    op.alter_column(
        "shifts",
        "job_id",
        existing_type=sa.String(length=80),
        type_=sa.String(length=64),
        existing_nullable=False,
    )
