# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

import hashlib
import hmac
import json
import logging
import socket
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

import flask
from freezegun import freeze_time
from amqp.exceptions import MessageNacked
import kombu
from kombu.transport import memory, virtual
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from dci import dci_config, dci_kombu, decorators
from dci.api.v1 import api, events
from dci.common import exceptions as dci_exc
from dci.db import declarative, models2
from dci.identity import Identity

URL = "/api/v1/github/webhooks"
REPOSITORIES = f"{URL}/repositories"
SECRET = "private webhook secret é"
PAYLOAD = {
    "repository": {"id": 12345, "full_name": "distributedci/example"},
    "action": "opened",
    "pull_request": {"number": 7, "title": "A new change é"},
}


def webhook_headers(body, secret=SECRET, event="pull_request"):
    return {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": str(uuid4()),
        "X-Hub-Signature-256": "sha256="
        + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
    }


@pytest.fixture
def github_app(monkeypatch, engine, team1_remoteci):
    """Exercise HTTP and ORM against the configured PostgreSQL database."""
    factory = sessionmaker(bind=engine)
    app = flask.Flask(__name__)
    app.testing = True
    app.publisher = mock.Mock()
    app.session_factory = factory
    app.register_blueprint(api, url_prefix="/api/v1")

    def authenticate(request):
        username = request.authorization.username
        flags = {
            "admin": "is_super_admin",
            "epm": "is_epm_user",
            "user": "is_user",
            "reader": "is_read_only_user",
            "remoteci": "is_remoteci",
            "feeder": "is_feeder",
        }
        return SimpleNamespace(
            authenticate=lambda: None,
            identity=Identity({"id": app.remoteci_id, flags[username]: True}),
        )

    app.remoteci_id = UUID(team1_remoteci["id"])
    monkeypatch.setattr(decorators.am, "BasicAuthMechanism", authenticate)

    @app.before_request
    def open_session():
        flask.g.session = factory()
        flask.g.messaging = app.publisher

    @app.teardown_request
    def close_session(error):
        flask.g.session.close()

    @app.errorhandler(dci_exc.DCIException)
    def api_error(error):
        logging.getLogger(__name__).exception(error)
        return flask.jsonify(error.to_dict()), error.status_code

    return app


@pytest.fixture
def github_client(github_app):
    return github_app.test_client()


@pytest.fixture
def github_repository(github_app):
    with github_app.session_factory() as session:
        repository = models2.GithubRepository(repository_id=12345, secret=SECRET)
        session.add(repository)
        session.commit()
        session.refresh(repository)
        return repository.serialize()


@pytest.mark.parametrize("role", ["admin", "epm"])
def test_repository_crud_and_secret_rotation(github_app, github_client, role):
    auth = (role, "password")
    with freeze_time("2026-12-02 12:00:00"):
        response = github_client.post(
            REPOSITORIES, json={"repository_id": 12345, "secret": SECRET}, auth=auth
        )
    assert response.status_code == 201
    assert "ETag" not in response.headers
    repository = response.json["github_repository"]
    assert set(repository) == {
        "id",
        "repository_id",
        "state",
        "created_at",
        "updated_at",
    }
    assert UUID(repository["id"])
    assert repository["repository_id"] == 12345
    assert repository["state"] == "active"
    assert repository["created_at"] == repository["updated_at"] == "2026-12-02T12:00:00"
    item = f"{REPOSITORIES}/{repository['id']}"
    assert github_client.get(item, auth=auth).json == {"github_repository": repository}
    with freeze_time("2026-12-02 12:01:00"):
        response = github_client.put(item, json={"secret": "new secret"}, auth=auth)
    assert response.status_code == 200
    assert "ETag" not in response.headers
    updated = {**repository, "updated_at": "2026-12-02T12:01:00"}
    assert response.json == {"github_repository": updated}
    assert github_client.put(item, json={}, auth=auth).json == response.json
    assert github_client.get(REPOSITORIES, auth=auth).json == {
        "github_repositories": [updated],
        "_meta": {"count": 1},
    }
    body = json.dumps(PAYLOAD).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body),
        ).status_code
        == 401
    )
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, "new secret"),
        ).status_code
        == 204
    )
    assert (
        github_client.put(item, json={"state": "inactive"}, auth=auth).status_code
        == 200
    )
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, "new secret"),
        ).status_code
        == 401
    )
    assert (
        github_client.put(item, json={"state": "active"}, auth=auth).status_code == 200
    )
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, "new secret"),
        ).status_code
        == 204
    )
    assert github_client.delete(item, auth=auth).status_code == 204
    assert github_client.get(REPOSITORIES, auth=auth).json["_meta"]["count"] == 0
    with github_app.session_factory() as session:
        stored = session.get(models2.GithubRepository, UUID(repository["id"]))
        assert stored.state == "archived"
        assert stored.secret == "new secret"
    for method in ("GET", "PUT", "DELETE"):
        assert (
            github_client.open(item, method=method, json={}, auth=auth).status_code
            == 404
        )


