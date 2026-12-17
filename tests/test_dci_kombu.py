# -*- coding: utf-8 -*-
#
# Copyright Red Hat, Inc.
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

from pathlib import Path
import runpy
import socket
from uuid import UUID, uuid4

from freezegun import freeze_time
from amqp.exceptions import MessageNacked, NotFound
import kombu
from kombu.transport import memory, virtual
import mock
import pytest

from dci import dci_config, dci_kombu


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setitem(dci_config.CONFIG, "AMQP_BROKER_URL", "memory://")
    monkeypatch.setattr(memory.Transport, "global_state", virtual.BrokerState())
    monkeypatch.setattr(memory.Channel, "queues", {})
    with kombu.Connection("memory://") as connection:
        yield connection


@pytest.fixture
def increment_counter(monkeypatch):
    counter = mock.Mock()
    monkeypatch.setattr(dci_kombu.metrics, "increment_counter", counter)
    return counter


@pytest.fixture
def producer(broker, increment_counter):
    producer = dci_kombu.KombuProducer()
    yield producer
    producer.close()


@pytest.fixture
def init_rabbitmq():
    script = Path(__file__).resolve().parents[1] / "bin" / "dci-rabbitmq-init"
    return runpy.run_path(str(script))["main"]


def test_init_declares_durable_topic_exchanges_and_can_be_repeated(
    broker, init_rabbitmq
):
    assert init_rabbitmq() == 0
    assert init_rabbitmq() == 0

    for name in (dci_kombu.DCI_WORKERS_EXCHANGE, dci_kombu.DCI_EVENTS_EXCHANGE):
        exchange = broker.default_channel.state.exchanges[name]
        assert exchange["type"] == "topic"
        assert exchange["durable"] is True


@freeze_time("2026-11-29 12:00:00")
def test_events_and_workers_receive_separate_json_messages(
    broker, producer, init_rabbitmq
):
    assert init_rabbitmq() == 0
    events_queue = kombu.Queue(
        "test_events",
        exchange=producer._events_exchange,
        routing_key="dci.jobs.*",
        channel=broker,
    )
    events_queue.declare()
    workers_queue = kombu.Queue(dci_kombu.QUEUE_JOBS_CREATED_ANALYTICS, channel=broker)

    producer.publish_events({"job_id": "event-job"}, dci_kombu.RK_JOBS_CREATED)

    event = events_queue.get(no_ack=True)
    assert event is not None
    assert event.content_type == "application/json"
    assert event.payload == {
        "job_id": "event-job",
        "timestamp": "2026-11-29T12:00:00+00:00",
    }
    assert event.headers == {"routing_key": dci_kombu.RK_JOBS_CREATED}
    assert event.delivery_info["routing_key"] == dci_kombu.RK_JOBS_CREATED
    assert event.delivery_info["exchange"] == dci_kombu.DCI_EVENTS_EXCHANGE
    assert event.properties["delivery_mode"] == 2
    assert workers_queue.get(no_ack=True) is None

    producer.publish_jobs_created({"job_id": "worker-job"})

    worker_message = workers_queue.get(no_ack=True)
    assert worker_message is not None
    assert worker_message.payload["job_id"] == "worker-job"
    assert events_queue.get(no_ack=True) is None


@pytest.mark.parametrize("failure_stage", ["connection", "publication"])
def test_publish_events_counts_transport_errors(
    producer, increment_counter, failure_stage, caplog
):
    error = OSError("RabbitMQ unavailable")
    if failure_stage == "connection":
        target = producer._connection
        method = "channel"
    else:
        producer._producer = mock.Mock()
        target = producer._producer
        method = "publish"

    with mock.patch.object(target, method, side_effect=error):
        result = producer.publish_events({"job_id": "event-job"}, "dci.jobs.created")

    assert result is None
    increment_counter.assert_called_once_with(dci_kombu.METRIC_MESSAGES_FAILED)
    assert any(record.exc_info for record in caplog.records)


