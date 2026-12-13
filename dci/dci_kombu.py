# -*- coding: utf-8 -*-
#
# Copyright (C) 2015-2024 Red Hat, Inc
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
import kombu
from collections import deque
from datetime import datetime, timezone
from uuid import uuid4
from dci import dci_config
from dci.common import notifications

import logging

logger = logging.getLogger(__name__)


DCI_WORKERS_EXCHANGE = "dci.workers"
DCI_EVENTS_EXCHANGE = "dci.events"
RK_JOBS_CREATED = "dci.jobs.created"
RK_JOBS_UPDATED = "dci.jobs.updated"
RK_JOBS_FINISHED = "dci.jobs.finished"
RK_FILES_CREATED = "dci.files.created"
RK_COMPONENTS_CREATED = "dci.components.created"
RK_COMPONENTS_UPDATED = "dci.components.updated"

QUEUE_JOBS_CREATED_ANALYTICS = "jobs_created_analytics"
QUEUE_JOBS_UPDATED_ANALYTICS = "jobs_updated_analytics"
QUEUE_JOBS_FINISHED = "jobs_finished"
QUEUE_JOBS_FINISHED_ANALYTICS = "jobs_finished_analytics"
QUEUE_FILES_CREATED = "files_created"
QUEUE_COMPONENTS_CREATED = "components_created"
QUEUE_COMPONENTS_UPDATED = "components_updated"
PUBLISH_CONFIRM_TIMEOUT = 5

QUEUE_NAMES_ROUTING_KEYS = [
    {"name": QUEUE_JOBS_CREATED_ANALYTICS, "routing_key": RK_JOBS_CREATED},
    {"name": QUEUE_JOBS_UPDATED_ANALYTICS, "routing_key": RK_JOBS_UPDATED},
    {"name": QUEUE_JOBS_FINISHED, "routing_key": RK_JOBS_FINISHED},
    {"name": QUEUE_JOBS_FINISHED_ANALYTICS, "routing_key": RK_JOBS_FINISHED},
    {"name": QUEUE_FILES_CREATED, "routing_key": RK_FILES_CREATED},
    {"name": QUEUE_COMPONENTS_CREATED, "routing_key": RK_COMPONENTS_CREATED},
    {"name": QUEUE_COMPONENTS_UPDATED, "routing_key": RK_COMPONENTS_UPDATED},
]


class KombuEventsConsumer:
    def __init__(self, remoteci_id, event_patterns):
        self._connection = kombu.Connection(dci_config.CONFIG["AMQP_BROKER_URL"])
        self._queue_name = f"{remoteci_id}.{uuid4()}.queue"
        self._event_patterns = frozenset(event_patterns)
        self._channel = None
        self._exchange = None
        self._queue = None
        self._consumer = None
        self._messages = deque()
        self._closed = False

    def open(self):
        try:
            self._connection.connect()
            self._channel = self._connection.channel()
            self._exchange = kombu.Exchange(
                DCI_EVENTS_EXCHANGE, type="topic", no_declare=True
            )
            self._queue = kombu.Queue(
                self._queue_name,
                bindings=[
                    kombu.binding(self._exchange, routing_key=pattern)
                    for pattern in self._event_patterns
                ],
                durable=False,
                exclusive=True,
                auto_delete=True,
                channel=self._channel,
            )
            self._queue.declare()
            self._consumer = kombu.Consumer(
                self._channel,
                queues=[self._queue],
                on_message=self._on_message,
                accept=["json"],
                no_ack=True,
                auto_declare=False,
                on_decode_error=self._on_decode_error,
            )
            self._queue = self._consumer.queues[0]
            self._consumer.consume()
        except BaseException:
            self.close()
            raise

    def update_bindings(self, event_patterns):
        event_patterns = frozenset(event_patterns)
        if event_patterns == self._event_patterns:
            return
        for pattern in event_patterns - self._event_patterns:
            self._queue.bind_to(self._exchange, routing_key=pattern)
        for pattern in self._event_patterns - event_patterns:
            self._queue.unbind_from(self._exchange, routing_key=pattern)
        self._event_patterns = event_patterns

    def _on_message(self, message):
        if message.content_type != "application/json":
            logger.warning("Ignoring event message with unsupported content type")
            return
        try:
            payload = json.loads(message.body)
        except (ValueError, TypeError):
            logger.warning("Ignoring malformed event message")
            return
        if not isinstance(payload, dict):
            logger.warning("Ignoring malformed event message: expected a JSON object")
            return
        self._messages.append((payload, message.delivery_info["routing_key"]))

    def _on_decode_error(self, message, error):
        logger.warning("Ignoring malformed event message")

    def receive(self, timeout):
        if not self._messages:
            self._connection.drain_events(timeout=timeout)
        if self._messages:
            return self._messages.popleft()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._consumer is not None:
                self._consumer.cancel()
        except Exception:
            logger.exception("Error while canceling the events consumer")
        try:
            if self._channel is not None:
                self._channel.close()
        except Exception:
            logger.exception("Error while closing the events channel")
        try:
            self._connection.release()
        except Exception:
            logger.exception("Error while closing the events connection")
        self._messages.clear()


