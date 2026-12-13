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

import flask
from sqlalchemy import exc as sa_exc, func, select

from dci import decorators
from dci.api.v1 import api, base
from dci.common import exceptions as dci_exc
from dci.common.schemas import (
    check_and_get_args,
    clean_json_with_schema,
    create_event_permission_schema,
    update_event_permission_schema,
)
from dci.db import declarative, models2


def _require_admin_or_epm(identity):
    if identity.is_not_super_admin() and identity.is_not_epm():
        raise dci_exc.Unauthorized()


def _commit():
    try:
        flask.g.session.commit()
    except sa_exc.IntegrityError:
        flask.g.session.rollback()
        raise dci_exc.DCIException(
            "Unable to save the event permission because of a constraint conflict",
            status_code=409,
        )
    except sa_exc.SQLAlchemyError:
        flask.g.session.rollback()
        raise


@api.route("/event_permissions", methods=["POST"])
@decorators.login_required
def create_event_permission(identity):
    _require_admin_or_epm(identity)
    values = clean_json_with_schema(create_event_permission_schema, flask.request.json)
    base.get_resource_orm(models2.Remoteci, values["remoteci_id"])
    permission = models2.EventPermission(**values)
    flask.g.session.add(permission)
    _commit()
    flask.g.session.refresh(permission)
    return flask.jsonify({"event_permission": permission.serialize()}), 201


@api.route("/event_permissions", methods=["GET"])
@decorators.login_required
def get_event_permissions(identity):
    _require_admin_or_epm(identity)
    args = check_and_get_args(flask.request.args.to_dict())
    query = select(models2.EventPermission).where(
        models2.EventPermission.state != "archived"
    )
    query = declarative.handle_args(query, models2.EventPermission, args)
    count = flask.g.session.execute(
        select(func.count()).select_from(query.subquery())
    ).scalar()
    query = declarative.handle_pagination(query, args)
    permissions = flask.g.session.execute(query).scalars().all()
    return flask.jsonify(
        {
            "event_permissions": [permission.serialize() for permission in permissions],
            "_meta": {"count": count},
        }
    )


@api.route("/event_permissions/<uuid:permission_id>", methods=["GET"])
@decorators.login_required
def get_event_permission(identity, permission_id):
    _require_admin_or_epm(identity)
    permission = base.get_resource_orm(models2.EventPermission, permission_id)
    return flask.jsonify({"event_permission": permission.serialize()})


@api.route("/event_permissions/<uuid:permission_id>", methods=["PUT"])
@decorators.login_required
def update_event_permission(identity, permission_id):
    _require_admin_or_epm(identity)
    values = clean_json_with_schema(update_event_permission_schema, flask.request.json)
    permission = base.get_resource_orm(models2.EventPermission, permission_id)
    if "event" in values:
        permission.event = values["event"]
        _commit()
        flask.g.session.refresh(permission)
    return flask.jsonify({"event_permission": permission.serialize()})


@api.route("/event_permissions/<uuid:permission_id>", methods=["DELETE"])
@decorators.login_required
def delete_event_permission(identity, permission_id):
    _require_admin_or_epm(identity)
    permission = base.get_resource_orm(models2.EventPermission, permission_id)
    permission.state = "archived"
    _commit()
    return flask.Response(None, 204, content_type="application/json")