@pytest.mark.parametrize("failure_stage", ["connection", "publication"])
def test_publish_events_can_raise_after_counting_failure(
    producer, increment_counter, failure_stage
):
    error = OSError("RabbitMQ unavailable")
    if failure_stage == "connection":
        target, method = producer._connection, "channel"
    else:
        producer._producer = mock.Mock()
        target, method = producer._producer, "publish"
    with mock.patch.object(target, method, side_effect=error):
        with pytest.raises(OSError) as caught:
            producer.publish_events(
                {}, "github.distributedci.example.push", raise_on_error=True
            )
    assert caught.value is error
    increment_counter.assert_called_once_with(dci_kombu.METRIC_MESSAGES_FAILED)


def test_publish_events_counts_successful_publication(producer, increment_counter):
    producer._producer = mock.Mock()

    result = producer.publish_events({"job_id": "event-job"}, "dci.jobs.created")

    assert result is producer._producer.publish.return_value
    increment_counter.assert_called_once_with(dci_kombu.METRIC_MESSAGES_SENT)


def test_init_reports_exchange_declaration_failure(broker, init_rabbitmq):
    with mock.patch.object(
        kombu.Exchange, "declare", side_effect=OSError("RabbitMQ unavailable")
    ):
        assert init_rabbitmq() == 1


def test_events_consumer_declares_temporary_queue(broker, init_rabbitmq):
    init_rabbitmq()
    remoteci_id = str(uuid4())
    patterns = ["dci.topic.*.component.created", "dci.topic.example.component.*"]
    consumer = dci_kombu.KombuEventsConsumer(remoteci_id, patterns)
    try:
        consumer.open()
        queue = consumer._consumer.queues[0]
        queue_remoteci_id, stream_id, suffix = queue.name.split(".")
        assert queue_remoteci_id == remoteci_id
        assert UUID(stream_id).version == 4
        assert suffix == "queue"
        assert {binding.routing_key for binding in queue.bindings} == set(patterns)
        assert {binding.exchange.name for binding in queue.bindings} == {
            dci_kombu.DCI_EVENTS_EXCHANGE
        }
        assert queue.durable is False
        assert queue.exclusive is True
        assert queue.auto_delete is True
        assert consumer._consumer.no_ack is True
        assert consumer._consumer.accept == {"application/json"}
    finally:
        consumer.close()


@pytest.mark.parametrize("same_remoteci", [True, False])
def test_component_created_is_broadcast_to_each_stream(
    broker, producer, init_rabbitmq, same_remoteci
):
    init_rabbitmq()
    remoteci_ids = [str(uuid4()), str(uuid4())]
    if same_remoteci:
        remoteci_ids[1] = remoteci_ids[0]
    consumers = [
        dci_kombu.KombuEventsConsumer(id_, ["dci.topic.#.component.created"])
        for id_ in remoteci_ids
    ]
    try:
        for consumer in consumers:
            consumer.open()
        assert len({consumer._consumer.queues[0].name for consumer in consumers}) == 2
        topic_id = str(uuid4())
        message = {
            "component": {"id": str(uuid4()), "topic_id": topic_id, "team_id": None}
        }
        routing_key = "dci.topic.RHEL-8.0.component.created"
        producer.publish_events(message, routing_key)
        for consumer in consumers:
            assert consumer.receive(timeout=0.1) == (message, routing_key)
        producer.publish_events(
            {"ignored": True}, "dci.topic.RHEL-8.0.component.updated"
        )
        producer.publish_events(
            {"ignored": True}, "dci.topic.RHEL-8.0.component.created.extra"
        )
        for consumer in consumers:
            assert consumer._consumer.queues[0].get(no_ack=True) is None
    finally:
        for consumer in consumers:
            consumer.close()


def test_malformed_json_is_skipped_and_consumption_continues(
    broker, producer, init_rabbitmq, caplog
):
    init_rabbitmq()
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["dci.topic.#"])
    try:
        consumer.open()
        kombu.Producer(broker).publish(
            "invalid JSON",
            exchange=producer._events_exchange,
            routing_key="dci.topic.example.component.created",
            serializer="raw",
            content_type="application/json",
            content_encoding="utf-8",
        )
        assert consumer.receive(timeout=0.1) is None
        assert "Ignoring malformed event message" in caplog.text
        producer.publish_events(
            {"component": {}}, "dci.topic.example.component.created"
        )
        assert consumer.receive(timeout=0.1)[0]["component"] == {}
    finally:
        consumer.close()


