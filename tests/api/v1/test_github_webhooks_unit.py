# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import logging
import socket
from threading import Barrier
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
from dci.api.v1 import api, events, github_webhooks
from dci.common import exceptions as dci_exc
from dci.db import declarative, models2
from dci.identity import Identity

URL = "/api/v1/github/webhooks"
REPOSITORIES = f"{URL}/repositories"
ORGANIZATIONS = f"{URL}/organizations"
SECRET = "private webhook secret é"
PAYLOAD = {
    "repository": {"id": 12345, "full_name": "distributedci/example"},
    "action": "opened",
    "pull_request": {"number": 7, "title": "A new change é"},
}


def webhook_headers(
    body, secret=SECRET, event="pull_request", target_type="repository", target_id=12345
):
    return {
        "X-GitHub-Hook-Installation-Target-Type": target_type,
        "X-GitHub-Hook-Installation-Target-ID": str(target_id),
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


def register_repository(
    app, full_name="distributedci/example", secret=SECRET, state="active"
):
    owner, name = full_name.split("/")
    with app.session_factory() as session:
        repository = models2.GithubRepository(
            name=name, organization_name=owner, secret=secret, state=state
        )
        session.add(repository)
        session.commit()
        session.refresh(repository)
        return repository.serialize()


@pytest.fixture
def github_repository(github_app):
    return register_repository(github_app)


@pytest.fixture(params=["repository", "organization"])
def registry(request):
    kind = request.param
    return SimpleNamespace(
        model=(
            models2.GithubRepository
            if kind == "repository"
            else models2.GithubOrganization
        ),
        kind=kind,
        values=(
            {"name": "example", "organization_name": "distributedci"}
            if kind == "repository"
            else {"name": "distributedci"}
        ),
        envelope=f"github_{kind}",
        collection=(
            "github_repositories" if kind == "repository" else "github_organizations"
        ),
        url=REPOSITORIES if kind == "repository" else ORGANIZATIONS,
        payload=(
            PAYLOAD
            if kind == "repository"
            else {"organization": {"id": 12345, "login": "distributedci"}}
        ),
    )


@pytest.fixture
def registration(github_app, registry):
    with github_app.session_factory() as session:
        resource = registry.model(**registry.values, secret=SECRET)
        session.add(resource)
        session.commit()
        session.refresh(resource)
        return resource.serialize()


@pytest.mark.parametrize("role", ["admin", "epm"])
def test_registry_crud_and_secret_rotation(github_app, github_client, registry, role):
    auth = (role, "password")
    rotated_secret = "new/secret🔑"
    with freeze_time("2026-12-02 12:00:00"):
        response = github_client.post(
            registry.url, json={**registry.values, "secret": SECRET}, auth=auth
        )
    assert response.status_code == 201
    resource = response.json[registry.envelope]
    assert response.headers["ETag"] == resource["etag"]
    assert len(resource["etag"]) == 32
    assert set(resource) == {
        "id",
        *registry.values,
        "state",
        "created_at",
        "updated_at",
        "etag",
    }
    assert UUID(resource["id"])
    assert all(resource[key] == value for key, value in registry.values.items())
    assert resource["state"] == "active"
    assert resource["created_at"] == resource["updated_at"] == "2026-12-02T12:00:00"
    item = f"{registry.url}/{resource['id']}"
    response = github_client.get(item, auth=auth)
    assert response.json == {registry.envelope: resource}
    assert response.headers["ETag"] == resource["etag"]
    with freeze_time("2026-12-02 12:01:00"):
        response = github_client.put(
            item,
            json={"secret": rotated_secret},
            auth=auth,
            headers={"If-Match": resource["etag"]},
        )
    assert response.status_code == 200
    updated = response.json[registry.envelope]
    assert response.headers["ETag"] == updated["etag"]
    assert updated["etag"] != resource["etag"]
    assert updated == {
        **resource,
        "updated_at": "2026-12-02T12:01:00",
        "etag": updated["etag"],
    }
    assert (
        github_client.put(
            item, json={}, auth=auth, headers={"If-Match": updated["etag"]}
        ).json
        == response.json
    )
    assert github_client.get(registry.url, auth=auth).json == {
        registry.collection: [updated],
        "_meta": {"count": 1},
    }
    body = json.dumps(registry.payload).encode()

    def deliver(secret):
        return github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, secret, target_type=registry.kind),
        ).status_code

    assert deliver(SECRET) == 401
    assert deliver(rotated_secret) == 204
    response = github_client.put(
        item,
        json={"state": "inactive"},
        auth=auth,
        headers={"If-Match": updated["etag"]},
    )
    assert response.status_code == 200
    inactive_etag = response.headers["ETag"]
    assert inactive_etag != updated["etag"]
    assert deliver(rotated_secret) == 401
    response = github_client.put(
        item,
        json={"state": "active"},
        auth=auth,
        headers={"If-Match": inactive_etag},
    )
    assert response.status_code == 200
    active_etag = response.headers["ETag"]
    assert active_etag != inactive_etag
    assert deliver(rotated_secret) == 204
    assert (
        github_client.delete(
            item, auth=auth, headers={"If-Match": active_etag}
        ).status_code
        == 204
    )
    assert github_client.get(registry.url, auth=auth).json["_meta"]["count"] == 0
    with github_app.session_factory() as session:
        stored = session.get(registry.model, UUID(resource["id"]))
        assert stored.state == "archived"
        assert stored.secret == rotated_secret
        assert stored.etag != active_etag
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
def test_registry_crud_rejects_other_identities(
    github_client, registry, role, method, item
):
    path = f"{registry.url}/{uuid4()}" if item else registry.url
    auth = (role, "password") if role else None
    assert (
        github_client.open(path, method=method, json={}, auth=auth).status_code == 401
    )


