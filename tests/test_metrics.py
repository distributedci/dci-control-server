# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import pytest

from dci import dci_config, metrics


@pytest.fixture(autouse=True)
def clear_statsd_client_cache():
    metrics.get_statsd_client.cache_clear()
    yield
    metrics.get_statsd_client.cache_clear()


@pytest.mark.parametrize(
    "endpoint, expected_host, expected_port",
    [("statsd:9125", "statsd", 9125), ("statsd", "statsd", 8125)],
)
def test_statsd_client_is_lazy_singleton(
    monkeypatch, endpoint, expected_host, expected_port
):
    monkeypatch.setitem(dci_config.CONFIG, "STATSD_HOST", endpoint)
    with mock.patch.object(metrics.statsd, "StatsClient") as statsd_client:
        statsd_client.assert_not_called()

        first_client = metrics.get_statsd_client()
        second_client = metrics.get_statsd_client()

    assert first_client is second_client
    statsd_client.assert_called_once_with(
        host=expected_host, port=expected_port, prefix="dci"
    )


def test_increment_counter_uses_shared_client(monkeypatch):
    monkeypatch.setitem(dci_config.CONFIG, "STATSD_HOST", "statsd:9125")
    with mock.patch.object(metrics.statsd, "StatsClient") as statsd_client:
        metrics.increment_counter("jobs.completed", count=2)

    statsd_client.return_value.incr.assert_called_once_with("jobs.completed", count=2)


def test_increment_counter_swallows_statsd_errors(monkeypatch):
    monkeypatch.setitem(dci_config.CONFIG, "STATSD_HOST", "statsd:9125")
    with mock.patch.object(metrics.statsd, "StatsClient") as statsd_client:
        statsd_client.return_value.incr.side_effect = OSError("StatsD unavailable")

        metrics.increment_counter("jobs.completed")