def test_closing_one_stream_preserves_other_streams_for_same_remoteci(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    remoteci_id = str(uuid4())
    consumers = [
        dci_kombu.KombuEventsConsumer(remoteci_id, ["dci.topic.#"]) for _ in range(3)
    ]
    first, second, replacement = consumers
    try:
        first.open()
        second.open()
        first.close()
        replacement.open()
        message = {"component": {"id": str(uuid4())}}
        routing_key = "dci.topic.example.component.created"
        producer.publish_events(message, routing_key)
        assert second.receive(timeout=0.1) == (message, routing_key)
        assert replacement.receive(timeout=0.1) == (message, routing_key)
    finally:
        for consumer in consumers:
            consumer.close()


@pytest.mark.parametrize("failure_stage", ["declaration", "binding", "consumption"])
def test_consumer_startup_failure_preserves_other_streams(
    broker, producer, init_rabbitmq, failure_stage
):
    init_rabbitmq()
    remoteci_id = str(uuid4())
    owner = dci_kombu.KombuEventsConsumer(remoteci_id, ["dci.topic.#"])
    failed = dci_kombu.KombuEventsConsumer(remoteci_id, ["dci.topic.#"])
    try:
        owner.open()
        target, method = {
            "declaration": (kombu.Queue, "declare"),
            "binding": (kombu.binding, "bind"),
            "consumption": (kombu.Consumer, "consume"),
        }[failure_stage]
        with mock.patch.object(target, method, side_effect=OSError("startup failed")):
            with pytest.raises(OSError, match="startup failed"):
                failed.open()
        assert failed._closed
        assert not owner._closed
        producer.publish_events(
            {"component": {}}, "dci.topic.example.component.created"
        )
        assert owner.receive(timeout=0.1)[0]["component"] == {}
    finally:
        owner.close()
        failed.close()


@pytest.mark.parametrize("failure_stage", ["cancel", "channel", "connection"])
def test_consumer_cleanup_is_idempotent_even_after_error(failure_stage):
    with mock.patch.object(kombu, "Connection") as connection:
        consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), [])
        consumer._consumer = mock.Mock()
        consumer._channel = mock.Mock()
        target = {
            "cancel": consumer._consumer.cancel,
            "channel": consumer._channel.close,
            "connection": connection.return_value.release,
        }[failure_stage]
        target.side_effect = OSError("connection lost")
        consumer.close()
        consumer.close()
        consumer._consumer.cancel.assert_called_once_with()
        consumer._channel.close.assert_called_once_with()
        connection.return_value.release.assert_called_once_with()


@pytest.mark.parametrize("payload", [None, [], 42, "event"])
def test_non_object_json_messages_are_ignored(
    broker, producer, init_rabbitmq, caplog, payload
):
    init_rabbitmq()
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["dci.topic.#"])
    try:
        consumer.open()
        producer._get_producer().publish(
            payload,
            exchange=producer._events_exchange,
            routing_key="dci.topic.example.component.created",
        )
        assert consumer.receive(timeout=0.1) is None
        assert "expected a JSON object" in caplog.text
    finally:
        consumer.close()


