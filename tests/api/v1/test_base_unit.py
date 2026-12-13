# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from unittest import mock
from uuid import uuid4

import flask
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Session

from dci.api.v1 import base, components
from dci.common import exceptions as dci_exc
from dci.db.declarative import Mixin
from dci.identity import Identity


class Base(DeclarativeBase):
    pass


class GeneratedResource(Mixin, Base):
    __tablename__ = "generated"
    id = sa.Column(sa.Integer, primary_key=True)
    state = sa.Column(sa.String, default="active")
    created_at = sa.Column(sa.DateTime, server_default=sa.func.current_timestamp())
    value = sa.Column(sa.String, nullable=False)


@pytest.mark.parametrize("state", ["active", "archived"])
def test_create_resource_returns_generated_values_after_commit(state):
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session, flask.Flask(__name__).test_request_context():
            flask.g.session = session
            result = base.create_resource_orm(
                GeneratedResource, {"value": "new", "state": state}
            )
            assert set(result) == {"id", "value", "state", "created_at"}
            assert result["id"] is not None
            assert result["created_at"] is not None
            assert result["state"] == state
            assert not session.in_transaction()
            assert result == session.get(GeneratedResource, result["id"]).serialize()
    finally:
        engine.dispose()


def test_commit_failure_rolls_back_and_component_is_not_published():
    session = mock.Mock()
    session.commit.side_effect = sa.exc.IntegrityError(
        "commit", {}, Exception("constraint")
    )
    with flask.Flask(__name__).test_request_context(
        json={"name": "example", "type": "compose", "topic_id": str(uuid4())}
    ):
        flask.g.session = session
        flask.g.messaging = mock.Mock()
        flask.g.team_admin_id = "admin"
        with pytest.raises(dci_exc.DCIException) as caught:
            components.create_components.__wrapped__(Identity({"is_super_admin": True}))
        assert caught.value.status_code == 409
        session.flush.assert_called_once()
        session.refresh.assert_called_once()
        session.rollback.assert_called_once()
        flask.g.messaging.publish_components_created.assert_not_called()
        flask.g.messaging.publish_events.assert_not_called()
