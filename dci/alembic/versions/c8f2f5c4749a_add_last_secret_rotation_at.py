#
# Copyright (C) 2026 Red Hat, Inc
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""add last_secret_rotation_at field

Revision ID: c8f2f5c4749a
Revises: 7114805
Create Date: 2026-05-13 00:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = "c8f2f5c4749a"
down_revision = "7114805"
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column(
        "remotecis", sa.Column("last_secret_rotation_at", sa.DateTime(), nullable=True)
    )
    op.add_column(
        "feeders", sa.Column("last_secret_rotation_at", sa.DateTime(), nullable=True)
    )
    # Backfill from created_at so the initial value reflects account creation.
    op.execute(sa.text("UPDATE remotecis SET last_secret_rotation_at = created_at"))
    op.execute(sa.text("UPDATE feeders SET last_secret_rotation_at = created_at"))
    op.alter_column(
        "remotecis",
        "last_secret_rotation_at",
        existing_type=sa.DateTime(),
        nullable=False,
    )
    op.alter_column(
        "feeders",
        "last_secret_rotation_at",
        existing_type=sa.DateTime(),
        nullable=False,
    )


def downgrade():
    op.drop_column("feeders", "last_secret_rotation_at")
    op.drop_column("remotecis", "last_secret_rotation_at")
