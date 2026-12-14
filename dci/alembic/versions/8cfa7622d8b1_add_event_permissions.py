# Copyright (C) Red Hat, Inc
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

"""Add event permissions.

Revision ID: 8cfa7622d8b1
Revises: c53f0d9a7612
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from dci.common import time, utils

revision = "8cfa7622d8b1"
down_revision = "c53f0d9a7612"
branch_labels = None
depends_on = None


def upgrade():
    states = pg.ENUM("active", "inactive", "archived", name="states", create_type=False)
    op.create_table(
        "event_permissions",
        sa.Column(
            "id", pg.UUID(as_uuid=True), primary_key=True, default=utils.gen_uuid
        ),
        sa.Column(
            "remoteci_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("remotecis.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event", sa.String(255), nullable=False),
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
    )
    op.create_index(
        "event_permissions_remoteci_id_event_key",
        "event_permissions",
        ["remoteci_id", "event"],
        unique=True,
        postgresql_where=sa.text("state != 'archived'"),
    )


def downgrade():
    op.drop_table("event_permissions")
