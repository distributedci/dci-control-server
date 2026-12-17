# Distributed CI control server

![](https://img.shields.io/badge/license-Apache2.0-blue.svg?style=flat) ![](https://img.shields.io/badge/python-2.7,3.5-green.svg?style=flat)

This repository is used for the development of the API of Distributed CI. It contains the source code, tests, development and building scripts.

## Getting started

If you are using the development environment provided [here](https://github.com/redhat-cip/dci-dev-env) you can directly start at step 5.

To run the api in development mode follow those steps:

1.  clone the repository: <http://softwarefactory-project.io/r/dci-control-server>
2.  ensure that a postgresql database is running and accessible on the URI defined in the `src/settings.py` (if no database is running see [database installation]())
3.  install the python requirements: `pip install -r requirements.txt`
4.  run the dev server: `./bin/dci-runtestserver`
5.  provision the database: `python bin/dci-dbprovisioning` (BEWARE: it will erase the previous db)

## Database installation

Assuming that we are running on a fedora based distribution here are the steps for installing the database which will be used by the API and its tests.

install and configure PostgreSQL:

```sourceCode
$ yum install postgresql-server postgresql-contrib
$ postgresql-setup initdb
```

Allow local account with password:

```sourceCode
$ editor /var/lib/pgsql/data/pg_hba.conf
```

Add the following line on the top of the file:

```sourceCode
host    all             all             127.0.0.1/32            md5
```

Restart PostgreSQL with the new settings:

```sourceCode
$ systemctl restart postgresql.service
```

Connect with the postgres user:

```sourceCode
$ sudo su - postgres
$ createuser -P dci
Enter password for new role:
Enter it again:

$ createdb dci_control_server -O dci
```

## REST interface

The REST API is available for any type of objects. You can browse the database on <http://127.0.0.1:5000/>.

See [API doc](docs/API.md) for details.

## Deploying event streaming and GitHub webhooks

Before the organization/ETag upgrade, pause traffic to the legacy GitHub registry
endpoints and webhook deliveries, then verify that `github_repositories` is
physically empty, including archived rows. Keep legacy traffic paused throughout
the migration and until the updated API is serving the GitHub endpoints.

Apply the database migrations with `python3 bin/dci-dbsync` before deploying
the updated API. Then run `python3 bin/dci-rabbitmq-init` to declare `dci.workers`,
`dci.events` and the worker queue bindings before switching producers and external
consumers (including analytics) to `dci.workers`. Both application entrypoints
log a warning and continue starting the API if RabbitMQ initialization fails.
Running `dci-rabbitmq-init` directly still returns a nonzero exit code on failure.
Removal of the old `dci.exchange` is a separate operation, after its users have
switched.

Register GitHub repositories or organizations and their secrets through
`/api/v1/github/webhooks/repositories` or `/api/v1/github/webhooks/organizations`,
grant the required event patterns through
`/api/v1/event_permissions`, then configure GitHub to send JSON webhooks to
`/api/v1/github/webhooks`. Existing event patterns must match the current routing
keys: `dci.topic.<topic-name>.component.created` and
`github.<owner>.<repository>.<event>`. Organization events without a repository
use `github.<organization>.<event>`. A permission `github.<organization>.#` covers
both, and an organization registration does not require individual repository
registrations.

Component routing keys use the topic name unchanged, including its case and
dots, for example `dci.topic.RHEL-8.0.component.created`. Update permissions that
use topic UUIDs or the previous prefix. Use `dci.topic.RHEL-8.0.component.*` for
one topic, or `dci.topic.#.component.created` for all component creations. Topic
renames change subsequent routing keys. Keys exceeding 255 UTF-8 bytes are
logged and skipped; component creation and worker notifications still succeed.
Permissions follow the topic name, not its UUID: reusing a name for another
topic also grants access to that topic's matching events. Coordinate permission
updates with topic renames and name reuse.

Apply migration `c4e8f1a29d60` before deploying the organization/ETag API update.
The repository registry must be empty: numeric GitHub IDs cannot be converted
locally to names. The migration and its downgrade refuse a populated registry.
Register an organization with `name` and `secret`, or a repository with `name`,
`organization_name` (its owner) and `secret`. Names match `organization.login` or
`repository.full_name` from GitHub, including their case.
Both GitHub registries now return `etag` in JSON and `ETag` on POST, individual GET
and PUT. Adapt repository PUT/DELETE clients to send `If-Match`; missing headers
return `412`, stale versions return `409`. GitHub deliveries continue to use HMAC,
with required `X-GitHub-Hook-Installation-Target-Type` and
`X-GitHub-Hook-Installation-Target-ID` headers. The type selects the registry,
the ID is checked against the payload, and the secret is selected by name.
For an organization webhook containing a repository, its owner must match
`organization.login`, including case; inconsistent metadata returns `400`.

For a GitHub rename or transfer, create replacement registrations in the
`inactive` state, install the new event permissions and confirm the bindings
are loaded before activating the replacements with their current ETags.
Confirm the bindings in RabbitMQ or reconnect the affected streams after saving
the permissions. Then archive the old registrations with their current ETags.
A repository rename within an organization does not require replacing its
organization registration: prepare its new bindings before the rename while
the organization webhook remains active. Failed deliveries must be redelivered
manually from GitHub. See the [GitHub webhook documentation](docs/API.md#github-webhooks)
for the recovery procedure.

Before rolling back migration `c4e8f1a29d60`, stop registry writes and webhook
deliveries, and securely back up both registries, including their secrets.
The repository registry must be physically empty; archiving entries is not
sufficient. The downgrade also drops all organization registrations. Plan any
physical cleanup and restoration explicitly, or restore a compatible database
backup as described in the webhook documentation.

See the [NDJSON stream documentation](docs/API.md#event-stream) for the
authenticated `/api/v1/events` endpoint, examples using `curl -N`, permission
refresh behavior and delivery semantics.

## License

Apache 2.0

## Author Information

Distributed-CI Team <distributed-ci@redhat.com>
