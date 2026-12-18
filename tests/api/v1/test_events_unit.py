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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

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
        "dci.topic.#.component.created"
    ]
    return session


@pytest.fixture(autouse=True)
def session_factory(monkeypatch):
    factory = mock.MagicMock()
    session = factory.return_value.__enter__.return_value
    session.execute.return_value.scalars.return_value.all.return_value = [
        "dci.topic.#.component.created"
    ]
    monkeypatch.setattr(events, "sessionmaker", mock.Mock(return_value=factory))
    return factory


@pytest.mark.parametrize("timestamp", [None, "2026-11-28T12:00:00+00:00"])
def test_messages_are_single_json_lines_without_mutating_payload(
    session_factory, timestamp
):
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
    consumer.receive.return_value = (message, "dci.topic.example.component.created")
    stream = events._events_stream(consumer, str(uuid4()), session_factory)
    try:
        chunks = [next(stream), next(stream)]
        assert len("".join(chunks).splitlines()) == 2
        assert all(chunk.endswith("\n") for chunk in chunks)
        assert json.loads(chunks[1]) == {
            "event": "dci.topic.example.component.created",
            "timestamp": timestamp or "2026-11-29T12:00:00+00:00",
            "data": data,
        }
        assert message == original_message
    finally:
        stream.close()
    consumer.close.assert_called_once_with()


@pytest.mark.parametrize("delivered", [True, False])
def test_heartbeats_continue_during_event_traffic(
    monkeypatch, event_message, delivered, utc_clock, session_factory
):
    clock = [0]
    consumer = mock.Mock()
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    routing_key = "dci.topic.RHEL-8.0.component.created"

    def receive(timeout):
        clock[0] += 5
        utc_clock.now.return_value += timedelta(seconds=5)
        return (event_message, routing_key) if delivered else None

    consumer.receive.side_effect = receive
    stream = events._events_stream(consumer, str(uuid4()), session_factory)
    try:
        assert next(stream) == HEARTBEAT
        consumer.receive.assert_not_called()
        session_factory.assert_not_called()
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
        session_factory.assert_called_once_with()
        consumer.update_bindings.assert_called_once_with(
            ["dci.topic.#.component.created"]
        )
        if delivered:
            # The receive at the deadline is retained until after the heartbeat.
            assert json.loads(next(stream))["event"] == routing_key
            assert consumer.receive.call_count == 3
    finally:
        stream.close()
    consumer.close.assert_called_once_with()
    with pytest.raises(StopIteration):
        next(stream)


