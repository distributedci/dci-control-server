# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import flask
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from dci import app as application
from dci.api.v1 import permissions, stats
from dci.identity import Identity


@pytest.fixture
def lifecycle_app(monkeypatch):
    app = flask.Flask(__name__)
    app.testing = True
    app.engine = sa.create_engine("sqlite://", poolclass=sa.pool.QueuePool)
    app.team_admin_id, app.team_redhat_id, app.team_epm_id = range(3)
    app.store = app.redis_client = None
    monkeypatch.setattr(application, "DciControlServer", lambda: app)
    monkeypatch.setattr(application, "configure_root_logger", lambda: None)
    publisher = mock.Mock()
    monkeypatch.setattr(application.dci_kombu, "KombuProducer", lambda: publisher)
    app.publisher = publisher
    application.create_app()

    @app.route("/_session")
    def check_session():
        assert "db_conn" not in flask.g
        assert flask.g.session.connection() is flask.g.session.connection()
        return "ok"

    yield app
    app.engine.dispose()


def test_request_uses_and_releases_one_sql_connection(lifecycle_app, monkeypatch):
    session = Session(lifecycle_app.engine)
    close = mock.Mock(wraps=session.close)
    monkeypatch.setattr(session, "close", close)
    monkeypatch.setattr(application, "sessionmaker", lambda **kw: lambda: session)
    with mock.patch.object(
        lifecycle_app.engine.pool, "connect", wraps=lifecycle_app.engine.pool.connect
    ) as connect:
        response = lifecycle_app.test_client().get("/_session")
    assert response.status_code == 200
    connect.assert_called_once_with()
    close.assert_called_once_with()
    lifecycle_app.publisher.close.assert_called_once_with()
    assert lifecycle_app.engine.pool.checkedout() == 0


@pytest.mark.parametrize("failures", [2, 5])
def test_failed_sql_attempts_are_closed_and_exhaustion_is_503(
    lifecycle_app, monkeypatch, failures
):
    sessions = [mock.Mock() for _ in range(min(failures + 1, 5))]
    for session in sessions[:failures]:
        session.connection.side_effect = sa.exc.OperationalError(
            "connect", {}, Exception("private DB details")
        )
    factory = mock.Mock(side_effect=sessions)
    monkeypatch.setattr(application, "sessionmaker", lambda **kw: factory)
    sleep = mock.Mock()
    monkeypatch.setattr(application.time, "sleep", sleep)
    response = lifecycle_app.test_client().get("/_session")
    assert response.status_code == (503 if failures == 5 else 200)
    assert "private DB details" not in response.get_data(as_text=True)
    assert factory.call_count == len(sessions)
    assert sleep.call_count == min(failures, 4)
    for session in sessions:
        session.close.assert_called_once_with()
    lifecycle_app.publisher.close.assert_called_once_with()


@pytest.mark.parametrize(
    "export_control,access,expected",
    [(True, False, True), (False, True, True), (False, False, False)],
)
def test_topic_permissions_use_request_session(export_control, access, expected):
    user = Identity({"teams": {"team": {"has_pre_release_access": access}}})
    topic = mock.Mock(product_id="product", export_control=export_control)
    session = mock.Mock()
    session.execute.return_value.scalar.return_value = 1
    with flask.Flask(__name__).test_request_context(), mock.patch.object(
        permissions.base, "get_resource_orm", return_value=mock.Mock(id="product")
    ):
        flask.g.session = session
        assert permissions.has_access_to_topic(user, topic) is expected
    session.execute.assert_called_once()


def test_stats_uses_request_session():
    with flask.Flask(__name__).test_request_context():
        flask.g.session = mock.Mock()
        flask.g.session.execute.return_value.mappings.return_value = []
        response = stats.get_stats.__wrapped__(Identity({"is_super_admin": True}))
        assert response.json == {"stats": []}
        flask.g.session.execute.assert_called_once()