@pytest.mark.parametrize("role", [None, "user", "reader", "remoteci", "feeder"])
@pytest.mark.parametrize(
    "method,item",
    [("POST", False), ("GET", False), ("GET", True), ("PUT", True), ("DELETE", True)],
)
def test_repository_crud_rejects_other_identities(github_client, role, method, item):
    path = f"{REPOSITORIES}/{uuid4()}" if item else REPOSITORIES
    auth = (role, "password") if role else None
    assert (
        github_client.open(path, method=method, json={}, auth=auth).status_code == 401
    )


@pytest.mark.parametrize("state", ["active", "inactive", "archived"])
def test_repository_creation_accepts_explicit_state_and_bigint(github_client, state):
    response = github_client.post(
        REPOSITORIES,
        json={"repository_id": 2**63 - 1, "secret": SECRET, "state": state},
        auth=("admin", "password"),
    )
    assert response.status_code == 201
    assert response.json["github_repository"]["repository_id"] == 2**63 - 1
    assert response.json["github_repository"]["state"] == state


@pytest.mark.parametrize(
    "values",
    [
        None,
        [],
        {},
        {"repository_id": 12345},
        {"secret": SECRET},
        {"repository_id": 0, "secret": SECRET},
        {"repository_id": -1, "secret": SECRET},
        {"repository_id": 2**63, "secret": SECRET},
        {"repository_id": True, "secret": SECRET},
        {"repository_id": "12345", "secret": SECRET},
        {"repository_id": 12345, "secret": ""},
        {"repository_id": 12345, "secret": [SECRET]},
        {"repository_id": 12345, "secret": SECRET, "state": "invalid"},
        {"repository_id": 12345, "secret": SECRET, "extra": SECRET},
    ],
)
def test_repository_validation_never_echoes_secret(github_client, values, caplog):
    response = github_client.post(REPOSITORIES, json=values, auth=("admin", "password"))
    assert response.status_code == 400
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "values",
    [
        {"repository_id": 98765},
        {"id": str(uuid4())},
        {"created_at": "2026-12-01"},
        {"updated_at": "2026-12-01"},
        {"secret": ""},
        {"state": "invalid"},
    ],
)
def test_repository_put_rejects_invalid_fields(
    github_client, github_repository, values
):
    item = f"{REPOSITORIES}/{github_repository['id']}"
    assert (
        github_client.put(item, json=values, auth=("admin", "password")).status_code
        == 400
    )
    assert (
        github_client.get(item, auth=("admin", "password")).json["github_repository"]
        == github_repository
    )


def test_repository_conflict_rolls_back_without_leaking_secret(
    github_client, github_repository, caplog
):
    response = github_client.post(
        REPOSITORIES,
        json={"repository_id": 12345, "secret": SECRET},
        auth=("admin", "password"),
    )
    assert response.status_code == 409
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    assert (
        github_client.get(
            f"{REPOSITORIES}/{github_repository['id']}", auth=("admin", "password")
        ).status_code
        == 200
    )


