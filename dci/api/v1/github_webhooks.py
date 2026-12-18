# Copyright (C) Red Hat, Inc
# SPDX-License-Identifier: Apache-2.0

from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
import re

import flask
from sqlalchemy import exc as sa_exc, func, select, update

from dci import decorators
from dci.api.v1 import api, base
from dci.common import exceptions as dci_exc, utils
from dci.common.messaging import is_valid_routing_key
from dci.common.schemas import (
    check_and_get_args,
    clean_json_with_schema,
    create_github_organization_schema,
    create_github_repository_schema,
    is_valid_github_name,
    update_github_organization_schema,
    update_github_repository_schema,
)
from dci.db import declarative, models2

logger = logging.getLogger(__name__)


def _require_admin_or_epm(identity):
    if identity.is_not_super_admin() and identity.is_not_epm():
        raise dci_exc.Unauthorized()


def _registry_values(schema):
    try:
        return clean_json_with_schema(schema, flask.request.get_json(silent=True))
    except dci_exc.DCIException:
        raise dci_exc.DCIException("Invalid GitHub registry data") from None


@contextmanager
def _database_errors():
    # Database exceptions can include SQL parameters containing the secret.
    try:
        yield
    except sa_exc.IntegrityError:
        flask.g.session.rollback()
        raise dci_exc.DCIException(
            "GitHub registry constraint conflict", status_code=409
        ) from None
    except sa_exc.SQLAlchemyError:
        flask.g.session.rollback()
        raise dci_exc.DCIException(
            "GitHub registry service unavailable", status_code=503
        ) from None


def _resource_response(resource, envelope, status=200):
    response = flask.jsonify({envelope: resource})
    response.status_code = status
    response.headers["ETag"] = resource["etag"]
    return response


def _create_registration(model, schema, envelope):
    values = _registry_values(schema)
    with _database_errors():
        resource = model(**values)
        flask.g.session.add(resource)
        flask.g.session.flush()
        flask.g.session.refresh(resource)
        serialized = resource.serialize()
        flask.g.session.commit()
    return _resource_response(serialized, envelope, 201)


def _list_registrations(model, envelope):
    args = check_and_get_args(flask.request.args.to_dict())
    query = select(model).where(model.state != "archived")
    try:
        query = declarative.handle_args(
            query, model, args, excluded_columns=("secret",)
        )
    except (ValueError, TypeError):
        raise dci_exc.DCIException("Invalid GitHub registry filters") from None
    with _database_errors():
        count = flask.g.session.execute(
            select(func.count()).select_from(query.subquery())
        ).scalar()
        resources = flask.g.session.execute(
            declarative.handle_pagination(query, args)
        ).scalars()
        serialized = [resource.serialize() for resource in resources]
    return flask.jsonify({envelope: serialized, "_meta": {"count": count}})


def _get_registration(model, resource_id, envelope):
    with _database_errors():
        resource = base.get_resource_orm(model, resource_id).serialize()
    return _resource_response(resource, envelope)


