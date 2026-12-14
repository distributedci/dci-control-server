# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

"""Add GitHub webhook repositories.

Revision ID: b0d72f6a39c4
Revises: 8cfa7622d8b1
"""

from uuid import uuid4

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from dci.common import time

revision = "b0d72f6a39c4"
down_revision = "8cfa7622d8b1"
branch_labels = None
depends_on = None


def upgrade():
    states = pg.ENUM("active", "inactive", "archived", name="states", create_type=False)
    op.create_table(
        "github_repositories",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, default=uuid4),
        sa.Column("repository_id", sa.BigInteger(), nullable=False),
        sa.Column("secret", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), default=time.get_utc_now, nullable=False
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            default=time.get_utc_now,
            onupdate=time.get_utc_now,
            nullable=False,
        ),
        sa.Column("state", states, default="active", nullable=False),
        sa.CheckConstraint("repository_id > 0", name="github_repositories_positive_id"),
        sa.CheckConstraint(
            "length(secret) > 0", name="github_repositories_nonempty_secret"
        ),
    )
    op.create_index(
        "github_repositories_repository_id_key",
        "github_repositories",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("state != 'archived'"),
    )


def downgrade():
    op.drop_table("github_repositories")