def test_repository_list_public_filters_sort_and_pagination(github_app, github_client):
    with github_app.session_factory() as session:
        session.add_all(
            [
                models2.GithubRepository(repository_id=i, secret=SECRET, state=state)
                for i, state in [
                    (1, "active"),
                    (2, "active"),
                    (3, "inactive"),
                    (4, "archived"),
                ]
            ]
        )
        session.commit()
    auth = ("admin", "password")
    response = github_client.get(
        REPOSITORIES,
        query_string={"sort": "-repository_id", "limit": 1, "offset": 1},
        auth=auth,
    )
    assert response.status_code == 200
    assert response.json["_meta"]["count"] == 3
    assert [r["repository_id"] for r in response.json["github_repositories"]] == [2]
    for args in (
        {"where": "repository_id:1"},
        {"query": "and(eq(state,active),eq(repository_id,1))"},
    ):
        response = github_client.get(REPOSITORIES, query_string=args, auth=auth)
        assert response.status_code == 200
        assert response.json["_meta"]["count"] == 1
        assert response.json["github_repositories"][0]["repository_id"] == 1


@pytest.mark.parametrize(
    "args",
    [
        {"sort": "secret"},
        {"sort": "-secret"},
        {"where": f"secret:{SECRET}"},
    ],
)
def test_secret_is_excluded_from_sort_and_where(github_client, args, caplog):
    response = github_client.get(
        REPOSITORIES, query_string=args, auth=("admin", "password")
    )
    assert response.status_code == 400
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "query",
    [
        "eq(secret,query secret)",
        "and(eq(state,active),eq(secret,query secret))",
        "or(eq(repository_id,12345),not(eq(secret,query secret)))",
        "and(eq(state,active),or(eq(repository_id,12345),null(secret)))",
        "null(secret)",
    ],
)
def test_query_cannot_filter_secret(github_client, query, caplog):
    auth = ("admin", "password")
    created = github_client.post(
        REPOSITORIES,
        json={"repository_id": 12345, "secret": "query secret"},
        auth=auth,
    )
    assert created.status_code == 201
    response = github_client.get(REPOSITORIES, query_string={"query": query}, auth=auth)
    assert response.status_code == 400
    assert "query secret" not in str(response.json)
    assert "query secret" not in caplog.text


def test_public_query_can_use_secret_as_a_value(session, db_provisioning):
    team = models2.Team(name="secret")
    session.add(team)
    session.flush()
    query = declarative.handle_args(
        sa.select(models2.Team),
        models2.Team,
        {"query": "eq(name,secret)"},
        excluded_columns=("secret",),
    )
    result = session.execute(query).scalar_one()
    assert str(result.id) == str(team.id)
    assert result.name == "secret"


def test_malformed_query_does_not_echo_secret(github_client, caplog):
    response = github_client.get(
        REPOSITORIES,
        query_string={"query": f"eq(secret,{SECRET}"},
        auth=("admin", "password"),
    )
    assert response.status_code == 400
    assert SECRET not in str(response.json)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_missing_repository(github_client, method):
    assert (
        github_client.open(
            f"{REPOSITORIES}/{uuid4()}",
            method=method,
            json={},
            auth=("admin", "password"),
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "event", ["ping", "push", "pull_request", "workflow_run", "event_123"]
)
@pytest.mark.parametrize(
    "full_name,routing_prefix",
    [
        ("distributedci/example", "github.distributedci.example"),
        ("octocat/Hello-World", "github.octocat.Hello-World"),
        ("DistributedCI/Example.Repo", "github.DistributedCI.Example.Repo"),
        ("some.owner/example", "github.some.owner.example"),
    ],
)
@freeze_time("2026-12-02 12:00:00")
def test_valid_webhook_uses_raw_bytes_without_dci_auth(
    github_app, github_client, github_repository, event, full_name, routing_prefix
):
    payload = {
        **PAYLOAD,
        "repository": {**PAYLOAD["repository"], "full_name": full_name},
    }
    body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode()
    headers = webhook_headers(body, event=event)
    response = github_client.post(
        URL, data=body, content_type="application/json", headers=headers
    )
    assert response.status_code == 204
    assert response.data == b""
    github_app.publisher.publish_events.assert_called_once_with(
        {
            "github": {
                "event": event,
                "delivery_id": headers["X-GitHub-Delivery"],
                "payload": payload,
            }
        },
        f"{routing_prefix}.{event}",
        raise_on_error=True,
        confirm=True,
    )


@pytest.mark.parametrize(
    "full_name",
    [
        None,
        False,
        12345,
        [],
        {},
        "",
        "owner",
        "/repository",
        "owner/",
        "owner/repository/extra",
        "owner//repository",
    ],
)
def test_malformed_repository_full_name(
    github_app, github_client, github_repository, full_name
):
    body = json.dumps({"repository": {"id": 12345, "full_name": full_name}}).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body),
        ).status_code
        == 400
    )
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "repository_name,status",
    [
        ("r" * 233, 204),
        ("r" * 234, 400),
        ("é" * 116 + "x", 204),
        ("é" * 117, 400),
        ("😀" * 58 + "x", 204),
        ("😀" * 59, 400),
    ],
)
def test_webhook_routing_key_length_limit(
    github_app, github_client, github_repository, repository_name, status
):
    body = json.dumps(
        {"repository": {"id": 12345, "full_name": "o/" + repository_name}}
    ).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body),
        ).status_code
        == status
    )
    if status == 204:
        assert (
            len(github_app.publisher.publish_events.call_args.args[1].encode("utf-8"))
            == 255
        )
    else:
        github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "signature", [None, "", "sha1=" + "a" * 40, "sha256=" + "0" * 64, "sha256=invalid"]
)
def test_invalid_or_missing_signature(
    github_app, github_client, github_repository, signature
):
    body = json.dumps(PAYLOAD).encode()
    headers = webhook_headers(body)
    if signature is None:
        headers.pop("X-Hub-Signature-256")
    else:
        headers["X-Hub-Signature-256"] = signature
    assert (
        github_client.post(
            URL, data=body, content_type="application/json", headers=headers
        ).status_code
        == 401
    )
    github_app.publisher.publish_events.assert_not_called()


