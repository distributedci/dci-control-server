# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

import hashlib
import hmac
import json
import logging
import re

import flask
from sqlalchemy import exc as sa_exc, func, select

from dci import decorators
from dci.api.v1 import api, base
from dci.common import exceptions as dci_exc
from dci.common.messaging import is_valid_routing_key
from dci.common.schemas import (
    check_and_get_args,
    clean_json_with_schema,
    create_github_repository_schema,
    update_github_repository_schema,
)
from dci.db import declarative, models2

logger = logging.getLogger(__name__)


def _require_admin_or_epm(identity):
    if identity.is_not_super_admin() and identity.is_not_epm():
        raise dci_exc.Unauthorized()


def _repository_values(schema):
    try:
        return clean_json_with_schema(schema, flask.request.get_json(silent=True))
    except dci_exc.DCIException:
        raise dci_exc.DCIException("Invalid GitHub repository data") from None


def _commit():
    try:
        flask.g.session.commit()
    except sa_exc.IntegrityError:
        flask.g.session.rollback()
        raise dci_exc.DCIException(
            "A GitHub repository with this repository_id already exists",
            status_code=409,
        ) from None
    except sa_exc.SQLAlchemyError:
        flask.g.session.rollback()
        raise dci_exc.DCIException(
            "GitHub repositories service unavailable", status_code=503
        ) from None


@api.route("/github/webhooks/repositories", methods=["POST"])
@decorators.login_required
def create_github_repository(identity):
    _require_admin_or_epm(identity)
    values = _repository_values(create_github_repository_schema)
    repository = models2.GithubRepository(**values)
    flask.g.session.add(repository)
    _commit()
    flask.g.session.refresh(repository)
    return flask.jsonify({"github_repository": repository.serialize()}), 201


@api.route("/github/webhooks/repositories", methods=["GET"])
@decorators.login_required
def get_github_repositories(identity):
    _require_admin_or_epm(identity)
    args = check_and_get_args(flask.request.args.to_dict())
    query = select(models2.GithubRepository).where(
        models2.GithubRepository.state != "archived"
    )
    query = declarative.handle_args(
        query, models2.GithubRepository, args, excluded_columns=("secret",)
    )
    count = flask.g.session.execute(
        select(func.count()).select_from(query.subquery())
    ).scalar()
    query = declarative.handle_pagination(query, args)
    repositories = flask.g.session.execute(query).scalars().all()
    return flask.jsonify(
        {
            "github_repositories": [
                repository.serialize() for repository in repositories
            ],
            "_meta": {"count": count},
        }
    )


@api.route("/github/webhooks/repositories/<uuid:repository_id>", methods=["GET"])
@decorators.login_required
def get_github_repository(identity, repository_id):
    _require_admin_or_epm(identity)
    repository = base.get_resource_orm(models2.GithubRepository, repository_id)
    return flask.jsonify({"github_repository": repository.serialize()})


@api.route("/github/webhooks/repositories/<uuid:repository_id>", methods=["PUT"])
@decorators.login_required
def update_github_repository(identity, repository_id):
    _require_admin_or_epm(identity)
    values = _repository_values(update_github_repository_schema)
    repository = base.get_resource_orm(models2.GithubRepository, repository_id)
    if values:
        for field, value in values.items():
            setattr(repository, field, value)
        _commit()
        flask.g.session.refresh(repository)
    return flask.jsonify({"github_repository": repository.serialize()})


@api.route("/github/webhooks/repositories/<uuid:repository_id>", methods=["DELETE"])
@decorators.login_required
def delete_github_repository(identity, repository_id):
    _require_admin_or_epm(identity)
    repository = base.get_resource_orm(models2.GithubRepository, repository_id)
    repository.state = "archived"
    _commit()
    return flask.Response(status=204)


def _invalid_json_constant(value):
    raise ValueError("Invalid JSON constant")


@api.route("/github/webhooks", methods=["POST"])
def receive_github_webhook():
    if not flask.request.is_json:
        raise dci_exc.DCIException("Expected application/json", status_code=415)
    raw_body = flask.request.get_data()
    try:
        payload = json.loads(raw_body, parse_constant=_invalid_json_constant)
    except ValueError:
        raise dci_exc.DCIException("Invalid GitHub webhook payload") from None
    repository_id = None
    if isinstance(payload, dict) and isinstance(payload.get("repository"), dict):
        repository_id = payload["repository"].get("id")
    if type(repository_id) is not int or not 0 < repository_id < 2**63:
        raise dci_exc.DCIException("Invalid GitHub repository id")

    full_name = payload["repository"].get("full_name")
    if not isinstance(full_name, str):
        raise dci_exc.DCIException("Invalid GitHub repository full name")
    names = full_name.split("/")
    if len(names) != 2 or not all(names):
        raise dci_exc.DCIException("Invalid GitHub repository full name")
    owner, repository_name = names

    event = flask.request.headers.get("X-GitHub-Event", "")
    delivery_id = flask.request.headers.get("X-GitHub-Delivery", "")
    routing_key = f"github.{owner}.{repository_name}.{event}"
    if (
        not re.fullmatch(r"[a-z0-9_]+", event)
        or not is_valid_routing_key(routing_key)
        or not delivery_id.strip()
    ):
        raise dci_exc.DCIException("Invalid GitHub webhook headers")
    signature = flask.request.headers.get("X-Hub-Signature-256", "")
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        raise dci_exc.Unauthorized()

    try:
        repository = flask.g.session.execute(
            select(models2.GithubRepository).where(
                models2.GithubRepository.repository_id == repository_id,
                models2.GithubRepository.state == "active",
            )
        ).scalar_one_or_none()
    except sa_exc.SQLAlchemyError:
        logger.exception("Unable to load the GitHub repository")
        raise dci_exc.DCIException(
            "GitHub webhooks service unavailable", status_code=503
        ) from None
    if repository is None:
        raise dci_exc.Unauthorized()
    expected_signature = (
        "sha256="
        + hmac.new(
            repository.secret.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
    )
    if not hmac.compare_digest(expected_signature, signature):
        raise dci_exc.Unauthorized()

    try:
        flask.g.messaging.publish_events(
            {
                "github": {
                    "event": event,
                    "delivery_id": delivery_id,
                    "payload": payload,
                }
            },
            routing_key,
            raise_on_error=True,
            confirm=True,
        )
    except Exception:
        logger.exception("Unable to publish the GitHub webhook")
        raise dci_exc.DCIException(
            "GitHub webhooks service unavailable", status_code=503
        ) from None
    return flask.Response(status=204)
