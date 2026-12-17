# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

"""Opt-in integration tests against an existing RabbitMQ test broker."""

import os
import socket
from unittest import mock
from uuid import uuid4

import kombu
import pytest

from dci import dci_config, dci_kombu


@pytest.fixture
def increment_counter(monkeypatch):
    counter = mock.Mock()
    monkeypatch.setattr(dci_kombu.metrics, "increment_counter", counter)
    return counter


@pytest.fixture
def rabbitmq_events(monkeypatch, increment_counter):
    url = os.environ.get("DCI_TEST_AMQP_URL")
    if not url:
        pytest.skip("Set DCI_TEST_AMQP_URL to run RabbitMQ integration tests")
    monkeypatch.setitem(dci_config.CONFIG, "AMQP_BROKER_URL", url)
    monkeypatch.setattr(dci_kombu, "DCI_EVENTS_EXCHANGE", f"test.events.{uuid4()}")
    producer = dci_kombu.KombuProducer()
    with kombu.Connection(url, connect_timeout=5) as connection:
        exchange = producer._events_exchange(connection)
        exchange.declare()
        try:
            yield producer
        finally:
            producer.close()
            exchange.delete()


def test_confirmed_events_reach_each_queue_and_revocation_keeps_pending_messages(
    rabbitmq_events,
):
    producer = rabbitmq_events
    remoteci_id = str(uuid4())
    first = dci_kombu.KombuEventsConsumer(
        remoteci_id, ["github.#", "github.owner.repo.*"]
    )
    second = dci_kombu.KombuEventsConsumer(remoteci_id, ["github.#"])
    key = "github.owner.repo.push"
    payload = {"github": {"__type__": "literal", "__value__": "unchanged"}}
    try:
        first.open()
        second.open()
        producer.publish_events(payload, key, confirm=True, raise_on_error=True)
        first.update_bindings([])
        assert first.receive(timeout=2) == (payload, key)
        assert second.receive(timeout=2) == (payload, key)
        # Overlapping bindings must not produce a second copy.
        with pytest.raises(socket.timeout):
            first.receive(timeout=0.1)
        first.close()
        producer.publish_events(
            {"second": True}, key, confirm=True, raise_on_error=True
        )
        assert second.receive(timeout=2)[0]["second"] is True
    finally:
        first.close()
        second.close()


def test_confirmed_publication_to_missing_exchange_fails(
    rabbitmq_events, increment_counter
):
    producer = rabbitmq_events
    producer._events_exchange = kombu.Exchange(f"test.absent.{uuid4()}", type="topic")
    with pytest.raises(producer._connection.channel_errors):
        producer.publish_events(
            {}, "github.owner.repo.push", confirm=True, raise_on_error=True
        )
    increment_counter.assert_called_once_with(dci_kombu.METRIC_MESSAGES_FAILED)