@pytest.mark.parametrize("state", ["active", "inactive", "archived"])
@pytest.mark.parametrize(
    "name", ["Distributed.CI", "Dïstributed.CI", "Dïstributed.CI.🚀", "n" * 255]
)
def test_registry_creation_accepts_explicit_state_and_name(
    github_client, registry, state, name
):
    response = github_client.post(
        registry.url,
        json={
            **registry.values,
            "name": name,
            "secret": f"{SECRET}/token🔑",
            "state": state,
        },
        auth=("admin", "password"),
    )
    assert response.status_code == 201
    assert response.json[registry.envelope]["name"] == name
    assert response.json[registry.envelope]["state"] == state
    assert "repository_id" not in response.json[registry.envelope]
    assert "organization_id" not in response.json[registry.envelope]


@pytest.mark.parametrize("values", [None, [], {}, {"secret": SECRET}])
def test_registry_requires_name_and_secret(github_client, registry, values, caplog):
    response = github_client.post(registry.url, json=values, auth=("admin", "password"))
    assert response.status_code == 400
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "values",
    [
        {"name": None},
        {"name": 12345},
        {"name": True},
        {"name": []},
        {"name": ""},
        {"name": "n" * 256},
        {"name": "invalid\x00name"},
        {"name": "invalid\ud800name"},
        {"name": "invalid\udfffname"},
        {"name": "owner/repository"},
        {"secret": ""},
        {"secret": [SECRET]},
        {"secret": SECRET + "\x00"},
        {"secret": SECRET + "\ud800"},
        {"secret": SECRET + "\udfff"},
        {"state": "invalid"},
        {"extra": SECRET},
        {"repository_id": 12345},
        {"organization_id": 12345},
        {"etag": "client controlled"},
    ],
)
def test_registry_validation_never_echoes_secret(
    github_app, github_client, registry, values, caplog
):
    with mock.patch.object(sa.orm.Session, "add") as add:
        response = github_client.post(
            registry.url,
            json={**registry.values, "secret": SECRET, **values},
            auth=("admin", "password"),
        )
    assert response.status_code == 400
    assert response.json == {
        "status_code": 400,
        "message": "Invalid GitHub registry data",
        "payload": {},
    }
    add.assert_not_called()
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    with github_app.session_factory() as session:
        assert (
            session.scalar(sa.select(sa.func.count()).select_from(registry.model)) == 0
        )