def test_heartbeats_continue_on_receive_timeout(
    monkeypatch, utc_clock, session_factory
):
    clock = [0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    consumer = mock.Mock()

    def receive(timeout):
        clock[0] += timeout
        utc_clock.now.return_value += timedelta(seconds=timeout)
        raise socket.timeout()

    consumer.receive.side_effect = receive
    stream = events._events_stream(consumer, str(uuid4()), session_factory)
    try:
        for heartbeat in (
            HEARTBEAT,
            '{"event": "heartbeat", "timestamp": "2026-11-29T12:00:15+00:00", "data": {}}\n',
            '{"event": "heartbeat", "timestamp": "2026-11-29T12:00:30+00:00", "data": {}}\n',
        ):
            assert next(stream) == heartbeat
        assert clock[0] == 30
        assert session_factory.call_count == 2
        assert consumer.update_bindings.call_count == 2
    finally:
        stream.close()
    consumer.close.assert_called_once_with()


def test_stream_failure_closes_consumer(caplog, session_factory):
    consumer = mock.Mock()
    consumer.receive.side_effect = OSError("broker disconnected")
    stream = events._events_stream(consumer, str(uuid4()), session_factory)
    assert next(stream) == HEARTBEAT
    with pytest.raises(StopIteration):
        next(stream)
    consumer.close.assert_called_once_with()
    assert "Error while streaming events" in caplog.text


@pytest.mark.parametrize("invalid", [float("nan"), object()])
def test_unserializable_message_does_not_end_stream(
    event_message, invalid, caplog, session_factory
):
    event_message["component"]["data"] = invalid
    consumer = mock.Mock()
    consumer.receive.side_effect = [
        (event_message, "dci.topic.example.component.created"),
        OSError("stop"),
    ]
    stream = events._events_stream(consumer, str(uuid4()), session_factory)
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
            consumer.assert_called_once_with(
                identity.id, ["dci.topic.#.component.created"]
            )
            consumer.return_value.receive.assert_not_called()


def test_permission_load_failure_precedes_consumer_creation(request_session):
    request_session.execute.side_effect = SQLAlchemyError("database unavailable")
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with mock.patch.object(events.dci_kombu, "KombuEventsConsumer") as consumer:
            with pytest.raises(dci_exc.DCIException) as caught:
                events.get_events.__wrapped__(identity)
    assert caught.value.status_code == 503
    consumer.assert_not_called()


@pytest.mark.parametrize(
    "flags",
    [
        {"is_user": True},
        {"is_super_admin": True},
        {"is_epm_user": True},
        {"is_feeder": True},
    ],
)
def test_other_identities_are_rejected_before_loading_permissions(
    flags, request_session
):
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with pytest.raises(dci_exc.Unauthorized):
            events.get_events.__wrapped__(Identity(flags))
    request_session.execute.assert_not_called()


@pytest.mark.parametrize(
    "patterns", [["dci.topic.#"], ["dci.topic.*.job.*", "dci.topic.example.#"]]
)
def test_messages_between_refreshes_do_not_access_database(
    request_session, patterns, session_factory, monkeypatch
):
    monkeypatch.setattr(events, "monotonic", lambda: 0)
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    request_session.execute.return_value.scalars.return_value.all.return_value = (
        patterns
    )
    consumer = mock.Mock()
    consumer.receive.side_effect = [
        ({"generic": True}, "dci.topic.example.job.created"),
        OSError("stop"),
    ]
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with mock.patch.object(
            events.dci_kombu, "KombuEventsConsumer", return_value=consumer
        ) as factory:
            response = events.get_events.__wrapped__(identity)
        factory.assert_called_once_with(identity.id, patterns)
    assert not flask.has_request_context()
    request_session.execute.assert_called_once()
    request_session.execute.side_effect = AssertionError("SQL access during streaming")
    try:
        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        assert json.loads(next(stream)) == {
            "event": "dci.topic.example.job.created",
            "timestamp": "2026-11-29T12:00:00+00:00",
            "data": {"generic": True},
        }
        with pytest.raises(StopIteration):
            next(stream)
        request_session.execute.assert_called_once()
        session_factory.assert_not_called()
    finally:
        response.close()


def test_no_permissions_opens_heartbeat_stream(
    request_session, monkeypatch, session_factory
):
    request_session.execute.return_value.scalars.return_value.all.return_value = []
    refresh_session = session_factory.return_value.__enter__.return_value
    refresh_session.execute.return_value.scalars.return_value.all.return_value = []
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
        request_session.execute.assert_called_once()
        session_factory.assert_called_once_with()
        consumer.update_bindings.assert_called_once_with([])
    finally:
        response.close()


def test_same_remoteci_can_open_independent_streams(
    event_message, request_session, monkeypatch
):
    monkeypatch.setattr(events, "monotonic", lambda: 0)
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    consumers = [mock.Mock(), mock.Mock()]
    routing_key = "dci.topic.RHEL-8.0.component.created"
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
                mock.call(identity.id, ["dci.topic.#.component.created"]),
                mock.call(identity.id, ["dci.topic.#.component.created"]),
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


def test_refresh_uses_fresh_sessions_outside_flask_context(
    request_session, session_factory, monkeypatch
):
    clock = [0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    patterns = [["dci.topic.one.#"], []]
    sessions = [Session(), Session()]
    for session, current_patterns in zip(sessions, patterns):
        session.execute = mock.Mock()
        session.execute.return_value.scalars.return_value.all.return_value = (
            current_patterns
        )
        session.close = mock.Mock(wraps=session.close)
    session_factory.side_effect = sessions
    consumer = mock.Mock()
    updates = []

    def update_bindings(current_patterns):
        assert not flask.has_request_context()
        assert not flask.has_app_context()
        sessions[len(updates)].close.assert_called_once_with()
        updates.append(current_patterns)

    def receive(timeout):
        for session in sessions[: len(updates)]:
            session.close.assert_called_once_with()
        clock[0] += timeout
        raise socket.timeout()

    consumer.update_bindings.side_effect = update_bindings
    consumer.receive.side_effect = receive
    identity = Identity({"id": str(uuid4()), "is_remoteci": True})
    with flask.Flask(__name__).test_request_context():
        flask.g.session = request_session
        with mock.patch.object(
            events.dci_kombu, "KombuEventsConsumer", return_value=consumer
        ):
            response = events.get_events.__wrapped__(identity)
        events.sessionmaker.assert_called_once_with(
            bind=request_session.get_bind.return_value
        )
    request_session.execute.side_effect = AssertionError("Request session reused")
    try:
        stream = iter(response.response)
        assert next(stream) == HEARTBEAT
        session_factory.assert_not_called()
        for index, session in enumerate(sessions, start=1):
            assert next(stream) == HEARTBEAT
            assert session_factory.call_count == index
            session.close.assert_called_once_with()
            session.execute.assert_called_once()
            query = session.execute.call_args.args[0]
            assert identity.id in query.compile().params.values()
        assert updates == patterns
        assert clock[0] == 30
        request_session.execute.assert_called_once()
    finally:
        response.close()


@pytest.mark.parametrize("failure_stage", ["session", "query", "bindings"])
def test_refresh_failure_closes_stream(
    session_factory, monkeypatch, caplog, failure_stage
):
    clock = [0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    consumer = mock.Mock()
    session_context = session_factory.return_value
    session = session_context.__enter__.return_value
    if failure_stage == "session":
        session_factory.side_effect = SQLAlchemyError("database unavailable")
    elif failure_stage == "query":
        session.execute.side_effect = SQLAlchemyError("database unavailable")
    else:
        consumer.update_bindings.side_effect = OSError("broker disconnected")

    stream = events._events_stream(consumer, str(uuid4()), session_factory)
    assert next(stream) == HEARTBEAT
    clock[0] = 15
    with pytest.raises(StopIteration):
        next(stream)
    if failure_stage != "session":
        session_context.__exit__.assert_called_once()
    if failure_stage != "bindings":
        consumer.update_bindings.assert_not_called()
    consumer.receive.assert_not_called()
    consumer.close.assert_called_once_with()
    assert "Error while streaming events" in caplog.text


def test_historical_invalid_permissions_are_skipped(request_session, caplog):
    patterns = [
        "dci.topic.#",
        "é" * 127 + "x",
        " dci.topic.* ",
        "x" * 256,
        "é" * 128,
        "",
        None,
        "\ud800",
    ]
    request_session.execute.return_value.scalars.return_value.all.return_value = (
        patterns
    )
    assert events._load_event_patterns(request_session, str(uuid4())) == patterns[:3]
    assert (
        sum("Ignoring invalid event permission" in r.message for r in caplog.records)
        == 5
    )


def test_receive_crossing_deadline_retains_message_after_permission_revocation(
    monkeypatch, session_factory, event_message
):
    clock = [0]
    monkeypatch.setattr(events, "monotonic", lambda: clock[0])
    session_factory.return_value.__enter__.return_value.execute.return_value.scalars.return_value.all.return_value = (
        []
    )
    consumer = mock.Mock()
    key = "dci.topic.one.component.created"

    def receive(timeout):
        clock[0] = 16
        return event_message, key

    consumer.receive.side_effect = receive
    stream = events._events_stream(consumer, str(uuid4()), session_factory)
    try:
        assert next(stream) == HEARTBEAT
        assert next(stream) == HEARTBEAT
        consumer.update_bindings.assert_called_once_with([])
        session_factory.return_value.__exit__.assert_called_once()
        assert json.loads(next(stream))["event"] == key
        consumer.receive.assert_called_once_with(timeout=15)
    finally:
        stream.close()
    consumer.close.assert_called_once_with()