class KombuProducer:
    def __init__(self):
        super(KombuProducer, self).__init__()
        self._connection = kombu.Connection(dci_config.CONFIG["AMQP_BROKER_URL"])
        self._dci_workers_exchange = kombu.Exchange(DCI_WORKERS_EXCHANGE, type="topic")
        self._events_exchange = kombu.Exchange(DCI_EVENTS_EXCHANGE, type="topic")
        self._producer = None
        self._confirmed_connection = None
        self._confirmed_producer = None
        self._closed = False

    def _get_producer(self, confirm=False):
        if confirm:
            if self._confirmed_connection is None:
                self._confirmed_connection = kombu.Connection(
                    dci_config.CONFIG["AMQP_BROKER_URL"],
                    connect_timeout=PUBLISH_CONFIRM_TIMEOUT,
                    transport_options={
                        "confirm_publish": True,
                        "read_timeout": PUBLISH_CONFIRM_TIMEOUT,
                        "write_timeout": PUBLISH_CONFIRM_TIMEOUT,
                    },
                )
            if self._confirmed_producer is None:
                self._confirmed_producer = kombu.Producer(
                    channel=self._confirmed_connection.channel(), serializer="json"
                )
            return self._confirmed_producer
        if not self._producer:
            channel = self._connection.channel()
            self._producer = kombu.Producer(channel=channel, serializer="json")
        return self._producer

    def _publish(
        self, message, routing_key, exchange, raise_on_error=False, confirm=False
    ):
        try:
            message["timestamp"] = datetime.now(timezone.utc).isoformat()
            if exchange is self._events_exchange:
                logger.info("Publishing event to routing key: %s", routing_key)
            else:
                logger.info(
                    "Publishing message: %s to routing key: %s", message, routing_key
                )
            options = {}
            if confirm:
                options = {
                    "confirm_timeout": PUBLISH_CONFIRM_TIMEOUT,
                    "timeout": PUBLISH_CONFIRM_TIMEOUT,
                }
            return self._get_producer(confirm=confirm).publish(
                message,
                exchange=exchange,
                routing_key=routing_key,
                headers={"routing_key": routing_key},
                **options,
            )
        except Exception as e:
            _msg = self._error_mail(str(e))
            notifications.send_alert_mail(
                subject="RabbitMQ transport error",
                message=_msg,
            )
            logger.exception("error while trying to publish a message.")
            if raise_on_error:
                raise

    def publish_events(self, message, routing_key, raise_on_error=False, confirm=False):
        return self._publish(
            message,
            routing_key,
            self._events_exchange,
            raise_on_error=raise_on_error,
            confirm=confirm,
        )

    def close(self):
        if self._closed:
            return
        self._closed = True
        for connection in (self._connection, self._confirmed_connection):
            if connection is not None:
                try:
                    connection.release()
                except Exception:
                    logger.exception("Error while closing a producer connection")

    def _publish_on_workers(self, message, routing_key):
        return self._publish(message, routing_key, self._dci_workers_exchange)

    def publish_jobs_created(self, message):
        self._publish_on_workers(message, RK_JOBS_CREATED)

    def publish_jobs_updated(self, message):
        self._publish_on_workers(message, RK_JOBS_UPDATED)

    def publish_jobs_finished(self, message):
        self._publish_on_workers(message, RK_JOBS_FINISHED)

    def publish_files_created(self, message):
        self._publish_on_workers(message, RK_FILES_CREATED)

    def publish_components_created(self, message):
        self._publish_on_workers(message, RK_COMPONENTS_CREATED)

    def publish_components_updated(self, message):
        self._publish_on_workers(message, RK_COMPONENTS_UPDATED)

    def _error_mail(self, exc):

        return f"""
You are receiving this email because the DCI control server failed to send a message to RabbitMQ.

Exception traceback:

{exc}

"""
