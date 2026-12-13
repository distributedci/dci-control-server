# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime
from unittest import mock
from uuid import uuid4

import flask
import pytest
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from dci.api.v1 import event_permissions as api
from dci.common import exceptions as dci_exc, schemas
from dci.db import models2
from dci.identity import Identity


@pytest.mark.parametrize(
    "event",
    [
        "component.created.*",
        "component.#",
        "#",
        " component.created.* ",
        "component.created." + str(uuid4()),
        "x" * 255,
        "é" * 127 + "x",
        "😀" * 63 + "abc",
    ],
)
def test_event_permission_schema_preserves_patterns(event):
    values = {"remoteci_id": str(uuid4()), "event": event}
    schemas.check_json_is_valid(schemas.create_event_permission_schema, values)
    assert values["event"] == event
    assert "state" not in values
    updated = {"event": event}
    schemas.check_json_is_valid(schemas.update_event_permission_schema, updated)
    assert updated == {"event": event}


@pytest.mark.parametrize(
    "values",
    [
        None,
        [],
        {},
        {"remoteci_id": "invalid", "event": "#"},
        {"remoteci_id": str(uuid4())},
        {"remoteci_id": str(uuid4()), "event": "#", "state": "invalid"},
        {"remoteci_id": str(uuid4()), "event": "#", "id": str(uuid4())},
    ],
)
def test_invalid_event_permission_creation(values):
    with pytest.raises(dci_exc.DCIException) as error:
        schemas.check_json_is_valid(schemas.create_event_permission_schema, values)
    assert error.value.status_code == 400


@pytest.mark.parametrize(
    "event", [None, 42, "", "x" * 256, "é" * 128, "😀" * 64, "\ud800"]
)
@pytest.mark.parametrize(
    "schema",
    [schemas.create_event_permission_schema, schemas.update_event_permission_schema],
)
def test_invalid_event_permission_event(schema, event):
    values = {"event": event}
    if schema is schemas.create_event_permission_schema:
        values["remoteci_id"] = str(uuid4())
    with pytest.raises(dci_exc.DCIException) as error:
        schemas.check_json_is_valid(schema, values)
    assert error.value.status_code == 400


@pytest.mark.parametrize(
    "field",
    ["remoteci_id", "state", "id", "created_at", "updated_at", "etag", "unknown"],
)
def test_put_rejects_all_fields_other_than_event(field):
    identity = Identity({"is_super_admin": True})
    with flask.Flask(__name__).test_request_context(
        json={"event": "#", field: "value"}
    ):
        flask.g.session = mock.Mock()
        with pytest.raises(dci_exc.DCIException) as error:
            api.update_event_permission.__wrapped__(identity, uuid4())
        assert error.value.status_code == 400
        flask.g.session.execute.assert_not_called()
        flask.g.session.commit.assert_not_called()


@pytest.mark.parametrize(
    "flags",
    [
        {"is_user": True},
        {"is_read_only_user": True},
        {"is_remoteci": True},
        {"is_feeder": True},
    ],
)
@pytest.mark.parametrize(
    "handler,item",
    [
        (api.create_event_permission, False),
        (api.get_event_permissions, False),
        (api.get_event_permission, True),
        (api.update_event_permission, True),
        (api.delete_event_permission, True),
    ],
)
def test_role_checks_precede_validation_and_database_access(flags, handler, item):
    with flask.Flask(__name__).test_request_context(json={}):
        flask.g.session = mock.Mock()
        args = (Identity(flags), uuid4()) if item else (Identity(flags),)
        with pytest.raises(dci_exc.Unauthorized):
            handler.__wrapped__(*args)
        assert not flask.g.session.mock_calls


@pytest.mark.parametrize("flags", [{"is_super_admin": True}, {"is_epm_user": True}])
@pytest.mark.parametrize("values", [{}, {"event": "component.#"}])
def test_put_changes_only_event_without_etag(flags, values):
    permission = models2.EventPermission(
        id=uuid4(),
        remoteci_id=uuid4(),
        event="component.created.*",
        state="inactive",
        created_at=datetime(2026, 11, 29),
        updated_at=datetime(2026, 11, 29),
    )
    before = permission.serialize()
    with flask.Flask(__name__).test_request_context(json=values):
        flask.g.session = mock.Mock()
        with mock.patch.object(api.base, "get_resource_orm", return_value=permission):
            response = api.update_event_permission.__wrapped__(
                Identity(flags), permission.id
            )
        assert response.status_code == 200
        assert response.json == {"event_permission": {**before, **values}}
        assert "ETag" not in response.headers
        if values:
            flask.g.session.commit.assert_called_once_with()
        else:
            flask.g.session.commit.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [IntegrityError("insert", {}, Exception("duplicate")), SQLAlchemyError("offline")],
)
def test_failed_commit_rolls_back(error):
    with flask.Flask(__name__).test_request_context():
        flask.g.session = mock.Mock()
        flask.g.session.commit.side_effect = error
        expected = (
            dci_exc.DCIException
            if isinstance(error, IntegrityError)
            else SQLAlchemyError
        )
        with pytest.raises(expected) as caught:
            api._commit()
        if isinstance(error, IntegrityError):
            assert caught.value.status_code == 409
        flask.g.session.rollback.assert_called_once_with()
