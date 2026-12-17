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
import json
import socket
from uuid import UUID

from dciauth.v2.headers import generate_headers
import flask
import kombu
from kombu.transport import memory, virtual
import pytest

from dci import dci_config
from dci.api.v1 import events
from dci.db import models2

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


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setitem(dci_config.CONFIG, "AMQP_BROKER_URL", "memory://")
    monkeypatch.setattr(memory.Transport, "global_state", virtual.BrokerState())
    monkeypatch.setattr(memory.Channel, "queues", {})
    with kombu.Connection("memory://") as connection:
        kombu.Exchange(
            events.dci_kombu.DCI_EVENTS_EXCHANGE, type="topic", channel=connection
        ).declare()
        yield connection


@pytest.fixture
def live_consumers(monkeypatch, broker, monotonic_clock):
    consumer_class = events.dci_kombu.KombuEventsConsumer
    consumers = []

    def create_consumer(remoteci_id, patterns):
        consumer = consumer_class(remoteci_id, patterns)
        receive = consumer.receive

        def fast_receive(timeout):
            try:
                return receive(timeout=0.01)
            except socket.timeout:
                monotonic_clock[0] += timeout
                raise

        consumer.receive = fast_receive
        consumers.append(consumer)
        return consumer

    monkeypatch.setattr(events.dci_kombu, "KombuEventsConsumer", create_consumer)
    try:
        yield consumers
    finally:
        for consumer in consumers:
            consumer.close()


def _assert_event(stream, routing_key, payload):
    chunk = next(stream)
    if json.loads(chunk)["event"] == "heartbeat":
        chunk = next(stream)
    assert chunk.endswith(b"\n")
    assert chunk.count(b"\n") == 1
    assert json.loads(chunk) == {
        "event": routing_key,
        "timestamp": "2026-11-29T12:00:00+00:00",
        "data": payload,
    }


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


def test_events_loads_only_current_remoteci_active_permissions(
    app, session, remoteci_headers, team1_remoteci, team2_remoteci, consumer
):
    patterns = [
        "dci.topic.one.component.*",
        "dci.topic.*.component.created",
        "dci.topic.#",
    ]
    for pattern in patterns:
        session.add(
            models2.EventPermission(
                remoteci_id=UUID(team1_remoteci["id"]), event=pattern
            )
        )
    for remoteci, state, pattern in (
        (team1_remoteci, "inactive", "dci.topic.inactive.#"),
        (team1_remoteci, "archived", "dci.topic.archived.#"),
        (team2_remoteci, "active", "dci.topic.other.#"),
    ):
        session.add(
            models2.EventPermission(
                remoteci_id=UUID(remoteci["id"]), event=pattern, state=state
            )
        )
    session.commit()

    with app.test_client().get(
        "/api/v1/events", headers=remoteci_headers, buffered=False
    ) as response:
        assert response.status_code == 200
        remoteci_id, loaded_patterns = (
            events.dci_kombu.KombuEventsConsumer.call_args.args
        )
        assert remoteci_id == team1_remoteci["id"]
        assert set(loaded_patterns) == set(patterns)


@pytest.mark.parametrize(
    "pattern", ["dci.topic.RHEL-8.0.component.*", "dci.topic.#.component.created"]
)
def test_events_delivers_snapshot_without_database_access_between_refreshes(
    app, session, remoteci_headers, team1_remoteci, broker, live_consumers, pattern
):
    session.add(
        models2.EventPermission(remoteci_id=UUID(team1_remoteci["id"]), event=pattern)
    )
    session.commit()
    payload = {"component": {"id": "snapshot", "team_id": "private-team"}}
    routing_key = "dci.topic.RHEL-8.0.component.created"

    with app.test_client().get(
        "/api/v1/events", headers=remoteci_headers, buffered=False
    ) as response:
        assert response.status_code == 200
        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        kombu.Producer(broker, serializer="json").publish(
            payload,
            exchange=events.dci_kombu.DCI_EVENTS_EXCHANGE,
            routing_key=routing_key,
        )
        with mock.patch.object(
            app.engine, "connect", side_effect=AssertionError("SQL during streaming")
        ):
            _assert_event(stream, routing_key, payload)
        assert not flask.has_request_context()
        assert not flask.has_app_context()
    assert live_consumers[0]._closed