@pytest.mark.parametrize(
    "owner",
    [
        None,
        "",
        12345,
        "o" * 256,
        "invalid\x00owner",
        "invalid\ud800owner",
        "invalid\udfffowner",
        "owner/repository",
    ],
)
def test_repository_requires_valid_organization_name(
    github_app, github_client, owner, caplog
):
    values = {"name": "example", "secret": SECRET}
    if owner is not None:
        values["organization_name"] = owner
    with mock.patch.object(sa.orm.Session, "add") as add:
        response = github_client.post(
            REPOSITORIES, json=values, auth=("admin", "password")
        )
    assert response.status_code == 400
    assert response.json["message"] == "Invalid GitHub registry data"
    add.assert_not_called()
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    with github_app.session_factory() as session:
        assert (
            session.scalar(
                sa.select(sa.func.count()).select_from(models2.GithubRepository)
            )
            == 0
        )


@pytest.mark.parametrize(
    "values",
    [
        {"name": "other"},
        {"organization_name": "other"},
        {"repository_id": 98765},
        {"organization_id": 98765},
        {"id": str(uuid4())},
        {"created_at": "2026-12-01"},
        {"updated_at": "2026-12-01"},
        {"secret": ""},
        {"secret": SECRET + "\x00"},
        {"secret": SECRET + "\ud800"},
        {"secret": SECRET + "\udfff"},
        {"state": "invalid"},
        {"etag": "client controlled"},
    ],
)
def test_registry_put_rejects_invalid_fields(
    github_app, github_client, registry, registration, values, caplog
):
    item = f"{registry.url}/{registration['id']}"
    with mock.patch.object(sa.orm.Session, "execute") as execute:
        response = github_client.put(
            item,
            json=values,
            auth=("admin", "password"),
            headers={"If-Match": registration["etag"]},
        )
    assert response.status_code == 400
    assert response.json["message"] == "Invalid GitHub registry data"
    execute.assert_not_called()
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    assert github_client.get(item, auth=("admin", "password")).json == {
        registry.envelope: registration
    }
    with github_app.session_factory() as session:
        stored = session.get(registry.model, UUID(registration["id"]))
        assert stored.secret == SECRET
        assert stored.etag == registration["etag"]


def test_registry_conflict_rolls_back_without_leaking_secret(
    github_client, registry, registration, caplog
):
    response = github_client.post(
        registry.url,
        json={**registry.values, "secret": SECRET},
        auth=("admin", "password"),
    )
    assert response.status_code == 409
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    assert (
        github_client.get(
            f"{registry.url}/{registration['id']}", auth=("admin", "password")
        ).status_code
        == 200
    )


