# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

"""Add GitHub organizations, registry names and ETags.

Revision ID: c4e8f1a29d60
Revises: b0d72f6a39c4
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from dci.common import time, utils

revision = "c4e8f1a29d60"
down_revision = "b0d72f6a39c4"
branch_labels = None
depends_on = None


def _require_empty_repositories():
    # Numeric GitHub IDs cannot be converted to names (or back) locally.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM github_repositories) THEN
            RAISE EXCEPTION 'GitHub repository registry must be empty to change its identity columns';
        END IF;
        END; $$""")


def upgrade():
    _require_empty_repositories()
    states = pg.ENUM("active", "inactive", "archived", name="states", create_type=False)
    op.create_table(
        "github_organizations",
        sa.Column(
            "id", pg.UUID(as_uuid=True), primary_key=True, default=utils.gen_uuid
        ),
        sa.Column("name", sa.String(255), nullable=False),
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
        sa.Column(
            "etag",
            sa.String(40),
            nullable=False,
            default=utils.gen_etag,
            onupdate=utils.gen_etag,
        ),
        sa.CheckConstraint(
            "length(name) > 0", name="github_organizations_nonempty_name"
        ),
        sa.CheckConstraint(
            "length(secret) > 0", name="github_organizations_nonempty_secret"
        ),
    )
    op.create_index(
        "github_organizations_name_key",
        "github_organizations",
        ["name"],
        unique=True,
        postgresql_where=sa.text("state != 'archived'"),
    )
    op.drop_index(
        "github_repositories_repository_id_key", table_name="github_repositories"
    )
    op.drop_constraint(
        "github_repositories_positive_id", "github_repositories", type_="check"
    )
    op.drop_column("github_repositories", "repository_id")
    op.add_column(
        "github_repositories", sa.Column("name", sa.String(255), nullable=False)
    )
    op.add_column(
        "github_repositories",
        sa.Column("organization_name", sa.String(255), nullable=False),
    )
    op.add_column(
        "github_repositories", sa.Column("etag", sa.String(40), nullable=False)
    )
    op.create_check_constraint(
        "github_repositories_nonempty_name", "github_repositories", "length(name) > 0"
    )
    op.create_check_constraint(
        "github_repositories_nonempty_organization_name",
        "github_repositories",
        "length(organization_name) > 0",
    )
    op.create_index(
        "github_repositories_organization_name_name_key",
        "github_repositories",
        ["organization_name", "name"],
        unique=True,
        postgresql_where=sa.text("state != 'archived'"),
    )


def downgrade():
    _require_empty_repositories()
    op.drop_table("github_organizations")
    op.drop_column("github_repositories", "etag")
    op.drop_index(
        "github_repositories_organization_name_name_key",
        table_name="github_repositories",
    )
    op.drop_constraint(
        "github_repositories_nonempty_name", "github_repositories", type_="check"
    )
    op.drop_constraint(
        "github_repositories_nonempty_organization_name",
        "github_repositories",
        type_="check",
    )
    op.drop_column("github_repositories", "name")
    op.drop_column("github_repositories", "organization_name")
    op.add_column(
        "github_repositories",
        sa.Column("repository_id", sa.BigInteger(), nullable=False),
    )
    op.create_check_constraint(
        "github_repositories_positive_id", "github_repositories", "repository_id > 0"
    )
    op.create_index(
        "github_repositories_repository_id_key",
        "github_repositories",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("state != 'archived'"),
    )
