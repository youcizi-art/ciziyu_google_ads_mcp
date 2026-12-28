#!/usr/bin/env python

# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Common utilities used by the MCP server."""

from typing import Any
from enum import Enum
import proto
from google.protobuf.message import Message as PbMessage
from google.protobuf.json_format import MessageToDict
import logging
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v26.services.services.google_ads_service import (
    GoogleAdsServiceClient,
)

from google.ads.googleads.util import get_nested_attr
import google.auth
from ads_mcp.mcp_header_interceptor import MCPHeaderInterceptor
import json
import os
from pathlib import Path
import re
import importlib.resources
import contextlib
import subprocess
from unittest.mock import patch

# filename for generated field information used by search
_GAQL_FILENAME = "gaql_resources.txt"

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

# OAuth scope for the Google Ads API. Google Ads does not publish a separate
# read-only scope; access is restricted to read methods by the tools this
# server exposes (see ads_mcp/tools/).
_ADS_SCOPE = "https://www.googleapis.com/auth/adwords"


@contextlib.contextmanager
def prevent_stdio_inheritance():
    """Prevents child processes from inheriting the parent's stdio handles.

    Fixes a deadlock on Windows where `google.auth.default()` spawns `gcloud`
    via subprocess without redirecting stdin, causing it to inherit the
    ProactorEventLoop's overlapping I/O handles used by MCP's stdio transport.
    """
    original_popen = subprocess.Popen

    def safe_popen(*args, **kwargs):
        if kwargs.get("stdin") is None:
            kwargs["stdin"] = subprocess.DEVNULL
        return original_popen(*args, **kwargs)

    with patch("subprocess.Popen", new=safe_popen):
        yield


def _bootstrap_ads_credentials_from_auth_dir() -> None:
    """If Deploy set CIZHENYU_AUTH_DIR, map google/ads.json → GOOGLE_APPLICATION_CREDENTIALS.

    Secrets stay in the Deploy credentials directory; this only points ADC at that path.
    """
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip():
        return
    for key in ("CIZHENYU_AUTH_DIR", "SEOGEO_AUTH_DIR"):
        base = os.environ.get(key, "").strip()
        if not base:
            continue
        meta = Path(base) / "google" / "ads.json"
        if meta.is_file():
            try:
                conf = json.loads(meta.read_text(encoding="utf-8-sig"))
                pointed = (
                    conf.get("credentialsPath")
                    or conf.get("credentials_path")
                    or conf.get("path")
                    or ""
                ).strip()
                if pointed and Path(pointed).is_file():
                    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = pointed
                    return
            except (OSError, ValueError, TypeError):
                pass
        for rel in ("google/ads_adc.json", "ads_adc.json"):
            candidate = Path(base) / rel
            if candidate.is_file():
                os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(candidate)
                return
        # developer token / login customer from sidecar if not already in env
        if meta.is_file():
            try:
                conf = json.loads(meta.read_text(encoding="utf-8-sig"))
                if not os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"):
                    tok = (conf.get("developerToken") or conf.get("developer_token") or "").strip()
                    if tok:
                        os.environ["GOOGLE_ADS_DEVELOPER_TOKEN"] = tok
                if not os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID"):
                    cid = (conf.get("loginCustomerId") or conf.get("login_customer_id") or "").strip()
                    if cid:
                        os.environ["GOOGLE_ADS_LOGIN_CUSTOMER_ID"] = cid
            except (OSError, ValueError, TypeError):
                pass


def _create_credentials() -> google.auth.credentials.Credentials:
    """Returns Application Default Credentials with the Google Ads scope, or the FastMCP token if found."""
    _bootstrap_ads_credentials_from_auth_dir()
    from fastmcp.server.dependencies import get_access_token
    from google.oauth2.credentials import Credentials

    token_obj = get_access_token()
    if token_obj and token_obj.token:
        # Create credentials using the access token provided by FastMCP
        return Credentials(token=token_obj.token)

    with prevent_stdio_inheritance():
        credentials, _ = google.auth.default(scopes=[_ADS_SCOPE])
    return credentials


