# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

import runpy

import pytest
from redis.connection import parse_url

from dci import settings as application_settings


@pytest.mark.parametrize(
    "url,database",
    [
        ("redis://localhost:6379/0", 15),
        ("redis://localhost:6379", 15),
        ("redis://localhost:6379/15", 14),
        ("redis://localhost:6379/0?db=15", 14),
        ("rediss://user:password@redis:6380/0?socket_timeout=2", 15),
        ("unix:///tmp/redis.sock?db=0", 15),
    ],
)
def test_authentication_tracking_uses_an_isolated_redis_database(
    monkeypatch, url, database
):
    monkeypatch.setattr(application_settings, "DCI_REDIS_URL", url)
    monkeypatch.delenv("DCI_TEST_REDIS_URL", raising=False)
    configuration = runpy.run_module("tests.settings")
    application = parse_url(url)
    tests = parse_url(configuration["DCI_REDIS_URL"])
    assert tests.pop("db") == database
    application.pop("db", None)
    assert tests == application


def test_test_redis_url_can_select_a_separate_server(monkeypatch):
    url = "redis://test-redis:6379/0"
    monkeypatch.setenv("DCI_TEST_REDIS_URL", url)
    assert runpy.run_module("tests.settings")["DCI_REDIS_URL"] == url