def _write_registration(model, resource_id, values):
    with _database_errors():
        resource = base.get_resource_orm(model, resource_id)
        etag = utils.check_and_get_etag(flask.request.headers)
        if resource.etag != etag:
            raise dci_exc.DCIException("GitHub registry ETag mismatch", status_code=409)
        if values:
            # Keep the version predicate in the UPDATE: checking the loaded object
            # alone would allow concurrent requests to overwrite each other.
            resource = flask.g.session.execute(
                update(model)
                .where(
                    model.id == resource_id,
                    model.state != "archived",
                    model.etag == etag,
                )
                .values(**values, etag=utils.gen_etag())
                .returning(model)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if resource is None:
                flask.g.session.rollback()
                raise dci_exc.DCIException(
                    "GitHub registry ETag mismatch", status_code=409
                )
            serialized = resource.serialize()
            flask.g.session.commit()
        else:
            serialized = resource.serialize()
    return serialized


@api.route("/github/webhooks/repositories", methods=["POST"])
@decorators.login_required
def create_github_repository(identity):
    _require_admin_or_epm(identity)
    return _create_registration(
        models2.GithubRepository, create_github_repository_schema, "github_repository"
    )


@api.route("/github/webhooks/repositories", methods=["GET"])
@decorators.login_required
def get_github_repositories(identity):
    _require_admin_or_epm(identity)
    return _list_registrations(models2.GithubRepository, "github_repositories")


@api.route("/github/webhooks/repositories/<uuid:repository_id>", methods=["GET"])
@decorators.login_required
def get_github_repository(identity, repository_id):
    _require_admin_or_epm(identity)
    return _get_registration(
        models2.GithubRepository, repository_id, "github_repository"
    )


@api.route("/github/webhooks/repositories/<uuid:repository_id>", methods=["PUT"])
@decorators.login_required
def update_github_repository(identity, repository_id):
    _require_admin_or_epm(identity)
    values = _registry_values(update_github_repository_schema)
    resource = _write_registration(models2.GithubRepository, repository_id, values)
    return _resource_response(resource, "github_repository")


@api.route("/github/webhooks/repositories/<uuid:repository_id>", methods=["DELETE"])
@decorators.login_required
def delete_github_repository(identity, repository_id):
    _require_admin_or_epm(identity)
    _write_registration(models2.GithubRepository, repository_id, {"state": "archived"})
    return flask.Response(status=204)


@api.route("/github/webhooks/organizations", methods=["POST"])
@decorators.login_required
def create_github_organization(identity):
    _require_admin_or_epm(identity)
    return _create_registration(
        models2.GithubOrganization,
        create_github_organization_schema,
        "github_organization",
    )


@api.route("/github/webhooks/organizations", methods=["GET"])
@decorators.login_required
def get_github_organizations(identity):
    _require_admin_or_epm(identity)
    return _list_registrations(models2.GithubOrganization, "github_organizations")


@api.route("/github/webhooks/organizations/<uuid:organization_id>", methods=["GET"])
@decorators.login_required
def get_github_organization(identity, organization_id):
    _require_admin_or_epm(identity)
    return _get_registration(
        models2.GithubOrganization, organization_id, "github_organization"
    )


@api.route("/github/webhooks/organizations/<uuid:organization_id>", methods=["PUT"])
@decorators.login_required
def update_github_organization(identity, organization_id):
    _require_admin_or_epm(identity)
    values = _registry_values(update_github_organization_schema)
    resource = _write_registration(models2.GithubOrganization, organization_id, values)
    return _resource_response(resource, "github_organization")


@api.route("/github/webhooks/organizations/<uuid:organization_id>", methods=["DELETE"])
@decorators.login_required
def delete_github_organization(identity, organization_id):
    _require_admin_or_epm(identity)
    _write_registration(
        models2.GithubOrganization, organization_id, {"state": "archived"}
    )
    return flask.Response(status=204)


def _invalid_json_constant(value):
    raise ValueError("Invalid JSON constant")


def _valid_github_id(value):
    return type(value) is int and 0 < value < 2**63


def _webhook_target(payload):
    target_type = flask.request.headers.get("X-GitHub-Hook-Installation-Target-Type")
    target_id = flask.request.headers.get("X-GitHub-Hook-Installation-Target-ID", "")
    if (
        target_type not in ("repository", "organization")
        or not re.fullmatch(r"[0-9]{1,19}", target_id)
        or not _valid_github_id(int(target_id))
    ):
        raise dci_exc.DCIException("Invalid GitHub webhook target headers")
    target_id = int(target_id)
    target = payload.get(target_type)
    if (
        not isinstance(target, dict)
        or not _valid_github_id(target.get("id"))
        or target["id"] != target_id
    ):
        raise dci_exc.DCIException("GitHub webhook target does not match payload")
    if target_type == "repository":
        owner, name = _repository_names(target)
        return models2.GithubRepository, (
            models2.GithubRepository.organization_name == owner,
            models2.GithubRepository.name == name,
        )
    organization_name = _organization_name(payload)
    repository = payload.get("repository")
    if repository is not None:
        owner, _ = _repository_names(repository)
        if owner != organization_name:
            raise dci_exc.DCIException(
                "GitHub repository owner does not match organization"
            )
    return models2.GithubOrganization, (
        models2.GithubOrganization.name == organization_name,
    )


def _repository_names(repository):
    if not isinstance(repository, dict) or not _valid_github_id(repository.get("id")):
        raise dci_exc.DCIException("Invalid GitHub repository id")
    full_name = repository.get("full_name")
    if not isinstance(full_name, str):
        raise dci_exc.DCIException("Invalid GitHub repository full name")
    names = full_name.split("/")
    if len(names) != 2 or not all(is_valid_github_name(name) for name in names):
        raise dci_exc.DCIException("Invalid GitHub repository full name")
    return names


def _organization_name(payload):
    organization = payload.get("organization")
    login = organization.get("login") if isinstance(organization, dict) else None
    if not is_valid_github_name(login):
        raise dci_exc.DCIException("Invalid GitHub organization login")
    return login


def _webhook_routing_key(payload, event):
    repository = payload.get("repository")
    if repository is not None:
        owner, name = _repository_names(repository)
        return f"github.{owner}.{name}.{event}"
    return f"github.{_organization_name(payload)}.{event}"


@api.route("/github/webhooks", methods=["POST"])
def receive_github_webhook():
    if not flask.request.is_json:
        raise dci_exc.DCIException("Expected application/json", status_code=415)
    raw_body = flask.request.get_data()
    try:
        payload = json.loads(raw_body, parse_constant=_invalid_json_constant)
    except ValueError:
        raise dci_exc.DCIException("Invalid GitHub webhook payload") from None
    if not isinstance(payload, dict):
        raise dci_exc.DCIException("Invalid GitHub webhook payload")
    model, target_filters = _webhook_target(payload)
    event = flask.request.headers.get("X-GitHub-Event", "")
    delivery_id = flask.request.headers.get("X-GitHub-Delivery", "")
    routing_key = _webhook_routing_key(payload, event)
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
        registration = flask.g.session.execute(
            select(model).where(*target_filters, model.state == "active")
        ).scalar_one_or_none()
    except sa_exc.SQLAlchemyError:
        flask.g.session.rollback()
        logger.error("Unable to load the GitHub webhook registration")
        raise dci_exc.DCIException(
            "GitHub webhooks service unavailable", status_code=503
        ) from None
    if registration is None:
        raise dci_exc.Unauthorized()
    expected_signature = (
        "sha256="
        + hmac.new(
            registration.secret.encode("utf-8"), raw_body, hashlib.sha256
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