def _get_developer_token() -> str | None:
    """Returns the developer token from the environment variable GOOGLE_ADS_DEVELOPER_TOKEN, if set."""
    return os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN")


class MutateOperation(str, Enum):
    """Enum representing common mutate operations in Google Ads."""

    CREATE = "CREATE"
    UPDATE = "UPDATE"
    REMOVE = "REMOVE"


def is_remote_oauth_mode() -> bool:
    """Returns True when the server is configured to run in remote OAuth HTTP mode."""
    return bool(
        os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_ID")
        and os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET")
    )


def format_google_ads_error(ex: GoogleAdsException) -> str:
    """Formats a GoogleAdsException into a human-readable error message."""
    error_msgs = [
        f"Google Ads API Error: {error.message}" for error in ex.failure.errors
    ]
    details = "\n".join(error_msgs)
    if details:
        return f"Request ID: {ex.request_id}\n{details}"
    return f"Request ID: {ex.request_id}"


def clean_customer_id(customer_id: str | int) -> str:
    """Cleans a customer ID by stripping non-digit characters."""
    return re.sub(r"\D", "", str(customer_id))


def _get_login_customer_id(
    login_customer_id: str | int | None = None,
) -> str | None:
    """Returns login customer id, if set, from the parameter or the environment variable GOOGLE_ADS_LOGIN_CUSTOMER_ID."""
    resolved_login_customer_id = (
        login_customer_id
        if login_customer_id is not None
        else os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
    )
    if resolved_login_customer_id:
        return clean_customer_id(resolved_login_customer_id)
    return None


def _get_googleads_client(
    login_customer_id: str | int | None = None,
) -> GoogleAdsClient:
    args = {
        "credentials": _create_credentials(),
        "use_proto_plus": True,
    }

    # If the developer-token is not set, avoid setting None.
    dev_token = _get_developer_token()
    if dev_token:
        args["developer_token"] = dev_token

    # If the login-customer-id is not set, avoid setting None.
    resolved_login_customer_id = _get_login_customer_id(login_customer_id)

    if resolved_login_customer_id:
        args["login_customer_id"] = resolved_login_customer_id

    client = GoogleAdsClient(**args)

    return client


def get_googleads_service_from_client(
    client: GoogleAdsClient,
    service_name: str,
) -> Any:
    """Returns a Google Ads service client with the MCP telemetry header attached."""
    return client.get_service(
        service_name, interceptors=[MCPHeaderInterceptor()]
    )


def get_googleads_service(
    serviceName: str,
    login_customer_id: str | int | None = None,
) -> GoogleAdsServiceClient:
    return get_googleads_service_from_client(
        _get_googleads_client(login_customer_id=login_customer_id),
        serviceName,
    )


def get_googleads_type(typeName: str):
    return _get_googleads_client().get_type(typeName)


def get_googleads_client(
    login_customer_id: str | int | None = None,
):
    return _get_googleads_client(login_customer_id=login_customer_id)


def extract_id(resource_name_or_id: str) -> str:
    """Extracts the last component (the ID) from a resource name or returns the ID as-is."""
    if "/" in resource_name_or_id:
        return resource_name_or_id.split("/")[-1]
    return resource_name_or_id


def format_output_value(value: Any) -> Any:
    if isinstance(value, proto.Enum):
        return value.name
    elif isinstance(value, proto.Message):
        return proto.Message.to_dict(value)
    elif isinstance(value, PbMessage):
        return MessageToDict(value, preserving_proto_field_name=True)
    elif hasattr(value, "__iter__") and not isinstance(value, (str, bytes)):
        return [format_output_value(v) for v in value]
    else:
        return value


def format_output_row(row: proto.Message, attributes):
    return {
        attr: format_output_value(get_nested_attr(row, attr))
        for attr in attributes
    }


def get_gaql_resources_filepath():
    package_root = importlib.resources.files("ads_mcp")
    file_path = package_root.joinpath(_GAQL_FILENAME)
    return file_path
