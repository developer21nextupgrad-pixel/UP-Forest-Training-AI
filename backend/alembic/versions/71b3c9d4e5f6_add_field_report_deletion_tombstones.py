"""add field report deletion tombstones

Revision ID: 71b3c9d4e5f6
Revises: c6e8f91a2d43
"""

from typing import Sequence, Union

import sqlalchemy as sa

from app.db.migration_compat import (
    create_index_if_compatible,
    create_table_if_compatible,
    refuse_unsafe_downgrade,
)


revision: str = "71b3c9d4e5f6"
down_revision: Union[str, Sequence[str], None] = "c6e8f91a2d43"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_table_if_compatible(
        "field_report_deletion_tombstones",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("officer_id", sa.Uuid(), nullable=False),
        sa.Column("report_type", sa.String(length=30), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("client_operation_id", sa.String(length=100), nullable=True),
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["officer_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "officer_id",
            "report_type",
            "client_operation_id",
            name="uq_field_report_deletion_operation",
        ),
    )
    create_index_if_compatible(
        "ix_field_report_deletion_tombstones_officer_id",
        "field_report_deletion_tombstones",
        ["officer_id"],
    )
    create_index_if_compatible(
        "ix_field_report_deletion_tombstones_report_type",
        "field_report_deletion_tombstones",
        ["report_type"],
    )
    create_index_if_compatible(
        "ix_field_report_deletion_tombstones_report_id",
        "field_report_deletion_tombstones",
        ["report_id"],
    )


def downgrade() -> None:
    refuse_unsafe_downgrade(revision)