def test_registry_list_public_filters_sort_and_pagination(
    github_app, github_client, registry
):
    with github_app.session_factory() as session:
        session.add_all(
            [
                registry.model(
                    **{
                        **registry.values,
                        "name": f"name-{i}",
                        "secret": SECRET,
                        "state": state,
                    }
                )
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
        registry.url,
        query_string={"sort": "-name", "limit": 1, "offset": 1},
        auth=auth,
    )
    assert response.status_code == 200
    assert response.json["_meta"]["count"] == 3
    assert [r["name"] for r in response.json[registry.collection]] == ["name-2"]
    for args in (
        {"where": "name:name-1"},
        {"query": "and(eq(state,active),eq(name,name-1))"},
    ):
        response = github_client.get(registry.url, query_string=args, auth=auth)
        assert response.status_code == 200
        assert response.json["_meta"]["count"] == 1
        assert response.json[registry.collection][0]["name"] == "name-1"


@pytest.mark.parametrize(
    "args",
    [
        {"where": "id:not-a-uuid"},
        {"query": "eq(id,not-a-uuid)"},
        {"query": "and(eq(state,active),eq(id,not-a-uuid))"},
        {"query": "or(eq(name,example),not(eq(id,not-a-uuid)))"},
    ],
)
def test_registry_invalid_uuid_filters_are_rejected_before_query(
    github_client, registry, args, caplog
):
    with mock.patch.object(sa.orm.Session, "execute") as execute:
        response = github_client.get(
            registry.url, query_string=args, auth=("admin", "password")
        )
    assert response.status_code == 400
    assert response.json == {
        "status_code": 400,
        "message": "Invalid GitHub registry filters",
        "payload": {},
    }
    execute.assert_not_called()
    assert "not-a-uuid" not in response.get_data(as_text=True)
    assert "not-a-uuid" not in caplog.text


@pytest.mark.parametrize(
    "key,expression",
    [
        ("where", "id:{id}"),
        ("query", "eq(id,{id})"),
        ("query", "and(eq(state,active),eq(id,{id}))"),
        ("query", "or(eq(state,inactive),eq(id,{id}))"),
    ],
)
def test_registry_valid_uuid_filters(
    github_client, registry, registration, key, expression
):
    response = github_client.get(
        registry.url,
        query_string={key: expression.format(id=registration["id"])},
        auth=("admin", "password"),
    )
    assert response.status_code == 200
    assert response.json == {
        registry.collection: [registration],
        "_meta": {"count": 1},
    }


@pytest.mark.parametrize(
    "args",
    [
        {"sort": "secret"},
        {"sort": "-secret"},
        {"where": f"secret:{SECRET}"},
    ],
)
def test_secret_is_excluded_from_sort_and_where(github_client, registry, args, caplog):
    response = github_client.get(
        registry.url, query_string=args, auth=("admin", "password")
    )
    assert response.status_code == 400
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "query",
    [
        "eq(secret,query secret)",
        "and(eq(state,active),eq(secret,query secret))",
        "or(eq(name,example),not(eq(secret,query secret)))",
        "and(eq(state,active),or(eq(name,example),null(secret)))",
        "null(secret)",
    ],
)
def test_query_cannot_filter_secret(github_client, registry, query, caplog):
    auth = ("admin", "password")
    created = github_client.post(
        registry.url,
        json={**registry.values, "secret": "query secret"},
        auth=auth,
    )
    assert created.status_code == 201
    response = github_client.get(
        registry.url,
        query_string={"query": query},
        auth=auth,
    )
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


def test_malformed_query_does_not_echo_secret(github_client, registry, caplog):
    response = github_client.get(
        registry.url,
        query_string={"query": f"eq(secret,{SECRET}"},
        auth=("admin", "password"),
    )
    assert response.status_code == 400
    assert SECRET not in str(response.json)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_missing_registration(github_client, registry, method):
    assert (
        github_client.open(
            f"{registry.url}/{uuid4()}",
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
        ("Dïstributed.CI.🚀/Répo.😀", "github.Dïstributed.CI.🚀.Répo.😀"),
    ],
)
@freeze_time("2026-12-02 12:00:00")
def test_valid_webhook_uses_raw_bytes_without_dci_auth(
    github_app, github_client, event, full_name, routing_prefix
):
    register_repository(github_app, full_name)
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