@pytest.mark.parametrize(
    "change", ["created", "updated", "archived", "activated", "deactivated"]
)
def test_event_permission_changes_apply_without_reconnection(
    app,
    session,
    remoteci_headers,
    team1_remoteci,
    broker,
    live_consumers,
    monotonic_clock,
    change,
):
    old_key = "dci.topic.old.component.created"
    new_key = "dci.topic.new.component.created"
    permission = None
    if change != "created":
        permission = models2.EventPermission(
            remoteci_id=UUID(team1_remoteci["id"]),
            event=old_key,
            state="inactive" if change == "activated" else "active",
        )
        session.add(permission)
        session.commit()

    with app.test_client().get(
        "/api/v1/events", headers=remoteci_headers, buffered=False
    ) as response:
        assert response.status_code == 200
        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        consumer = live_consumers[0]
        queue = consumer._consumer.queues[0]

        if change == "created":
            session.add(
                models2.EventPermission(
                    remoteci_id=UUID(team1_remoteci["id"]), event=new_key
                )
            )
        elif change == "updated":
            permission.event = new_key
        elif change == "archived":
            permission.state = "archived"
        elif change == "deactivated":
            permission.state = "inactive"
        else:
            permission.state = "active"
        session.commit()

        monotonic_clock[0] = 15
        assert next(stream) == HEARTBEAT
        assert len(live_consumers) == 1
        assert consumer._consumer.queues[0] is queue
        expected = (
            None
            if change in ("archived", "deactivated")
            else (old_key if change == "activated" else new_key)
        )
        assert consumer._event_patterns == ({expected} if expected else set())
        producer = kombu.Producer(broker, serializer="json")
        for key in (old_key, new_key):
            producer.publish(
                {"key": key},
                exchange=events.dci_kombu.DCI_EVENTS_EXCHANGE,
                routing_key=key,
            )
        if expected:
            _assert_event(stream, expected, {"key": expected})
        else:
            assert next(stream) == HEARTBEAT
        assert queue.get(no_ack=True) is None
    assert consumer._closed


def test_all_open_streams_refresh_their_own_bindings(
    app,
    session,
    remoteci_headers,
    team1_remoteci,
    broker,
    live_consumers,
    monotonic_clock,
):
    responses = []
    try:
        for _ in range(2):
            responses.append(
                app.test_client().get(
                    "/api/v1/events", headers=remoteci_headers, buffered=False
                )
            )
        streams = [iter(response.response) for response in responses]
        for stream in streams:
            assert next(stream) == HEARTBEAT
        session.add(
            models2.EventPermission(
                remoteci_id=UUID(team1_remoteci["id"]),
                event="dci.topic.one.component.*",
            )
        )
        session.commit()

        monotonic_clock[0] = 15
        assert next(streams[0]) == HEARTBEAT
        assert live_consumers[0]._event_patterns == {"dci.topic.one.component.*"}
        assert not live_consumers[1]._event_patterns
        assert next(streams[1]) == HEARTBEAT

        key = "dci.topic.one.component.created"
        producer = kombu.Producer(broker, serializer="json")
        producer.publish(
            {"new_permission": True},
            exchange=events.dci_kombu.DCI_EVENTS_EXCHANGE,
            routing_key=key,
        )
        for stream in streams:
            _assert_event(stream, key, {"new_permission": True})
        responses[0].close()
        assert live_consumers[0]._closed
        assert not live_consumers[1]._closed
        producer.publish(
            {"still_open": True},
            exchange=events.dci_kombu.DCI_EVENTS_EXCHANGE,
            routing_key=key,
        )
        _assert_event(streams[1], key, {"still_open": True})
    finally:
        for response in responses:
            response.close()
