# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

import runpy

from dci import settings as application_settings


def test_statsd_host_defaults_to_statsd_endpoint(monkeypatch):
    monkeypatch.delenv("STATSD_HOST", raising=False)
    settings = runpy.run_path(application_settings.__file__)
    assert settings["STATSD_HOST"] == "statsd:9125"


def test_statsd_host_can_be_overridden_with_environment(monkeypatch):
    endpoint = "metrics.example.org:8125"
    monkeypatch.setenv("STATSD_HOST", endpoint)
    settings = runpy.run_path(application_settings.__file__)
    assert settings["STATSD_HOST"] == endpoint


def test_authentication_tracking_requires_an_explicit_test_redis_url(monkeypatch):
    url = "redis://localhost:6379/0"
    monkeypatch.setenv("DCI_REDIS_URL", url)
    monkeypatch.setattr(application_settings, "DCI_REDIS_URL", url)
    monkeypatch.delenv("DCI_TEST_REDIS_URL", raising=False)
    configuration = runpy.run_module("tests.settings")
    assert configuration["DCI_REDIS_URL"] is None


def test_test_redis_url_can_select_a_separate_server(monkeypatch):
    url = "redis://test-redis:6379/0"
    monkeypatch.setenv("DCI_TEST_REDIS_URL", url)
    assert runpy.run_module("tests.settings")["DCI_REDIS_URL"] == url