@pytest.mark.parametrize(
    "patterns,expected",
    [
        ([], set()),
        (["dci.topic.one.component.created"], {"dci.topic.one.component.created"}),
        (
            ["dci.topic.one.component.*"],
            {"dci.topic.one.component.created", "dci.topic.one.component.updated"},
        ),
        (
            ["dci.topic.*.component.created"],
            {"dci.topic.one.component.created", "dci.topic.two.component.created"},
        ),
        (
            ["dci.topic.RHEL-8.0.component.*"],
            {
                "dci.topic.RHEL-8.0.component.created",
                "dci.topic.RHEL-8.0.component.updated",
            },
        ),
        (
            ["dci.topic.#.component.created"],
            {
                "dci.topic.one.component.created",
                "dci.topic.two.component.created",
                "dci.topic.RHEL-8.0.component.created",
                "dci.topic.OpenShift-4.19.component.created",
            },
        ),
        (
            ["dci.topic.#"],
            {
                "dci.topic.one.component.created",
                "dci.topic.one.component.updated",
                "dci.topic.two.component.created",
                "dci.topic.one.job.created",
                "dci.topic.RHEL-8.0.component.created",
                "dci.topic.RHEL-8.0.component.updated",
                "dci.topic.OpenShift-4.19.component.created",
            },
        ),
        (
            ["dci.topic.one.component.*", "dci.topic.*.component.created"],
            {
                "dci.topic.one.component.created",
                "dci.topic.one.component.updated",
                "dci.topic.two.component.created",
            },
        ),
    ],
)
def test_events_consumer_routes_only_permission_patterns(
    broker, producer, init_rabbitmq, patterns, expected
):
    init_rabbitmq()
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), patterns)
    routing_keys = [
        "dci.topic.one.component.created",
        "dci.topic.one.component.updated",
        "dci.topic.two.component.created",
        "dci.topic.one.job.created",
        "dci.topic.RHEL-8.0.component.created",
        "dci.topic.RHEL-8.0.component.updated",
        "dci.topic.OpenShift-4.19.component.created",
        "other.one.component.created",
        "topic.RHEL-8.0.component.created",
    ]
    try:
        consumer.open()
        for routing_key in routing_keys:
            producer.publish_events({"key": routing_key}, routing_key)
        received = []
        for _ in expected:
            payload, routing_key = consumer.receive(timeout=0.1)
            assert payload["key"] == routing_key
            received.append(routing_key)
        assert set(received) == expected
        assert len(received) == len(expected)
        assert consumer._consumer.queues[0].get(no_ack=True) is None
        if not patterns:
            assert not consumer._consumer.queues[0].bindings
            assert not consumer._consumer.queues[0].exchange.name
    finally:
        consumer.close()


def test_consumers_for_different_remotecis_have_independent_permissions(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    consumers = [
        dci_kombu.KombuEventsConsumer(str(uuid4()), [f"dci.topic.{topic}.component.*"])
        for topic in ("RHEL-8.0", "OpenShift-4.19")
    ]
    try:
        for consumer in consumers:
            consumer.open()
        for topic in ("RHEL-8.0", "OpenShift-4.19"):
            producer.publish_events(
                {"topic": topic}, f"dci.topic.{topic}.component.created"
            )
        for consumer, topic in zip(consumers, ("RHEL-8.0", "OpenShift-4.19")):
            payload, routing_key = consumer.receive(timeout=0.1)
            assert payload["topic"] == topic
            assert routing_key == f"dci.topic.{topic}.component.created"
            assert consumer._consumer.queues[0].get(no_ack=True) is None
    finally:
        for consumer in consumers:
            consumer.close()


def test_consumer_copies_patterns_and_uses_delivery_routing_key(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    patterns = ["dci.topic.one.component.created"]
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), patterns)
    patterns.append("dci.topic.two.component.created")
    try:
        consumer.open()
        producer._get_producer().publish(
            {"snapshot": True},
            exchange=producer._events_exchange,
            routing_key="dci.topic.one.component.created",
            headers={"routing_key": "misleading.header"},
        )
        assert consumer.receive(timeout=0.1) == (
            {"snapshot": True},
            "dci.topic.one.component.created",
        )
        producer.publish_events({}, "dci.topic.two.component.created")
        with pytest.raises(socket.timeout):
            consumer.receive(timeout=0.01)
    finally:
        consumer.close()


@pytest.mark.parametrize("change", ["created", "updated", "archived"])
def test_permission_bindings_update_without_reconnecting(
    broker, producer, init_rabbitmq, change
):
    init_rabbitmq()
    old_key = "dci.topic.old.component.created"
    new_key = "dci.topic.new.component.created"
    patterns = [] if change == "created" else [old_key]
    remoteci_id = str(uuid4())
    first = dci_kombu.KombuEventsConsumer(remoteci_id, patterns)
    second = dci_kombu.KombuEventsConsumer(remoteci_id, patterns)
    try:
        first.open()
        second.open()
        queue = first._consumer.queues[0]
        patterns[:] = [] if change == "archived" else [new_key]
        with mock.patch.object(first._connection, "connect") as connect:
            first.update_bindings(patterns)
        connect.assert_not_called()
        assert first._consumer.queues[0] is queue
        for key in (old_key, new_key):
            producer.publish_events({"key": key}, key)
        expected_keys = (
            None if change == "archived" else new_key,
            None if change == "created" else old_key,
        )
        for consumer, expected in zip((first, second), expected_keys):
            if expected:
                payload, routing_key = consumer.receive(timeout=0.1)
                assert routing_key == expected
                assert payload["key"] == expected
            else:
                with pytest.raises(socket.timeout):
                    consumer.receive(timeout=0.01)
            assert consumer._consumer.queues[0].get(no_ack=True) is None
    finally:
        first.close()
        second.close()