@pytest.mark.parametrize("target_type", ["repository", "organization"])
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
        "own\x00er/repository",
        "owner/repo\x00sitory",
        "own\ud800er/repository",
        "own\udfffer/repository",
        "owner/repo\ud800sitory",
        "owner/repo\udfffsitory",
        "owner/" + "r" * 256,
        "o" * 256 + "/repository",
    ],
)
def test_malformed_repository_full_name(
    github_app, github_client, github_repository, full_name, target_type
):
    body = json.dumps(
        {
            "repository": {"id": 12345, "full_name": full_name},
            "organization": {"id": 12345, "login": "owner"},
        }
    ).encode()
    with mock.patch.object(sa.orm.Session, "execute") as execute:
        response = github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, target_type=target_type),
        )
    assert response.status_code == 400
    execute.assert_not_called()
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
    github_app, github_client, repository_name, status
):
    register_repository(github_app, "o/" + repository_name)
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
                    name="example",
                    organization_name="distributedci",
                    secret=SECRET,
                    state=state,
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
def test_failed_registry_commit_sanitizes_database_errors(
    github_app, github_client, registry, monkeypatch, caplog, error, status
):
    monkeypatch.setattr(sa.orm.Session, "commit", mock.Mock(side_effect=error))
    response = github_client.post(
        registry.url,
        json={**registry.values, "secret": SECRET},
        auth=("admin", "password"),
    )
    assert response.status_code == status
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "target_type,with_repository",
    [("repository", True), ("organization", True), ("organization", False)],
)
@pytest.mark.parametrize("other_full_name", ["distributedci/other", "other/example"])
def test_webhook_reaches_stream_only_for_matching_organization_and_repository(
    github_app,
    github_client,
    github_repository,
    monkeypatch,
    other_full_name,
    target_type,
    with_repository,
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
    expected_event = "pull_request" if with_repository else "ping"
    expected_routing_key = (
        "github.distributedci.example.pull_request"
        if with_repository
        else "github.distributedci.ping"
    )
    payload = dict(PAYLOAD) if with_repository else {}
    if target_type == "organization":
        payload["organization"] = {"id": 12345, "login": "distributedci"}
    other_owner, other_name = other_full_name.split("/")
    same_organization = other_owner == "distributedci"
    other_organization_id = 12345 if same_organization else 67890
    other_secret = (
        SECRET
        if target_type == "organization" and same_organization
        else "other secret"
    )
    with github_app.session_factory() as session:
        session.add(models2.GithubOrganization(name="distributedci", secret=SECRET))
        if not same_organization:
            session.add(
                models2.GithubOrganization(name=other_owner, secret="other secret")
            )
        session.add(
            models2.GithubRepository(
                name=other_name, organization_name=other_owner, secret="other secret"
            )
        )
        session.add(
            models2.EventPermission(
                id=uuid4(),
                remoteci_id=github_app.remoteci_id,
                event=(
                    "github.distributedci.example.#"
                    if with_repository
                    else "github.distributedci.ping"
                ),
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
        body = json.dumps(payload).encode()
        headers = webhook_headers(body, event=expected_event, target_type=target_type)
        with freeze_time("2026-12-02 12:00:00", ignore=["dci.api.v1.events"]):
            assert (
                github_client.post(
                    URL,
                    data=body,
                    content_type="application/json",
                    headers=headers,
                ).status_code
                == 204
            )
        chunk = next(stream).decode()
        assert chunk.endswith("\n")
        assert chunk.count("\n") == 1
        assert json.loads(chunk) == {
            "event": expected_routing_key,
            "timestamp": "2026-12-02T12:00:00+00:00",
            "data": {
                "github": {
                    "event": expected_event,
                    "delivery_id": headers["X-GitHub-Delivery"],
                    "payload": payload,
                },
            },
        }
        other_payload = {
            "organization": {"id": other_organization_id, "login": other_owner},
        }
        if with_repository:
            other_payload["repository"] = {"id": 67890, "full_name": other_full_name}
        other_body = json.dumps(other_payload).encode()
        other_event = "push" if with_repository else "ping"
        other_headers = webhook_headers(
            other_body,
            other_secret,
            event=other_event,
            target_id=(67890 if target_type == "repository" else other_organization_id),
            target_type=target_type,
        )
        assert (
            github_client.post(
                URL,
                data=other_body,
                content_type="application/json",
                headers=other_headers,
            ).status_code
            == 204
        )
        # Read the actual consumer without waiting for the next heartbeat.
        if not with_repository and same_organization:
            # A second ping from the subscribed organization must still arrive.
            received, routing_key = consumers[0].receive(timeout=0.01)
            assert routing_key == "github.distributedci.ping"
            assert received["github"] == {
                "event": "ping",
                "delivery_id": other_headers["X-GitHub-Delivery"],
                "payload": other_payload,
            }
        with pytest.raises(socket.timeout):
            consumers[0].receive(timeout=0.01)
    finally:
        response.close()
        publisher.close()


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize("etag,status", [(None, 412), ("outdated", 409)])
def test_registry_requires_current_etag(
    github_client, registry, registration, method, etag, status
):
    item = f"{registry.url}/{registration['id']}"
    response = github_client.open(
        item,
        method=method,
        json={"secret": "unrecorded secret"},
        headers={"If-Match": etag} if etag else {},
        auth=("admin", "password"),
    )
    assert response.status_code == status
    assert github_client.get(item, auth=("admin", "password")).json == {
        registry.envelope: registration
    }


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_previous_etag_is_rejected_after_secret_rotation(
    github_client, registry, registration, method
):
    item = f"{registry.url}/{registration['id']}"
    headers = {"If-Match": registration["etag"]}
    rotated = github_client.put(
        item, json={"secret": "rotated"}, headers=headers, auth=("admin", "password")
    )
    assert rotated.status_code == 200
    response = github_client.open(
        item,
        method=method,
        json={"state": "inactive"},
        headers=headers,
        auth=("admin", "password"),
    )
    assert response.status_code == 409
    assert github_client.get(item, auth=("admin", "password")).json == rotated.json


@pytest.mark.parametrize(
    "methods", [("PUT", "PUT"), ("PUT", "DELETE"), ("DELETE", "DELETE")]
)
def test_concurrent_registry_writes_only_accept_one_etag(
    github_app, registry, registration, monkeypatch, methods
):
    barrier = Barrier(2)
    get_resource = github_webhooks.base.get_resource_orm

    def load_same_version(*args, **kwargs):
        resource = get_resource(*args, **kwargs)
        barrier.wait(timeout=10)
        return resource

    monkeypatch.setattr(github_webhooks.base, "get_resource_orm", load_same_version)

    def write(method):
        with github_app.test_client() as client:
            return client.open(
                f"{registry.url}/{registration['id']}",
                method=method,
                json={"secret": "concurrent rotation"},
                headers={"If-Match": registration["etag"]},
                auth=("admin", "password"),
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(write, methods))
    assert statuses.count(409) == 1
    assert sum(status in (200, 204) for status in statuses) == 1
    with github_app.session_factory() as session:
        resource = session.get(registry.model, UUID(registration["id"]))
        assert resource.etag != registration["etag"]
        if resource.state != "archived":
            assert resource.secret == "concurrent rotation"


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize(
    "error,status",
    [
        (IntegrityError("update", {"secret": SECRET}, Exception(SECRET)), 409),
        (SQLAlchemyError(SECRET), 503),
    ],
)
def test_registry_write_failure_hides_secret_and_rolls_back(
    github_client, registry, registration, monkeypatch, caplog, method, error, status
):
    item = f"{registry.url}/{registration['id']}"
    with monkeypatch.context() as patch:
        patch.setattr(sa.orm.Session, "commit", mock.Mock(side_effect=error))
        response = github_client.open(
            item,
            method=method,
            json={"secret": SECRET},
            headers={"If-Match": registration["etag"]},
            auth=("admin", "password"),
        )
    assert response.status_code == status
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    assert github_client.get(item, auth=("admin", "password")).json == {
        registry.envelope: registration
    }


@pytest.mark.parametrize("target_type", ["repository", "organization"])
@pytest.mark.parametrize("secret_source", ["repository", "organization", "incorrect"])
def test_webhook_uses_only_the_selected_registry_secret(
    github_app, github_client, target_type, secret_source
):
    secrets = {"repository": "repository secret", "organization": "organization secret"}
    with github_app.session_factory() as session:
        session.add_all(
            [
                models2.GithubRepository(
                    name="example",
                    organization_name="distributedci",
                    secret=secrets["repository"],
                ),
                models2.GithubOrganization(
                    name="distributedci", secret=secrets["organization"]
                ),
            ]
        )
        session.commit()
    payload = {**PAYLOAD, "organization": {"id": 54321, "login": "distributedci"}}
    body = json.dumps(payload).encode()
    headers = webhook_headers(
        body,
        secrets.get(secret_source, "invalid"),
        target_type=target_type,
        target_id=12345 if target_type == "repository" else 54321,
    )
    response = github_client.post(
        URL, data=body, content_type="application/json", headers=headers
    )
    assert response.status_code == (204 if secret_source == target_type else 401)
    if response.status_code == 204:
        args = github_app.publisher.publish_events.call_args
        assert args.args[1] == "github.distributedci.example.pull_request"
        assert args.args[0]["github"]["payload"] == payload
        assert args.kwargs == {"raise_on_error": True, "confirm": True}
    else:
        github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize("state", [None, "inactive", "archived"])
@pytest.mark.parametrize("target_type", ["repository", "organization"])
def test_webhook_does_not_fall_back_to_other_registry(
    github_app, github_client, state, target_type
):
    with github_app.session_factory() as session:
        resources = [
            models2.GithubRepository(
                name="example", organization_name="distributedci", secret=SECRET
            ),
            models2.GithubOrganization(name="distributedci", secret=SECRET),
        ]
        for kind, resource in zip(("repository", "organization"), resources):
            if kind == target_type:
                if state is None:
                    continue
                resource.state = state
            session.add(resource)
        session.commit()
    body = json.dumps(
        {**PAYLOAD, "organization": {"id": 12345, "login": "distributedci"}}
    ).encode()
    response = github_client.post(
        URL,
        data=body,
        content_type="application/json",
        headers=webhook_headers(body, target_type=target_type),
    )
    assert response.status_code == 401
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize("event", ["ping", "organization", "member"])
@pytest.mark.parametrize(
    "login", ["distributedci", "Distributed.CI", "Dïstributed.CI.🚀"]
)
def test_organization_webhook_without_repository(
    github_app, github_client, event, login
):
    with github_app.session_factory() as session:
        session.add(models2.GithubOrganization(name=login, secret=SECRET))
        session.commit()
    payload = {"organization": {"id": 54321, "login": login}, "zen": "Keep it simple"}
    body = json.dumps(payload).encode()
    headers = webhook_headers(
        body, event=event, target_type="organization", target_id=54321
    )
    response = github_client.post(
        URL, data=body, content_type="application/json", headers=headers
    )
    assert response.status_code == 204
    github_app.publisher.publish_events.assert_called_once_with(
        {
            "github": {
                "event": event,
                "delivery_id": headers["X-GitHub-Delivery"],
                "payload": payload,
            }
        },
        f"github.{login}.{event}",
        raise_on_error=True,
        confirm=True,
    )


@pytest.mark.parametrize(
    "full_name",
    [
        "distributedci/example",
        "Distributed.CI/Repo.Name",
        "Dïstributed.CI/Répo.Name",
        "Dïstributed.CI.🚀/Répo.😀",
    ],
)
def test_organization_registration_covers_unregistered_repositories(
    github_app, github_client, full_name
):
    with github_app.session_factory() as session:
        session.add(
            models2.GithubOrganization(name=full_name.split("/")[0], secret=SECRET)
        )
        session.commit()
    body = json.dumps(
        {
            "repository": {"id": 12345, "full_name": full_name},
            "organization": {"id": 54321, "login": full_name.split("/")[0]},
        }
    ).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, target_type="organization", target_id=54321),
        ).status_code
        == 204
    )
    assert github_app.publisher.publish_events.call_args.args[1] == (
        f"github.{full_name.replace('/', '.')}.pull_request"
    )


