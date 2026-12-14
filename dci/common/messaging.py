# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0


def is_valid_routing_key(value):
    """AMQP routing keys and binding patterns are UTF-8 short strings."""
    if not isinstance(value, str):
        return False
    try:
        return 0 < len(value.encode("utf-8")) <= 255
    except UnicodeError:
        return False
