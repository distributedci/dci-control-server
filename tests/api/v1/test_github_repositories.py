# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from uuid import uuid4

import pytest

URL = "/api/v1/github/webhooks/repositories"


@pytest.mark.parametrize("client_name", ["client_admin", "client_epm"])
def test_github_repository_crud_and_partial_uniqueness(request, client_name):
    client = request.getfixturevalue(client_name)
    values = {"repository_id": 12345, "secret": "caller supplied secret"}
    response = client.post(URL, data=values)
    assert response.status_code == 201
    assert "ETag" not in response.headers
    repository = response.data["github_repository"]
    assert "secret" not in repository
    item = f"{URL}/{repository['id']}"
    assert client.get(item).data["github_repository"] == repository
    assert client.post(URL, data={**values, "state": "inactive"}).status_code == 409
    assert (
        client.put(item, data={"secret": "rotated", "state": "inactive"}).status_code
        == 200
    )
    assert client.delete(item).status_code == 204
    for method in ("GET", "PUT", "DELETE"):
        assert client.open(item, method=method, json={}).status_code == 404
    replacement = client.post(URL, data=values)
    assert replacement.status_code == 201
    assert replacement.data["github_repository"]["id"] != repository["id"]
    assert client.get(URL).data["_meta"]["count"] == 1
    # Archived registrations can coexist with an active registration.
    archived = client.post(URL, data={**values, "state": "archived"})
    assert archived.status_code == 201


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
def test_github_repositories_authentication(request, app, client_name, method, item):
    client = request.getfixturevalue(client_name) if client_name else app.test_client()
    path = f"{URL}/{uuid4()}" if item else URL
    response = client.open(path, method=method)
    assert response.status_code == 401, response.data
