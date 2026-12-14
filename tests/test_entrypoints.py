# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize("entrypoint", ["entrypoint.sh", "entrypoint-devenv.sh"])
def test_rabbitmq_initialization_failure_does_not_stop_startup(tmp_path, entrypoint):
    python = tmp_path / "python3"
    python.write_text(
        '#!/bin/sh\ncase "$1" in\n  bin/dci-rabbitmq-init) exit 1 ;;\n  *) exit 0 ;;\nesac\n'
    )
    python.chmod(0o755)
    started = tmp_path / "started"
    result = subprocess.run(
        [
            "/bin/sh",
            str(Path(__file__).resolve().parents[1] / entrypoint),
            "/usr/bin/touch",
            str(started),
        ],
        env={**os.environ, "PATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "Unable to init RabbitMQ" in result.stderr
    assert started.exists()
