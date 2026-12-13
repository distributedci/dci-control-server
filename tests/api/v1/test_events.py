# -*- coding: utf-8 -*-
#
# Copyright (C) Red Hat, Inc
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

from unittest import mock
from datetime import datetime, timezone
import socket

from dciauth.v2.headers import generate_headers
import flask
import pytest

from dci.api.v1 import events

HEARTBEAT = (
    b'{"event": "heartbeat", "timestamp": "2026-11-29T12:00:00+00:00", "data": {}}\n'
)


@pytest.fixture(autouse=True)
def utc_clock(monkeypatch):
    clock = mock.Mock()
    clock.now.return_value = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(events, "datetime", clock)
    return clock


def _hmac_headers(identity_type, resource):
    return generate_headers(
        {
            "method": "GET",
            "endpoint": "/api/v1/events",
            "params": {},
            "data": "",
            "host": "localhost",
        },
        {
            "access_key": "%s/%s" % (identity_type, resource["id"]),
            "secret_key": resource["api_secret"],
        },
    )


@pytest.fixture
def remoteci_headers(team1_remoteci):
    return _hmac_headers("remoteci", team1_remoteci)


@pytest.fixture(autouse=True)
def messaging(monkeypatch):
    producer = mock.Mock()
    monkeypatch.setattr(events.dci_kombu, "KombuProducer", lambda: producer)
    return producer


@pytest.fixture
def monotonic_clock(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    return clock


@pytest.fixture
def consumer(monkeypatch, monotonic_clock):
    consumer = mock.Mock()

    def receive(timeout):
        monotonic_clock[0] += timeout
        raise socket.timeout()

    consumer.receive.side_effect = receive
    monkeypatch.setattr(
        events.dci_kombu, "KombuEventsConsumer", mock.Mock(return_value=consumer)
    )
    return consumer


def test_events_stream_heartbeats_and_closes(
    app, remoteci_headers, team1_remoteci, consumer
):
    with app.test_client().get(
        "/api/v1/events", headers=remoteci_headers, buffered=False
    ) as response:
        assert response.status_code == 200
        assert response.is_streamed
        assert response.mimetype == "application/x-ndjson"
        assert response.headers["Cache-Control"] == "no-cache"
        assert response.headers["X-Accel-Buffering"] == "no"
        events.dci_kombu.KombuEventsConsumer.assert_called_once_with(
            team1_remoteci["id"], []
        )

        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        consumer.receive.assert_not_called()

        assert next(stream) == HEARTBEAT
        consumer.receive.assert_called_once_with(timeout=15)
        assert next(stream) == HEARTBEAT
        assert consumer.receive.call_args_list == [
            mock.call(timeout=15),
            mock.call(timeout=15),
        ]

    with pytest.raises(StopIteration):
        next(stream)
    consumer.close.assert_called()
    assert consumer.receive.call_count == 2


@pytest.mark.parametrize(
    "auth", [None, ("user1", "user1"), ("admin", "admin"), ("epm", "epm")]
)
def test_events_rejects_missing_authentication_and_users(app, auth):
    with mock.patch.object(events.dci_kombu, "KombuEventsConsumer") as consumer:
        with app.test_client().get(
            "/api/v1/events", auth=auth, buffered=False
        ) as response:
            assert response.status_code == 401
            assert response.mimetype == "application/json"
        consumer.assert_not_called()


def test_events_rejects_feeders(app, team1_feeder):
    with mock.patch.object(events.dci_kombu, "KombuEventsConsumer") as consumer:
        with app.test_client().get(
            "/api/v1/events",
            headers=_hmac_headers("feeder", team1_feeder),
            buffered=False,
        ) as response:
            assert response.status_code == 401
            assert response.mimetype == "application/json"
        consumer.assert_not_called()


def test_events_releases_request_resources_while_streaming(
    app, remoteci_headers, consumer, monkeypatch
):
    resources = {}
    events_stream = events._events_stream

    def capture_request_resources(*args):
        resources["connection"] = flask.g.session.connection()
        resources["session_close"] = mock.Mock(wraps=flask.g.session.close)
        monkeypatch.setattr(flask.g.session, "close", resources["session_close"])
        return events_stream(*args)

    monkeypatch.setattr(events, "_events_stream", capture_request_resources)

    with app.test_client().get(
        "/api/v1/events", headers=remoteci_headers, buffered=False
    ) as response:
        assert response.status_code == 200
        assert not flask.has_request_context()
        assert not flask.has_app_context()
        assert resources["connection"].closed
        resources["session_close"].assert_called_once_with()

        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        assert next(stream) == HEARTBEAT
        assert not flask.has_request_context()
        assert not flask.has_app_context()
        resources["session_close"].assert_called_once_with()
