# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from uuid import uuid4

import pytest


@pytest.fixture(params=["repository", "organization"])
def registry(request):
    kind = request.param
    collection = "repositories" if kind == "repository" else "organizations"
    return {
        "url": f"/api/v1/github/webhooks/{collection}",
        "values": (
            {"name": "example", "organization_name": "distributedci"}
            if kind == "repository"
            else {"name": "distributedci"}
        ),
        "envelope": f"github_{kind}",
    }


@pytest.mark.parametrize("client_name", ["client_admin", "client_epm"])
def test_github_registry_crud_and_partial_uniqueness(request, client_name, registry):
    client = request.getfixturevalue(client_name)
    url = registry["url"]
    values = {**registry["values"], "secret": "caller supplied secret"}
    response = client.post(url, data=values)
    assert response.status_code == 201
    repository = response.data[registry["envelope"]]
    assert response.headers["ETag"] == repository["etag"]
    assert "secret" not in repository
    item = f"{url}/{repository['id']}"
    assert client.get(item).data[registry["envelope"]] == repository
    assert client.post(url, data={**values, "state": "inactive"}).status_code == 409
    response = client.put(
        item,
        data={"secret": "rotated", "state": "inactive"},
        headers={"If-Match": repository["etag"]},
    )
    assert response.status_code == 200
    assert response.headers["ETag"] == response.data[registry["envelope"]]["etag"]
    assert response.headers["ETag"] != repository["etag"]
    assert (
        client.delete(item, headers={"If-Match": response.headers["ETag"]}).status_code
        == 204
    )
    for method in ("GET", "PUT", "DELETE"):
        assert client.open(item, method=method, json={}).status_code == 404
    replacement = client.post(url, data=values)
    assert replacement.status_code == 201
    assert replacement.data[registry["envelope"]]["id"] != repository["id"]
    assert client.get(url).data["_meta"]["count"] == 1
    # Archived registrations can coexist with an active registration.
    archived = client.post(url, data={**values, "state": "archived"})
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
def test_github_registries_authentication(
    request, app, client_name, method, item, registry
):
    client = request.getfixturevalue(client_name) if client_name else app.test_client()
    url = registry["url"]
    path = f"{url}/{uuid4()}" if item else url
    response = client.open(path, method=method)
    assert response.status_code == 401, response.data