@pytest.mark.parametrize(
    "full_name", ["other/example", "Distributedci/example", "Other.Owner/Repo.Name"]
)
def test_organization_webhook_rejects_repository_owned_by_another_organization(
    github_app, github_client, full_name
):
    with github_app.session_factory() as session:
        session.add(models2.GithubOrganization(name="distributedci", secret=SECRET))
        session.commit()
    body = json.dumps(
        {
            "organization": {"id": 54321, "login": "distributedci"},
            "repository": {"id": 12345, "full_name": full_name},
        }
    ).encode()
    with mock.patch.object(sa.orm.Session, "execute") as execute:
        response = github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, target_type="organization", target_id=54321),
        )
    assert response.status_code == 400
    assert response.json["message"] == (
        "GitHub repository owner does not match organization"
    )
    execute.assert_not_called()
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("X-GitHub-Hook-Installation-Target-Type", None),
        ("X-GitHub-Hook-Installation-Target-Type", ""),
        ("X-GitHub-Hook-Installation-Target-Type", "Repository"),
        ("X-GitHub-Hook-Installation-Target-Type", "user"),
        ("X-GitHub-Hook-Installation-Target-ID", None),
        ("X-GitHub-Hook-Installation-Target-ID", ""),
        ("X-GitHub-Hook-Installation-Target-ID", "0"),
        ("X-GitHub-Hook-Installation-Target-ID", "-1"),
        ("X-GitHub-Hook-Installation-Target-ID", "1.0"),
        ("X-GitHub-Hook-Installation-Target-ID", "invalid"),
        ("X-GitHub-Hook-Installation-Target-ID", str(2**63)),
        ("X-GitHub-Hook-Installation-Target-ID", "9" * 5000),
        ("X-GitHub-Hook-Installation-Target-ID", "54321"),
    ],
)
def test_invalid_target_headers(github_app, github_client, field, value):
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
    "organization",
    [
        None,
        [],
        {},
        {"id": 54321},
        {"id": True},
        {"id": "54321"},
        {"id": 12345, "login": "wrong"},
        {"id": 54321, "login": ""},
        {"id": 54321, "login": 12},
        {"id": 54321, "login": []},
        {"id": 54321, "login": "invalid\x00organization"},
        {"id": 54321, "login": "invalid\ud800organization"},
        {"id": 54321, "login": "invalid\udffforganization"},
        {"id": 54321, "login": "owner/repository"},
        {"id": 54321, "login": "o" * 256},
    ],
)
def test_invalid_organization_payload(github_app, github_client, organization):
    body = json.dumps({"organization": organization}).encode()
    with mock.patch.object(sa.orm.Session, "execute") as execute:
        response = github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(body, target_type="organization", target_id=54321),
        )
    assert response.status_code == 400
    execute.assert_not_called()
    github_app.publisher.publish_events.assert_not_called()


