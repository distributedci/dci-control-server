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
import logging
import socket
from datetime import datetime, timezone
from time import monotonic

import flask
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from dci import dci_kombu, decorators
from dci.api.v1 import api
from dci.common import exceptions as dci_exc
from dci.common.messaging import is_valid_routing_key
from dci.db import models2

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 15


def _format_event(event, message):
    data = message.copy()
    if "timestamp" in data:
        timestamp = data.pop("timestamp")
    else:
        timestamp = datetime.now(timezone.utc).isoformat()
    return (
        json.dumps(
            {"event": event, "timestamp": timestamp, "data": data}, allow_nan=False
        )
        + "\n"
    )


def _load_event_patterns(session, remoteci_id):
    patterns = (
        session.execute(
            select(models2.EventPermission.event).where(
                models2.EventPermission.remoteci_id == remoteci_id,
                models2.EventPermission.state == "active",
            )
        )
        .scalars()
        .all()
    )
    valid_patterns = []
    for pattern in patterns:
        if is_valid_routing_key(pattern):
            valid_patterns.append(pattern)
        else:
            logger.warning(
                "Ignoring invalid event permission for remoteci %s", remoteci_id
            )
    return valid_patterns


def _events_stream(consumer, remoteci_id, session_factory):
    try:
        next_heartbeat = monotonic() + HEARTBEAT_INTERVAL
        received = None
        yield _format_event("heartbeat", {})
        while True:
            now = monotonic()
            if now >= next_heartbeat:
                with session_factory() as session:
                    event_patterns = _load_event_patterns(session, remoteci_id)
                consumer.update_bindings(event_patterns)
                next_heartbeat = monotonic() + HEARTBEAT_INTERVAL
                yield _format_event("heartbeat", {})
                continue
            if received is None:
                try:
                    received = consumer.receive(timeout=next_heartbeat - now)
                except socket.timeout:
                    continue
                if monotonic() >= next_heartbeat:
                    continue
            if received is None:
                continue
            message, routing_key = received
            received = None
            try:
                data = _format_event(routing_key, message)
            except (TypeError, ValueError):
                logger.warning("Ignoring malformed event message")
                continue
            yield data
    except Exception:
        logger.exception("Error while streaming events")
    finally:
        consumer.close()


@api.route("/events", methods=["GET"])
@decorators.login_required
def get_events(identity):
    if identity.is_not_remoteci():
        raise dci_exc.Unauthorized()

    try:
        session_factory = sessionmaker(bind=flask.g.session.get_bind())
        event_patterns = _load_event_patterns(flask.g.session, identity.id)
        consumer = dci_kombu.KombuEventsConsumer(identity.id, event_patterns)
        consumer.open()
    except Exception:
        logger.exception("Unable to initialize the events stream")
        raise dci_exc.DCIException("Events service unavailable", status_code=503)

    response = flask.Response(
        _events_stream(consumer, identity.id, session_factory),
        mimetype="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
    response.call_on_close(consumer.close)
    return response
