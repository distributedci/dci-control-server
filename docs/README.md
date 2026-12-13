
# Generate API.md from API.json

To generate the API.md documentation we use [docgen](https://github.com/thedevsaddam/docgen) tool made by [thedevsaddam](https://github.com/thedevsaddam)

## Redis isolation during tests

Tests that use Redis require an explicit `DCI_TEST_REDIS_URL` pointing to a
dedicated test server or logical database. `tests.settings` uses this URL as-is;
it does not derive a test URL from `DCI_REDIS_URL`. Without `DCI_TEST_REDIS_URL`,
the test Redis configuration is `None` and authentication tracking is disabled.

The development environment runs `dci-sync-redis-auth` alongside the API. If
tests write their authentication records to its Redis database, the daemon can
update SQL rows while test fixtures delete them, causing PostgreSQL deadlocks.
The test Redis database must be reserved for tests, with no external sync daemon
reading it. Redis authentication tests still exercise tracking and synchronization
directly against this isolated database.

For example, in the development tox container:

```sh
DCI_TEST_REDIS_URL=redis://redis:6379/15 \
  tox -e py312 -- tests/api/v1/test_files.py tests/auth/test_redis_tracking.py
```

## Event transport integration tests

The RabbitMQ integration tests use a dedicated, temporary exchange and require
an existing test broker. Enable them with `DCI_TEST_AMQP_URL`:

```sh
DCI_SETTINGS_MODULE=tests.settings TZ=UTC \
DCI_TEST_AMQP_URL='amqp://guest:guest@localhost:5672//' \
  .tox/py312/bin/python -m pytest -q tests/test_rabbitmq_events.py
```

Without this variable these two tests are skipped. The broker-memory tests in
`tests/test_dci_kombu.py` and the SQLite HTTP tests do not require RabbitMQ or
PostgreSQL. PostgreSQL integration tests use the database configured for the
test suite and reset its data, as described by the test fixtures.
