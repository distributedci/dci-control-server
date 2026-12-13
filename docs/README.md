
# Generate API.md from API.json

To generate the API.md documentation we use [docgen](https://github.com/thedevsaddam/docgen) tool made by [thedevsaddam](https://github.com/thedevsaddam)

## Redis isolation during tests

`tests.settings` keeps the configured Redis server and connection options, but
selects logical database 15 (14 if the application already uses 15). Set
`DCI_TEST_REDIS_URL` to use another test Redis server or database.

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
