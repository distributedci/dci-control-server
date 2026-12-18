# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 Red Hat, Inc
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

"""Shared StatsD client and best-effort metric helpers."""

import logging
from functools import lru_cache
from urllib.parse import urlsplit

import statsd

from dci import dci_config

logger = logging.getLogger(__name__)

STATSD_PREFIX = "dci"
STATSD_DEFAULT_PORT = 8125


@lru_cache(maxsize=1)
def get_statsd_client():
    """Return the process-wide StatsD client, creating it on first use."""
    endpoint = urlsplit(f"//{dci_config.CONFIG['STATSD_HOST']}")
    if endpoint.hostname is None:
        raise ValueError("STATSD_HOST must contain a valid StatsD host")
    return statsd.StatsClient(
        host=endpoint.hostname,
        port=endpoint.port or STATSD_DEFAULT_PORT,
        prefix=STATSD_PREFIX,
    )


def increment_counter(metric_name, count=1):
    """Increment a counter without letting metrics failures affect the caller."""
    try:
        get_statsd_client().incr(metric_name, count=count)
    except Exception:
        logger.debug("Unable to send StatsD metric %s", metric_name, exc_info=True)