def test_altered_body_is_rejected(github_app, github_client, github_repository):
    body = json.dumps(PAYLOAD).encode()
    headers = webhook_headers(body)
    assert (
        github_client.post(
            URL, data=body + b" ", content_type="application/json", headers=headers
        ).status_code
        == 401
    )
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize("state", [None, "inactive", "archived"])
def test_unknown_or_disabled_repository(github_app, github_client, state):
    if state:
        with github_app.session_factory() as session:
            session.add(
                models2.GithubRepository(
                    repository_id=12345, secret=SECRET, state=state
                )
            )
            session.commit()
    body = json.dumps(PAYLOAD).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body),
        ).status_code
        == 401
    )
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b"{",
        b"[]",
        b"null",
        b"{}",
        b'{"repository": []}',
        b'{"repository": {"id": true}}',
        b'{"repository": {"id": 0}}',
        b'{"repository": {"id": -1}}',
        b'{"repository": {"id": "12345"}}',
        b'{"repository": {"id": 1.0}}',
        b'{"repository": {"id": 9223372036854775808}}',
        b'{"repository": {"id": 12345}}',
        b'{"repository": {"id": 12345}, "invalid": NaN}',
        b"\xff",
    ],
)
def test_malformed_webhook_body(github_app, github_client, body):
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body),
        ).status_code
        == 400
    )
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("X-GitHub-Event", None),
        ("X-GitHub-Event", "Pull_request"),
        ("X-GitHub-Event", "pull.request"),
        ("X-GitHub-Event", "pull-request"),
        ("X-GitHub-Event", "x" * 256),
        ("X-GitHub-Delivery", None),
        ("X-GitHub-Delivery", " "),
    ],
)
def test_malformed_webhook_headers(github_app, github_client, field, value):
    body = json.dumps(PAYLOAD).encode()
    headers = webhook_headers(body)
    if value is None:
        headers.pop(field)
    else:
        headers[field] = value
    assert (
        github_client.post(
            URL, data=body, content_type="application/json", headers=headers
        ).status_code
        == 400
    )
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "content_type", [None, "text/plain", "application/x-www-form-urlencoded"]
)
def test_webhook_requires_json(github_client, content_type):
    response = github_client.post(
        URL, data=json.dumps(PAYLOAD), content_type=content_type
    )
    assert response.status_code == 415