def test_unchanged_permissions_do_not_change_bindings(broker, init_rabbitmq):
    init_rabbitmq()
    patterns = ["dci.topic.one.#", "dci.topic.*.component.created"]
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), patterns)
    try:
        consumer.open()
        with mock.patch.object(
            consumer._channel, "queue_bind"
        ) as bind, mock.patch.object(consumer._channel, "queue_unbind") as unbind:
            consumer.update_bindings(list(reversed(patterns)) + patterns)
        bind.assert_not_called()
        unbind.assert_not_called()
    finally:
        consumer.close()


def test_new_bindings_are_added_before_old_bindings_are_removed(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    consumer = dci_kombu.KombuEventsConsumer(
        str(uuid4()), ["dci.topic.#", "dci.topic.one.component.*"]
    )
    try:
        consumer.open()
        queue = consumer._consumer.queues[0]
        operations = mock.Mock()
        with mock.patch.object(
            queue, "bind_to", wraps=queue.bind_to
        ) as bind, mock.patch.object(
            queue, "unbind_from", wraps=queue.unbind_from
        ) as unbind:
            operations.attach_mock(bind, "bind")
            operations.attach_mock(unbind, "unbind")
            consumer.update_bindings(
                ["dci.topic.one.component.*", "dci.topic.*.component.created"]
            )
        assert operations.mock_calls == [
            mock.call.bind(
                consumer._exchange, routing_key="dci.topic.*.component.created"
            ),
            mock.call.unbind(consumer._exchange, routing_key="dci.topic.#"),
        ]
        assert consumer._event_patterns == {
            "dci.topic.one.component.*",
            "dci.topic.*.component.created",
        }
        keys = [
            "dci.topic.one.component.created",
            "dci.topic.one.component.updated",
            "dci.topic.two.component.created",
        ]
        for key in keys + ["dci.topic.two.job.created"]:
            producer.publish_events({"key": key}, key)
        received = [consumer.receive(timeout=0.1)[1] for _ in keys]
        assert sorted(received) == sorted(keys)
        assert queue.get(no_ack=True) is None
    finally:
        consumer.close()


def test_removing_bindings_preserves_already_routed_messages(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    key = "dci.topic.one.component.created"
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), [key])
    try:
        consumer.open()
        producer.publish_events({"location": "buffer"}, key)
        consumer._connection.drain_events(timeout=0.1)
        assert len(consumer._messages) == 1
        producer.publish_events({"location": "queue"}, key)

        consumer.update_bindings([])

        assert consumer.receive(timeout=0.1)[0]["location"] == "buffer"
        assert consumer.receive(timeout=0.1)[0]["location"] == "queue"
        producer.publish_events({"location": "after revocation"}, key)
        with pytest.raises(socket.timeout):
            consumer.receive(timeout=0.01)
        assert not consumer._event_patterns
    finally:
        consumer.close()


def test_adding_bindings_does_not_replay_earlier_events(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    key = "dci.topic.one.component.created"
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), [])
    try:
        consumer.open()
        producer.publish_events({"before": True}, key)
        consumer.update_bindings(["dci.topic.one.component.*"])
        producer.publish_events({"before": False}, key)
        assert consumer.receive(timeout=0.1)[0]["before"] is False
        assert consumer._consumer.queues[0].get(no_ack=True) is None
    finally:
        consumer.close()


