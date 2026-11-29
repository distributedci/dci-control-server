# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime
from uuid import UUID, uuid4

from freezegun import freeze_time
import pytest
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from dci.db import models2

URL = "/api/v1/event_permissions"


@pytest.fixture
def event_permission(client_admin, team1_remoteci):
    response = client_admin.post(
        URL,
        data={"remoteci_id": team1_remoteci["id"], "event": "component.created.*"},
    )
    assert response.status_code == 201
    return response.data["event_permission"]


@pytest.mark.parametrize("client_name", ["client_admin", "client_epm"])
def test_event_permission_crud(request, client_name, team1_remoteci):
    client = request.getfixturevalue(client_name)
    payload = {
        "remoteci_id": team1_remoteci["id"],
        "event": "component.created.*",
        "state": "inactive",
    }
    with freeze_time("2026-11-29 12:00:00"):
        response = client.post(URL, data=payload)
    assert response.status_code == 201
    assert "ETag" not in response.headers
    permission = response.data["event_permission"]
    assert set(permission) == {
        "id",
        "remoteci_id",
        "event",
        "state",
        "created_at",
        "updated_at",
    }
    assert UUID(permission["id"])
    assert permission.items() >= payload.items()
    assert datetime.fromisoformat(permission["created_at"]) == datetime(
        2026, 11, 29, 12
    )
    assert permission["updated_at"] == permission["created_at"]
    item_url = f"{URL}/{permission['id']}"
    assert client.get(item_url).data["event_permission"] == permission

    with freeze_time("2026-11-29 12:01:00"):
        response = client.put(item_url, data={"event": "component.#"})
    assert response.status_code == 200
    assert "ETag" not in response.headers
    updated = response.data["event_permission"]
    assert updated == {
        **permission,
        "event": "component.#",
        "updated_at": "2026-11-29T12:01:00",
    }
    assert client.put(item_url, json={}).data["event_permission"] == updated
    assert client.get(URL).data == {
        "event_permissions": [updated],
        "_meta": {"count": 1},
    }
    assert client.delete(item_url).status_code == 204
    assert client.get(URL).data["_meta"]["count"] == 0
    for method in ("GET", "PUT", "DELETE"):
        assert client.open(item_url, method=method, json={}).status_code == 404
    assert client.post(URL, data={**payload, "event": "component.#"}).status_code == 201


@pytest.mark.parametrize(
    "client_name",
    [
        None,
        "client_user1",
        "client_rh_employee",
        "hmac_client_team1",
        "hmac_client_feeder",
    ],
)
@pytest.mark.parametrize(
    "method,item",
    [("POST", False), ("GET", False), ("GET", True), ("PUT", True), ("DELETE", True)],
)
def test_event_permissions_reject_other_identities(
    request, app, event_permission, client_name, method, item
):
    client = request.getfixturevalue(client_name) if client_name else app.test_client()
    url = f"{URL}/{event_permission['id']}" if item else URL
    assert client.open(url, method=method, data={"event": None}).status_code == 401


def test_event_permissions_uniqueness_and_rollback(
    client_admin, event_permission, team2_remoteci
):
    payload = {
        "remoteci_id": event_permission["remoteci_id"],
        "event": event_permission["event"],
    }
    assert (
        client_admin.post(URL, data={**payload, "state": "inactive"}).status_code == 409
    )
    second = client_admin.post(URL, data={**payload, "event": "#"}).data[
        "event_permission"
    ]
    item_url = f"{URL}/{second['id']}"
    assert (
        client_admin.put(item_url, data={"event": payload["event"]}).status_code == 409
    )
    assert client_admin.get(item_url).data["event_permission"]["event"] == "#"
    assert (
        client_admin.post(
            URL, data={**payload, "remoteci_id": team2_remoteci["id"]}
        ).status_code
        == 201
    )
    assert client_admin.get(f"{URL}/{event_permission['id']}").status_code == 200


def test_event_permissions_filter_sort_and_paginate(
    client_admin, team1_remoteci, team2_remoteci
):
    for remoteci in (team1_remoteci, team2_remoteci):
        for event in ("component.created.*", "component.updated.*", "#"):
            assert (
                client_admin.post(
                    URL, data={"remoteci_id": remoteci["id"], "event": event}
                ).status_code
                == 201
            )
    response = client_admin.get(
        f"{URL}?where=remoteci_id:{team1_remoteci['id']}&sort=event&limit=1&offset=1"
    )
    assert response.status_code == 200
    assert response.data["_meta"]["count"] == 3
    assert [p["event"] for p in response.data["event_permissions"]] == [
        "component.created.*"
    ]
    assert client_admin.get(f"{URL}?sort=unknown").status_code == 400
    assert client_admin.get(f"{URL}?where=unknown:value").status_code == 400


def test_event_permission_requires_existing_unarchived_remoteci(
    client_admin, team1_remoteci, session
):
    payload = {"remoteci_id": str(uuid4()), "event": "component.created.*"}
    assert client_admin.post(URL, data=payload).status_code == 404
    remoteci = session.get(models2.Remoteci, UUID(team1_remoteci["id"]))
    remoteci.state = "archived"
    session.commit()
    assert (
        client_admin.post(
            URL, data={**payload, "remoteci_id": team1_remoteci["id"]}
        ).status_code
        == 404
    )


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_missing_event_permission(client_admin, method):
    assert (
        client_admin.open(
            f"{URL}/{uuid4()}", method=method, data={"event": "#"}
        ).status_code
        == 404
    )


def test_database_enforces_uniqueness_and_remoteci_cascade(event_permission, session):
    remoteci_id = UUID(event_permission["remoteci_id"])
    session.add(
        models2.EventPermission(
            remoteci_id=remoteci_id, event=event_permission["event"]
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    permission_id = UUID(event_permission["id"])
    assert session.get(models2.EventPermission, permission_id).state == "active"
    session.execute(delete(models2.Remoteci).where(models2.Remoteci.id == remoteci_id))
    session.commit()
    assert session.get(models2.EventPermission, permission_id) is None