@pytest.mark.parametrize("stage", ["database", "publication", "nack", "timeout"])
def test_webhook_service_failures(
    github_app, github_client, github_repository, monkeypatch, stage
):
    if stage == "database":
        monkeypatch.setattr(
            sa.orm.Session, "execute", mock.Mock(side_effect=SQLAlchemyError("offline"))
        )
    else:
        github_app.publisher.publish_events.side_effect = {
            "publication": OSError("broker offline"),
            "nack": MessageNacked(),
            "timeout": socket.timeout("confirmation timed out"),
        }[stage]
    body = json.dumps(PAYLOAD).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body),
        ).status_code
        == 503
    )


@pytest.mark.parametrize(
    "error,status",
    [
        (IntegrityError("insert", {"secret": SECRET}, Exception("duplicate")), 409),
        (SQLAlchemyError(SECRET), 503),
    ],
)
def test_failed_repository_commit_sanitizes_database_errors(
    github_app, github_client, monkeypatch, caplog, error, status
):
    monkeypatch.setattr(sa.orm.Session, "commit", mock.Mock(side_effect=error))
    response = github_client.post(
        REPOSITORIES,
        json={"repository_id": 12345, "secret": SECRET},
        auth=("admin", "password"),
    )
    assert response.status_code == status
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("other_full_name", ["distributedci/other", "other/example"])
def test_webhook_reaches_stream_only_for_matching_organization_and_repository(
    github_app, github_client, github_repository, monkeypatch, other_full_name
):
    monkeypatch.setitem(dci_config.CONFIG, "AMQP_BROKER_URL", "memory://")
    monkeypatch.setattr(memory.Transport, "global_state", virtual.BrokerState())
    monkeypatch.setattr(memory.Channel, "queues", {})
    monkeypatch.setattr(events, "monotonic", lambda: 0)
    publisher = dci_kombu.KombuProducer()
    github_app.publisher = publisher
    consumers = []
    consumer_class = dci_kombu.KombuEventsConsumer

    def create_consumer(*args):
        consumer = consumer_class(*args)
        consumers.append(consumer)
        return consumer

    monkeypatch.setattr(dci_kombu, "KombuEventsConsumer", create_consumer)
    with kombu.Connection("memory://") as connection:
        kombu.Exchange(
            dci_kombu.DCI_EVENTS_EXCHANGE, type="topic", channel=connection
        ).declare()
    with github_app.session_factory() as session:
        session.add(
            models2.GithubRepository(repository_id=67890, secret="other secret")
        )
        session.add(
            models2.EventPermission(
                id=uuid4(),
                remoteci_id=github_app.remoteci_id,
                event="github.distributedci.example.#",
            )
        )
        session.commit()
    response = github_client.get(
        "/api/v1/events", auth=("remoteci", "password"), buffered=False
    )
    stream = iter(response.response)
    try:
        assert response.mimetype == "application/x-ndjson"
        heartbeat = json.loads(next(stream))
        assert heartbeat["event"] == "heartbeat"
        assert heartbeat["data"] == {}
        body = json.dumps(PAYLOAD).encode()
        headers = webhook_headers(body)
        with freeze_time("2026-12-02 12:00:00", ignore=["dci.api.v1.events"]):
            assert (
                github_client.post(
                    URL, data=body, content_type="application/json", headers=headers
                ).status_code
                == 204
            )
        chunk = next(stream).decode()
        assert chunk.endswith("\n")
        assert chunk.count("\n") == 1
        assert json.loads(chunk) == {
            "event": "github.distributedci.example.pull_request",
            "timestamp": "2026-12-02T12:00:00+00:00",
            "data": {
                "github": {
                    "event": "pull_request",
                    "delivery_id": headers["X-GitHub-Delivery"],
                    "payload": PAYLOAD,
                },
            },
        }
        other_body = json.dumps(
            {"repository": {"id": 67890, "full_name": other_full_name}}
        ).encode()
        assert (
            github_client.post(
                URL,
                data=other_body,
                content_type="application/json",
                headers=webhook_headers(other_body, "other secret", event="push"),
            ).status_code
            == 204
        )
        # Read the actual consumer without waiting for the next heartbeat.
        with pytest.raises(socket.timeout):
            consumers[0].receive(timeout=0.01)
    finally:
        response.close()
        publisher.close()
