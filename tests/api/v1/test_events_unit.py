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

import json
import socket
from datetime import datetime, timedelta, timezone
from unittest import mock
from uuid import uuid4

from amqp.exceptions import ResourceLocked
import flask
import pytest

from dci.api.v1 import events
from dci.common import exceptions as dci_exc
from dci.identity import Identity

HEARTBEAT = (
    '{"event": "heartbeat", "timestamp": "2026-11-29T12:00:00+00:00", "data": {}}\n'
)


@pytest.fixture(autouse=True)
def monotonic_clock(monkeypatch):
    monkeypatch.setattr(events, "monotonic", lambda: 0)


@pytest.fixture(autouse=True)
def utc_clock(monkeypatch):
    clock = mock.Mock()
    clock.now.return_value = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(events, "datetime", clock)
    return clock


@pytest.fixture
def event_message():
    return {
        "component": {"id": str(uuid4()), "topic_id": str(uuid4()), "team_id": None},
        "timestamp": "2026-11-29T12:00:00+00:00",
    }


@pytest.fixture
def request_session():
    session = mock.Mock()
    session.execute.return_value.scalars.return_value.all.return_value = [
        "topic.*.component.created"
    ]
    return session


@pytest.mark.parametrize("timestamp", [None, "2026-11-28T12:00:00+00:00"])
def test_messages_are_single_json_lines_without_mutating_payload(timestamp):
    data = {
        "text": 'first line\nsecond line\r\n"quoted" é',
        "event": "payload event",
        "data": {"nested": True},
    }
    message = dict(data)
    if timestamp is not None:
        message["timestamp"] = timestamp
    original_message = message.copy()
    consumer = mock.Mock()
    consumer.receive.return_value = (message, "topic.example.component.created")
    stream = events._events_stream(consumer)
    try:
        chunks = [next(stream), next(stream)]
        assert len("".join(chunks).splitlines()) == 2
        assert all(chunk.endswith("\n") for chunk in chunks)
        assert json.loads(chunks[1]) == {
            "event": "topic.example.component.created",
            "timestamp": timestamp or "2026-11-29T12:00:00+00:00",
            "data": data,
        }
        assert message == original_message
    finally:
        stream.close()
    consumer.close.assert_called_once_with()


@pytest.mark.parametrize("delivered", [True, False])
def test_heartbeats_continue_during_event_traffic(
    monkeypatch, event_message, delivered, utc_clock
):
    clock = [0]
    consumer = mock.Mock()
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    routing_key = f"topic.{event_message['component']['topic_id']}.component.created"

    def receive(timeout):
        clock[0] += 5
        utc_clock.now.return_value += timedelta(seconds=5)
        return (event_message, routing_key) if delivered else None

    consumer.receive.side_effect = receive
    stream = events._events_stream(consumer)
    try:
        assert next(stream) == HEARTBEAT
        consumer.receive.assert_not_called()
        if delivered:
            for _ in range(2):
                chunk = next(stream)
                assert chunk.endswith("\n")
                assert chunk.count("\n") == 1
                assert json.loads(chunk) == {
                    "event": routing_key,
                    "timestamp": event_message["timestamp"],
                    "data": {"component": event_message["component"]},
                }
        assert next(stream) == (
            '{"event": "heartbeat", "timestamp": "2026-11-29T12:00:15+00:00", "data": {}}\n'
        )
        assert utc_clock.now.call_args_list == [
            mock.call(timezone.utc),
            mock.call(timezone.utc),
        ]
        assert clock[0] == 15
        assert consumer.receive.call_args_list == [
            mock.call(timeout=15),
            mock.call(timeout=10),
            mock.call(timeout=5),
        ]
        if delivered:
            # The receive at the deadline is retained until after the heartbeat.
            assert json.loads(next(stream))["event"] == routing_key
            assert consumer.receive.call_count == 3
    finally:
        stream.close()
    consumer.close.assert_called_once_with()
    with pytest.raises(StopIteration):
        next(stream)