@pytest.mark.parametrize(
    "login,status",
    [
        ("a" * 243, 204),
        ("a" * 244, 400),
        ("é" * 121 + "a", 204),
        ("é" * 122, 400),
    ],
)
def test_organization_routing_key_utf8_limit(github_app, github_client, login, status):
    with github_app.session_factory() as session:
        session.add(models2.GithubOrganization(name=login, secret=SECRET))
        session.commit()
    body = json.dumps({"organization": {"id": 54321, "login": login}}).encode()
    assert (
        github_client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=webhook_headers(
                body, event="ping", target_type="organization", target_id=54321
            ),
        ).status_code
        == status
    )
    if status == 204:
        routing_key = github_app.publisher.publish_events.call_args.args[1]
        assert len(routing_key.encode()) == 255


def test_repository_registration_is_unique_within_its_owner(github_client):
    auth = ("admin", "password")
    values = {"name": "example", "organization_name": "first", "secret": SECRET}
    assert github_client.post(REPOSITORIES, json=values, auth=auth).status_code == 201
    assert github_client.post(REPOSITORIES, json=values, auth=auth).status_code == 409
    response = github_client.post(
        REPOSITORIES, json={**values, "organization_name": "second"}, auth=auth
    )
    assert response.status_code == 201
    assert response.json["github_repository"]["name"] == "example"
    assert response.json["github_repository"]["organization_name"] == "second"
    response = github_client.get(
        REPOSITORIES, query_string={"where": "organization_name:second"}, auth=auth
    )
    assert response.json["_meta"]["count"] == 1
    assert response.json["github_repositories"][0]["organization_name"] == "second"