def test_events_preserve_literal_kombu_json_markers(broker, producer, init_rabbitmq):
    init_rabbitmq()
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["github.#"])
    message = {
        "github": {
            "payload": {
                "known": {"__type__": "datetime", "__value__": "2026-12-13T12:00:00"},
                "unknown": {"__type__": "anything", "__value__": {"nested": True}},
            }
        }
    }
    try:
        consumer.open()
        assert consumer._consumer.on_message == consumer._on_message
        assert not consumer._consumer.callbacks
        producer.publish_events(message, "github.owner.repo.push")
        assert consumer.receive(timeout=0.1) == (message, "github.owner.repo.push")
    finally:
        consumer.close()


@pytest.mark.parametrize(
    "content_type,body",
    [
        ("text/plain", b'{"component": {}}'),
        ("application/x-python-serialize", b"not a pickle"),
        ("application/json", b"\xff"),
    ],
)
def test_invalid_content_is_skipped_without_breaking_consumer(
    broker, producer, init_rabbitmq, content_type, body, caplog
):
    init_rabbitmq()
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["dci.topic.#"])
    try:
        consumer.open()
        producer._get_producer().publish(
            body,
            serializer="raw",
            content_type=content_type,
            content_encoding="utf-8",
            exchange=producer._events_exchange,
            routing_key="dci.topic.one.component.created",
        )
        assert consumer.receive(timeout=0.1) is None
        assert "Ignoring" in caplog.text
        producer.publish_events({"ok": True}, "dci.topic.one.component.created")
        assert consumer.receive(timeout=0.1)[0]["ok"] is True
    finally:
        consumer.close()


def test_confirmed_publications_use_separate_connection_and_bounded_wait(producer):
    ordinary = producer._get_producer()
    with mock.patch.object(kombu, "Connection") as connection, mock.patch.object(
        kombu, "Producer"
    ) as confirmed:
        result = producer.publish_events(
            {"github": {}}, "github.owner.repo.push", confirm=True, raise_on_error=True
        )
        assert result is confirmed.return_value.publish.return_value
        connection.assert_called_once_with(
            "memory://",
            connect_timeout=5,
            transport_options={
                "confirm_publish": True,
                "read_timeout": 5,
                "write_timeout": 5,
            },
        )
        confirmed.assert_called_once_with(
            channel=connection.return_value.channel.return_value, serializer="json"
        )
        options = confirmed.return_value.publish.call_args.kwargs
        assert options["confirm_timeout"] == 5
        assert options["timeout"] == 5
        assert options["exchange"] is producer._events_exchange
        producer.publish_events({}, "github.owner.repo.push", confirm=True)
        connection.assert_called_once()
    with mock.patch.object(ordinary, "publish") as publish:
        producer.publish_jobs_created({"job_id": "job"})
        assert publish.call_args.kwargs["exchange"] is producer._dci_workers_exchange
        assert "confirm_timeout" not in publish.call_args.kwargs


@pytest.mark.parametrize(
    "error",
    [
        MessageNacked(),
        socket.timeout("confirmation timed out"),
        NotFound("exchange missing"),
    ],
)
def test_failed_confirms_raise_and_count_failures(producer, increment_counter, error):
    producer._confirmed_connection = mock.Mock()
    producer._confirmed_producer = mock.Mock()
    producer._confirmed_producer.publish.side_effect = error
    with pytest.raises(type(error)) as caught:
        producer.publish_events(
            {}, "github.owner.repo.push", confirm=True, raise_on_error=True
        )
    assert caught.value is error
    increment_counter.assert_called_once_with(dci_kombu.METRIC_MESSAGES_FAILED)
    producer.close()
    producer._confirmed_connection.release.assert_called_once_with()


@pytest.mark.parametrize("failure", [False, True])
def test_producer_closes_both_connections_even_after_cleanup_failure(producer, failure):
    producer._connection = mock.Mock()
    producer._confirmed_connection = mock.Mock()
    if failure:
        producer._connection.release.side_effect = OSError("lost connection")
    producer.close()
    producer.close()
    producer._connection.release.assert_called_once_with()
    producer._confirmed_connection.release.assert_called_once_with()


def test_event_publication_does_not_log_payload(producer, caplog):
    with caplog.at_level("INFO"), mock.patch.object(producer, "_get_producer"):
        producer.publish_events(
            {"private": "sensitive webhook payload"}, "github.owner.repo.push"
        )
    assert "github.owner.repo.push" in caplog.text
    assert "sensitive webhook payload" not in caplog.text
