# -*- encoding: utf-8 -*-
#
# Copyright 2015-2024 Red Hat, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

# Global parameters about the API itself
#
import os
import secrets

from datetime import timedelta

HOST = os.getenv("API_HOST", "127.0.0.1")
PORT = int(os.getenv("API_PORT", "5000"))
DEBUG = os.getenv("API_DEBUG", "True").strip().capitalize() == "True"
JSONIFY_PRETTYPRINT_REGULAR = (
    os.getenv("JSONIFY_PRETTYPRINT_REGULAR ", "False").strip().capitalize() == "True"
)

# JWT configuration
SECRET_KEY_LENGTH = 42
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", secrets.token_urlsafe(SECRET_KEY_LENGTH))
JWT_ACCESS_TOKEN_EXPIRES = timedelta(hours=1)
JWT_REFRESH_TOKEN_EXPIRES = timedelta(days=30)
JWT_HEADER_TYPE = "JWTBearer"

# Database (SQLAlchemy) related parameters
#
DB_USER = os.getenv("DB_USER", "dci")
DB_PASSWORD = os.getenv("DB_PASSWORD", "dci")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "dci")
DEFAULT_SQLALCHEMY_DATABASE_URI = (
    "postgresql+psycopg://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}".format(
        db_user=DB_USER,
        db_password=DB_PASSWORD,
        db_host=DB_HOST,
        db_port=DB_PORT,
        db_name=DB_NAME,
    )
)
SQLALCHEMY_DATABASE_URI = os.getenv(
    "SQLALCHEMY_DATABASE_URI_PSYCOPG3", DEFAULT_SQLALCHEMY_DATABASE_URI
)

# The following two lines will output the SQL statements
# executed by SQLAlchemy. Useful while debugging and in
# development. Turned off by default
# --------
SQLALCHEMY_ECHO = os.getenv("SQLALCHEMY_ECHO", "False").strip().capitalize() == "True"
SQLALCHEMY_RECORD_QUERIES = (
    os.getenv("SQLALCHEMY_RECORD_QUERIES", "False").strip().capitalize() == "True"
)
SQLALCHEMY_POOL_SIZE = int(os.getenv("SQLALCHEMY_POOL_SIZE", "5"))
SQLALCHEMY_MAX_OVERFLOW = int(os.getenv("SQLALCHEMY_MAX_OVERFLOW", "25"))

# Stores configuration, to store files and components
# STORE
SWIFT_STORE = "swift"
S3_STORE = "s3"

STORE_ENGINE = os.getenv("STORE_ENGINE", S3_STORE)

# Generic store
STORE_FILES_CONTAINER = os.getenv("STORE_FILES_CONTAINER", "dci-files")
STORE_COMPONENTS_CONTAINER = os.getenv("STORE_COMPONENTS_CONTAINER", "dci-components")
STORE_CERTIFICATION_CONTAINER = os.getenv(
    "STORE_CERTIFICATION_CONTAINER", "certification"
)


# S3/minio Store
STORE_S3_AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "minioadmin")
STORE_S3_AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "minioadmin")
STORE_S3_AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
STORE_S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL")
STORE_S3_SIGNATURE_VERSION = os.getenv("AWS_SIGNATURE_VERSION", "s3v4")

# AMQP Connection
AMQP_BROKER_URL = os.getenv("AMQP_BROKER_URL", "amqp://guest:guest@rabbitmq:5672//")

# Analytics
ANALYTICS_URL = os.getenv("ANALYTICS_URL", "http://dci-analytics:2345")
ANALYTICS_JWT_SECRET = os.getenv("ANALYTICS_JWT_SECRET", "")
ANALYTICS_JWT_AUDIENCE = os.getenv("ANALYTICS_JWT_AUDIENCE", "dci-analytics")
ANALYTICS_JWT_ISSUER = os.getenv("ANALYTICS_JWT_ISSUER", "dci-control-server")
ANALYTICS_JWT_TTL_SECONDS = int(os.getenv("ANALYTICS_JWT_TTL_SECONDS", "300"))


# Logging related parameters
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FORMAT = "[%(asctime)s] %(levelname)-8s %(name)-12s %(message)s"


X_DOMAINS = "*"
X_HEADERS = (
    "Authorization, Content-Type, If-Match, ETag, X-Requested-With, X-Dci-Team-Id"
)
MAX_CONTENT_LENGTH = int(os.getenv("MAX_CONTENT_LENGTH_MB", "20")) * 1024 * 1024
MAX_CSV_SIZE = min(
    int(os.getenv("MAX_CSV_SIZE_MB", "5")) * 1024 * 1024, MAX_CONTENT_LENGTH
)

FILES_UPLOAD_FOLDER = os.getenv(
    "FILES_UPLOAD_FOLDER", "/var/lib/dci-control-server/files"
)

# SSO_PUBLIC_KEY is set by bin/dci-gen-pem-ks-key.py
SSO_PUBLIC_KEY = os.getenv("SSO_PUBLIC_KEY")
SSO_AUDIENCES = os.getenv("SSO_AUDIENCES", "api.dci,dci").split(",")
SSO_READ_ONLY_GROUP = os.getenv("SSO_READ_ONLY_GROUP", "redhat:employees")
SSO_URL = os.getenv("SSO_URL", "https://sso.redhat.com")
SSO_REALM = os.getenv("SSO_REALM", "redhat-external")

CERTIFICATION_URL = os.getenv(
    "CERTIFICATION_URL", "https://access.stage.redhat.com/hydra/rest/cwe/xmlrpc/v2"
)

RHDL_API_URL = os.getenv("RHDL_API_URL", "https://api.rhdl.distributed-ci.io/api/v1")
RHDL_SERVICE_ACCOUNT_ACCESS_KEY = os.getenv("RHDL_SERVICE_ACCOUNT_ACCESS_KEY", "")
RHDL_SERVICE_ACCOUNT_SECRET_KEY = os.getenv("RHDL_SERVICE_ACCOUNT_SECRET_KEY", "")

REQUESTS_TIMEOUT = (
    float(os.getenv("REQUESTS_TIMEOUT_CONNECT", "3.0")),
    float(os.getenv("REQUESTS_TIMEOUT_READ", "10.0")),
)

# Redis connection for authentication tracking
DCI_REDIS_URL = os.getenv("DCI_REDIS_URL", "redis://localhost:6379/0")

# RemoteCI inactivity threshold (in days)
REMOTECI_INACTIVITY_DAYS = int(os.getenv("REMOTECI_INACTIVITY_DAYS", "90"))

# Mailing configuration
DCI_EMAIL_USE_TLS = (
    os.getenv("DCI_EMAIL_USE_TLS", "True").strip().capitalize() == "True"
)
DCI_EMAIL_SERVER = os.getenv("DCI_EMAIL_SERVER", "smtp.corp.redhat.com")
DCI_EMAIL_SERVER_PORT = int(os.getenv("DCI_EMAIL_SERVER_PORT", "587"))
DCI_FROM_EMAIL = os.getenv("DCI_FROM_EMAIL", "no-reply@distributed-ci.io")
DCI_ALERT_EMAIL = os.getenv("DCI_ALERT_EMAIL", "distributed-ci+alerts@redhat.com")
