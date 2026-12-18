# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime
import importlib
from io import StringIO
from unittest import mock
from uuid import uuid4

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

migration = importlib.import_module(
    "dci.alembic.versions.c4e8f1a29d60_add_github_organizations_and_etags"
)
previous_migration = importlib.import_module(
    "dci.alembic.versions.b0d72f6a39c4_add_github_repositories"
)


def test_github_organizations_migration_history_and_sql():
    script = ScriptDirectory.from_config(Config("dci/alembic/alembic.ini"))
    assert script.get_heads() == [migration.revision]
    assert migration.down_revision == previous_migration.revision
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with mock.patch.object(migration, "op", Operations(context)):
        migration.upgrade()
        migration.downgrade()
    sql = output.getvalue()
    assert "CREATE TABLE github_organizations" in sql
    assert "name VARCHAR(255) NOT NULL" in sql
    assert "secret TEXT NOT NULL" in sql
    assert "etag VARCHAR(40) NOT NULL" in sql
    assert "length(name) > 0" in sql
    assert "length(organization_name) > 0" in sql
    assert "length(secret) > 0" in sql
    assert "CREATE UNIQUE INDEX github_organizations_name_key" in sql
    assert "CREATE UNIQUE INDEX github_repositories_organization_name_name_key" in sql
    assert "WHERE state != 'archived'" in sql
    assert "ALTER TABLE github_repositories DROP COLUMN repository_id" in sql
    assert "ALTER TABLE github_repositories ADD COLUMN organization_name" in sql
    assert "DROP TABLE github_organizations" in sql
    assert "ALTER TABLE github_repositories DROP COLUMN etag" in sql
    assert "DROP TABLE github_repositories" not in sql
    assert "CREATE TYPE" not in sql
    assert "DROP TYPE" not in sql
    assert "md5(" not in sql
    assert sql.count("GitHub repository registry must be empty") == 2
    assert sql.index("registry must be empty") < sql.index("CREATE TABLE")


@pytest.fixture
def migration_connection(engine):
    schema = f"test_github_organizations_{uuid4().hex}"
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
            with mock.patch.object(
                previous_migration,
                "op",
                Operations(MigrationContext.configure(connection)),
            ):
                previous_migration.upgrade()
            yield connection, schema
        finally:
            transaction.rollback()


def migrate(connection, direction):
    with mock.patch.object(
        migration, "op", Operations(MigrationContext.configure(connection))
    ):
        getattr(migration, direction)()


def table(connection, name):
    return sa.Table(name, sa.MetaData(), autoload_with=connection)


def insert(connection, resource, **values):
    row = {
        "id": uuid4(),
        "name": "example",
        "secret": "webhook secret",
        "state": "active",
        "etag": uuid4().hex,
        "created_at": datetime(2026, 12, 16),
        "updated_at": datetime(2026, 12, 16),
        **values,
    }
    connection.execute(resource.insert().values(**row))


def test_github_registry_migration_roundtrip_and_constraints(migration_connection):
    connection, schema = migration_connection
    migrate(connection, "upgrade")
    inspector = sa.inspect(connection)
    organizations = table(connection, "github_organizations")
    repositories = table(connection, "github_repositories")
    common = {"id", "name", "secret", "state", "created_at", "updated_at", "etag"}
    assert set(organizations.columns.keys()) == common
    assert set(repositories.columns.keys()) == common | {"organization_name"}
    for table_name, columns in (
        ("github_organizations", ["name"]),
        ("github_repositories", ["organization_name", "name"]),
    ):
        indexes = inspector.get_indexes(table_name, schema=schema)
        assert len(indexes) == 1
        assert indexes[0]["unique"]
        assert indexes[0]["column_names"] == columns
        assert "archived" in str(indexes[0]["dialect_options"]["postgresql_where"])
        assert not next(
            column
            for column in inspector.get_columns(table_name, schema=schema)
            if column["name"] == "etag"
        )["nullable"]
    insert(connection, organizations)
    insert(connection, repositories, organization_name="distributedci")
    insert(connection, repositories, organization_name="other")
    for resource, identity in (
        (organizations, {}),
        (repositories, {"organization_name": "distributedci"}),
    ):
        for values in ({}, {"state": "inactive"}):
            with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                insert(connection, resource, **identity, **values)
        for values in (
            {"name": ""},
            {"name": "other", "secret": ""},
            {"name": "other", "etag": None},
        ):
            with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                insert(connection, resource, **identity, **values)
        with pytest.raises(sa.exc.DataError), connection.begin_nested():
            insert(connection, resource, **identity, name="n" * 256)
        insert(connection, resource, **identity, state="archived")
        connection.execute(resource.update().values(state="archived"))
        insert(connection, resource, **identity)
    with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
        insert(connection, repositories, organization_name="")
    # Names cannot be converted back to GitHub IDs. Refuse before losing records.
    with pytest.raises(
        sa.exc.DBAPIError, match="registry must be empty"
    ), connection.begin_nested():
        migrate(connection, "downgrade")
    assert sa.inspect(connection).has_table("github_organizations", schema=schema)
    assert (
        connection.execute(
            sa.select(sa.func.count()).select_from(repositories)
        ).scalar()
        > 0
    )
    connection.execute(repositories.delete())
    migrate(connection, "downgrade")
    assert not sa.inspect(connection).has_table("github_organizations", schema=schema)
    repositories = table(connection, "github_repositories")
    assert set(repositories.columns.keys()) == {
        "id",
        "repository_id",
        "secret",
        "state",
        "created_at",
        "updated_at",
    }
    assert "states" in {
        enum["name"] for enum in sa.inspect(connection).get_enums(schema="public")
    }


def test_registry_migration_refuses_unmapped_ids_without_data_loss(
    migration_connection,
):
    connection, schema = migration_connection
    repositories = table(connection, "github_repositories")
    original = {
        "id": uuid4(),
        "repository_id": 12345,
        "secret": "existing webhook secret",
        "state": "active",
        "created_at": datetime(2025, 1, 1),
        "updated_at": datetime(2026, 1, 1),
    }
    connection.execute(repositories.insert().values(**original))
    with pytest.raises(
        sa.exc.DBAPIError, match="registry must be empty"
    ), connection.begin_nested():
        migrate(connection, "upgrade")
    assert (
        dict(connection.execute(sa.select(repositories)).mappings().one()) == original
    )
    assert not sa.inspect(connection).has_table("github_organizations", schema=schema)