def test_heartbeats_continue_on_receive_timeout(monkeypatch, utc_clock):
    clock = [0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    consumer = mock.Mock()

    def receive(timeout):
        clock[0] += timeout
        utc_clock.now.return_value += timedelta(seconds=timeout)
        raise socket.timeout()

    consumer.receive.side_effect = receive
    stream = events._events_stream(consumer)
    try:
        for heartbeat in (
            HEARTBEAT,
            '{"event": "heartbeat", "timestamp": "2026-11-29T12:00:15+00:00", "data": {}}\n',
            '{"event": "heartbeat", "timestamp": "2026-11-29T12:00:30+00:00", "data": {}}\n',
        ):
            assert next(stream) == heartbeat
        assert clock[0] == 30
    finally:
        stream.close()
    consumer.close.assert_called_once_with()


def test_stream_failure_closes_consumer(caplog):
    consumer = mock.Mock()
    consumer.receive.side_effect = OSError("broker disconnected")
    stream = events._events_stream(consumer)
    assert next(stream) == HEARTBEAT
    with pytest.raises(StopIteration):
        next(stream)
    consumer.close.assert_called_once_with()
    assert "Error while streaming events" in caplog.text


@pytest.mark.parametrize("invalid", [float("nan"), object()])
def test_unserializable_message_does_not_end_stream(event_message, invalid, caplog):
    event_message["component"]["data"] = invalid
    consumer = mock.Mock()
    consumer.receive.side_effect = [
        (event_message, "topic.example.component.created"),
        OSError("stop"),
    ]
    stream = events._events_stream(consumer)
    assert next(stream) == HEARTBEAT
    with pytest.raises(StopIteration):
        next(stream)
    assert consumer.receive.call_count == 2
    assert "Ignoring malformed event message" in caplog.text
    consumer.close.assert_called_once_with()


@pytest.mark.parametrize("error", [ResourceLocked("queue in use"), OSError("offline")])
def test_consumer_startup_errors_precede_stream(request_session, error):
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with mock.patch.object(events.dci_kombu, "KombuEventsConsumer") as consumer:
            consumer.return_value.open.side_effect = error
            with pytest.raises(dci_exc.DCIException) as caught:
                events.get_events.__wrapped__(identity)
            assert caught.value.status_code == 503
            consumer.assert_called_once_with(identity.id, [])
            consumer.return_value.receive.assert_not_called()


@pytest.mark.parametrize(
    "flags",
    [
        {"is_user": True},
        {"is_super_admin": True},
        {"is_epm_user": True},
        {"is_feeder": True},
    ],
)
def test_other_identities_are_rejected_before_consumer_creation(flags, request_session):
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with pytest.raises(dci_exc.Unauthorized):
            events.get_events.__wrapped__(Identity(flags))
    request_session.execute.assert_not_called()


def test_stream_opens_without_event_bindings(request_session, monkeypatch):
    request_session.execute.return_value.scalars.return_value.all.return_value = []
    clock = [0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    consumer = mock.Mock()

    def receive(timeout):
        clock[0] += timeout
        raise socket.timeout()

    consumer.receive.side_effect = receive
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with mock.patch.object(
            events.dci_kombu, "KombuEventsConsumer", return_value=consumer
        ) as factory:
            response = events.get_events.__wrapped__(identity)
        factory.assert_called_once_with(identity.id, [])
    try:
        assert response.status_code == 200
        assert response.mimetype == "application/x-ndjson"
        assert response.headers["Cache-Control"] == "no-cache"
        assert response.headers["X-Accel-Buffering"] == "no"
        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        assert next(stream) == HEARTBEAT
        request_session.execute.assert_not_called()
    finally:
        response.close()


def test_same_remoteci_can_open_independent_streams(
    event_message, request_session, monkeypatch
):
    monkeypatch.setattr(events, "monotonic", lambda: 0)
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    consumers = [mock.Mock(), mock.Mock()]
    routing_key = f"topic.{event_message['component']['topic_id']}.component.created"
    for consumer in consumers:
        consumer.receive.return_value = (event_message, routing_key)
    app = flask.Flask(__name__)
    responses = []
    with mock.patch.object(
        events.dci_kombu, "KombuEventsConsumer", side_effect=consumers
    ) as consumer_factory:
        try:
            for _ in consumers:
                with app.test_request_context():
                    flask.g.session = request_session
                    responses.append(events.get_events.__wrapped__(identity))
            assert consumer_factory.call_args_list == [
                mock.call(identity.id, []),
                mock.call(identity.id, []),
            ]
            streams = [iter(response.response) for response in responses]
            for response, consumer, stream in zip(responses, consumers, streams):
                assert response.status_code == 200
                consumer.open.assert_called_once_with()
                assert next(stream) == HEARTBEAT
                assert json.loads(next(stream)) == {
                    "event": routing_key,
                    "timestamp": event_message["timestamp"],
                    "data": {"component": event_message["component"]},
                }

            responses[0].close()
            consumers[0].close.assert_called()
            consumers[1].close.assert_not_called()
            with pytest.raises(StopIteration):
                next(streams[0])
            assert json.loads(next(streams[1])) == {
                "event": routing_key,
                "timestamp": event_message["timestamp"],
                "data": {"component": event_message["component"]},
            }
        finally:
            for response in responses:
                response.close()
    consumers[1].close.assert_called()


def test_response_closes_consumer_even_when_not_iterated(request_session):
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    with mock.patch.object(events.dci_kombu, "KombuEventsConsumer") as consumer:
        with flask.Flask(__name__).test_request_context():
            flask.g.session = request_session
            response = events.get_events.__wrapped__(identity)
        response.close()
        consumer.return_value.close.assert_called_once_with()
        consumer.return_value.receive.assert_not_called()