@pytest.mark.parametrize("owner", ["first", "second", "unregistered"])
@pytest.mark.parametrize("secret", ["first secret", "second secret"])
def test_webhook_selects_repository_secret_by_owner_and_name(
    github_app, github_client, owner, secret
):
    register_repository(github_app, "first/example", "first secret")
    register_repository(github_app, "second/example", "second secret")
    payload = {"repository": {"id": 12345, "full_name": f"{owner}/example"}}
    body = json.dumps(payload).encode()
    response = github_client.post(
        URL,
        data=body,
        content_type="application/json",
        headers=webhook_headers(body, secret),
    )
    accepted = secret == f"{owner} secret"
    assert response.status_code == (204 if accepted else 401)
    if accepted:
        assert github_app.publisher.publish_events.call_args.args[1] == (
            f"github.{owner}.example.pull_request"
        )
    else:
        github_app.publisher.publish_events.assert_not_called()


def test_organization_webhook_does_not_use_another_organizations_secret(
    github_app, github_client
):
    with github_app.session_factory() as session:
        session.add(models2.GithubOrganization(name="first", secret=SECRET))
        session.commit()
    body = json.dumps({"organization": {"id": 12345, "login": "second"}}).encode()
    response = github_client.post(
        URL,
        data=body,
        content_type="application/json",
        headers=webhook_headers(body, target_type="organization", event="ping"),
    )
    assert response.status_code == 401
    github_app.publisher.publish_events.assert_not_called()
