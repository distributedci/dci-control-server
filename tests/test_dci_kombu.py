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
from uuid import UUID, uuid4

from freezegun import freeze_time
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
def producer(broker):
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
def test_publish_events_alerts_on_transport_errors(producer, failure_stage, caplog):
    error = OSError("RabbitMQ unavailable")
    if failure_stage == "connection":
        target = producer._connection
        method = "channel"
    else:
        producer._producer = mock.Mock()
        target = producer._producer
        method = "publish"

    with mock.patch.object(target, method, side_effect=error), mock.patch.object(
        dci_kombu.notifications, "send_alert_mail"
    ) as send_alert:
        result = producer.publish_events({"job_id": "event-job"}, "dci.jobs.created")

    assert result is None
    send_alert.assert_called_once()
    assert send_alert.call_args.kwargs["subject"] == "RabbitMQ transport error"
    assert "RabbitMQ unavailable" in send_alert.call_args.kwargs["message"]
    assert any(record.exc_info for record in caplog.records)


def test_init_reports_exchange_declaration_failure(broker, init_rabbitmq):
    with mock.patch.object(
        kombu.Exchange, "declare", side_effect=OSError("RabbitMQ unavailable")
    ):
        assert init_rabbitmq() == 1


def test_events_consumer_declares_temporary_queue(broker, init_rabbitmq):
    init_rabbitmq()
    remoteci_id = str(uuid4())
    patterns = ["topic.*.component.created", "topic.example.component.*"]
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
        dci_kombu.KombuEventsConsumer(id_, ["topic.*.component.created"])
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
        routing_key = f"topic.{topic_id}.component.created"
        producer.publish_events(message, routing_key)
        for consumer in consumers:
            assert consumer.receive(timeout=0.1) == (message, routing_key)
        producer.publish_events(
            {"ignored": True}, f"topic.{topic_id}.component.updated"
        )
        producer.publish_events(
            {"ignored": True}, f"topic.{topic_id}.component.created.extra"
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
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["topic.#"])
    try:
        consumer.open()
        kombu.Producer(broker).publish(
            "invalid JSON",
            exchange=producer._events_exchange,
            routing_key="topic.example.component.created",
            serializer="raw",
            content_type="application/json",
            content_encoding="utf-8",
        )
        assert consumer.receive(timeout=0.1) is None
        assert "Ignoring malformed event message" in caplog.text
        producer.publish_events({"component": {}}, "topic.example.component.created")
        assert consumer.receive(timeout=0.1)[0]["component"] == {}
    finally:
        consumer.close()


def test_closing_one_stream_preserves_other_streams_for_same_remoteci(
    broker, producer, init_rabbitmq
):
    init_rabbitmq()
    remoteci_id = str(uuid4())
    consumers = [
        dci_kombu.KombuEventsConsumer(remoteci_id, ["topic.#"]) for _ in range(3)
    ]
    first, second, replacement = consumers
    try:
        first.open()
        second.open()
        first.close()
        replacement.open()
        message = {"component": {"id": str(uuid4())}}
        routing_key = "topic.example.component.created"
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
    owner = dci_kombu.KombuEventsConsumer(remoteci_id, ["topic.#"])
    failed = dci_kombu.KombuEventsConsumer(remoteci_id, ["topic.#"])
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
        producer.publish_events({"component": {}}, "topic.example.component.created")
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
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["topic.#"])
    try:
        consumer.open()
        producer._get_producer().publish(
            payload,
            exchange=producer._events_exchange,
            routing_key="topic.example.component.created",
        )
        assert consumer.receive(timeout=0.1) is None
        assert "expected a JSON object" in caplog.text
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
    consumer = dci_kombu.KombuEventsConsumer(str(uuid4()), ["topic.#"])
    try:
        consumer.open()
        producer._get_producer().publish(
            body,
            serializer="raw",
            content_type=content_type,
            content_encoding="utf-8",
            exchange=producer._events_exchange,
            routing_key="topic.one.component.created",
        )
        assert consumer.receive(timeout=0.1) is None
        assert "Ignoring" in caplog.text
        producer.publish_events({"ok": True}, "topic.one.component.created")
        assert consumer.receive(timeout=0.1)[0]["ok"] is True
    finally:
        consumer.close()


def test_event_publication_does_not_log_payload(producer, caplog):
    with caplog.at_level("INFO"), mock.patch.object(producer, "_get_producer"):
        producer.publish_events(
            {"private": "sensitive webhook payload"}, "github.owner.repo.push"
        )
    assert "github.owner.repo.push" in caplog.text
    assert "sensitive webhook payload" not in caplog.text


@pytest.mark.parametrize("failure", [False, True])
def test_producer_closes_connection_even_after_cleanup_failure(producer, failure):
    producer._connection = mock.Mock()
    if failure:
        producer._connection.release.side_effect = OSError("lost connection")
    producer.close()
    producer.close()
    producer._connection.release.assert_called_once_with()
