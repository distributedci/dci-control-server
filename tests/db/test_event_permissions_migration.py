# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

import importlib
from io import StringIO
from unittest import mock
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa

migration = importlib.import_module(
    "dci.alembic.versions.8cfa7622d8b1_add_event_permissions"
)


def test_event_permissions_migration_sql():
    assert migration.down_revision == "c53f0d9a7612"
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with mock.patch.object(migration, "op", Operations(context)):
        migration.upgrade()
        migration.downgrade()
    sql = output.getvalue()
    assert "CREATE TABLE event_permissions" in sql
    assert "FOREIGN KEY(remoteci_id) REFERENCES remotecis (id) ON DELETE CASCADE" in sql
    assert "CREATE UNIQUE INDEX" in sql
    assert "WHERE state != 'archived'" in sql
    assert "DROP TABLE event_permissions" in sql
    assert "CREATE TYPE" not in sql
    assert "DROP TYPE" not in sql


def test_event_permissions_migration_roundtrip(engine):
    schema = f"test_event_permissions_{uuid4().hex}"
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
            connection.exec_driver_sql("CREATE TABLE remotecis (id UUID PRIMARY KEY)")
            with mock.patch.object(
                migration, "op", Operations(MigrationContext.configure(connection))
            ):
                migration.upgrade()
                inspector = sa.inspect(connection)
                assert {
                    c["name"]
                    for c in inspector.get_columns("event_permissions", schema=schema)
                } == {"id", "remoteci_id", "event", "created_at", "updated_at", "state"}
                indexes = inspector.get_indexes("event_permissions", schema=schema)
                assert len(indexes) == 1
                assert indexes[0]["unique"]
                assert indexes[0]["column_names"] == ["remoteci_id", "event"]
                assert "archived" in str(
                    indexes[0]["dialect_options"]["postgresql_where"]
                )
                assert (
                    inspector.get_foreign_keys("event_permissions", schema=schema)[0][
                        "options"
                    ]["ondelete"]
                    == "CASCADE"
                )
                migration.downgrade()
            assert not sa.inspect(connection).has_table(
                "event_permissions", schema=schema
            )
            assert "states" in {
                e["name"] for e in sa.inspect(connection).get_enums(schema="public")
            }
        finally:
            transaction.rollback()
