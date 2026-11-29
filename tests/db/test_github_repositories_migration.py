# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime
import importlib
from io import StringIO
from unittest import mock
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

migration = importlib.import_module(
    "dci.alembic.versions.b0d72f6a39c4_add_github_repositories"
)


def test_github_repositories_migration_sql():
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    assert migration.down_revision == "8cfa7622d8b1"
    with mock.patch.object(migration, "op", Operations(context)):
        migration.upgrade()
        migration.downgrade()
    sql = output.getvalue()
    assert "CREATE TABLE github_repositories" in sql
    assert "repository_id BIGINT NOT NULL" in sql
    assert "secret TEXT NOT NULL" in sql
    assert "repository_id > 0" in sql
    assert "length(secret) > 0" in sql
    assert "CREATE UNIQUE INDEX" in sql
    assert "WHERE state != 'archived'" in sql
    assert "DROP TABLE github_repositories" in sql
    assert "CREATE TYPE" not in sql
    assert "DROP TYPE" not in sql


def test_github_repositories_migration_roundtrip_and_constraints(engine):
    schema = f"test_github_repositories_{uuid4().hex}"
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
            with mock.patch.object(
                migration, "op", Operations(MigrationContext.configure(connection))
            ):
                migration.upgrade()
                inspector = sa.inspect(connection)
                assert {
                    column["name"]
                    for column in inspector.get_columns(
                        "github_repositories", schema=schema
                    )
                } == {
                    "id",
                    "repository_id",
                    "secret",
                    "state",
                    "created_at",
                    "updated_at",
                }
                indexes = inspector.get_indexes("github_repositories", schema=schema)
                assert len(indexes) == 1
                assert indexes[0]["unique"]
                assert indexes[0]["column_names"] == ["repository_id"]
                assert "archived" in str(
                    indexes[0]["dialect_options"]["postgresql_where"]
                )
                table = sa.Table(
                    "github_repositories", sa.MetaData(), autoload_with=connection
                )

                def insert(**values):
                    row = {
                        "id": uuid4(),
                        "repository_id": 12345,
                        "secret": "webhook secret",
                        "state": "active",
                        "created_at": datetime(2026, 12, 2),
                        "updated_at": datetime(2026, 12, 2),
                        **values,
                    }
                    connection.execute(table.insert().values(**row))

                insert()
                for values in ({}, {"state": "inactive"}):
                    with pytest.raises(
                        sa.exc.IntegrityError
                    ), connection.begin_nested():
                        insert(**values)
                connection.execute(table.update().values(state="archived"))
                insert()
                for values in (
                    {"repository_id": 0},
                    {"repository_id": -1},
                    {"repository_id": 999, "secret": ""},
                ):
                    with pytest.raises(
                        sa.exc.IntegrityError
                    ), connection.begin_nested():
                        insert(**values)
                migration.downgrade()
            assert not sa.inspect(connection).has_table(
                "github_repositories", schema=schema
            )
            assert "states" in {
                enum["name"]
                for enum in sa.inspect(connection).get_enums(schema="public")
            }
        finally:
            transaction.rollback()
