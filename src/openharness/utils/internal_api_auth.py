"""Helpers for forwarding the current HSJM user token to internal APIs."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

from openharness.config.settings import Settings, load_settings

USER_BEARER_TOKEN_ENV = "HSJM_USER_BEARER_TOKEN"

_DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
}


def make_hsjm_auth_metadata(token: str | None) -> dict[str, str]:
    """Build runtime metadata for the current HSJM user token."""
    token = (token or "").strip()
    return {"token": token} if token else {}


def resolve_hsjm_user_token(
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Return the current HSJM user token from tool metadata or task env."""
    if metadata:
        raw_auth = metadata.get("hsjm_auth")
        if isinstance(raw_auth, Mapping):
            token = raw_auth.get("token")
            if isinstance(token, str) and token.strip():
                return _normalize_bearer_token(token)
    return _normalize_bearer_token(os.environ.get(USER_BEARER_TOKEN_ENV, ""))


def resolve_internal_api_url(url: str, settings: Settings | None = None) -> str:
    """Resolve relative API paths against the configured service origin.

    Agent gateway routes use ``internal_api.agent_api_base_url``.  The agent
    target is deliberately independent from the C# API target so deployments
    cannot silently write through a gateway in another environment.
    """
    raw = url.strip()
    if not raw:
        return raw
    parsed = urlparse(raw)
    if parsed.scheme:
        return raw

    resolved_settings = settings or load_settings()
    if _is_mes_api_path(raw):
        from openharness.utils.mes_agent_auth import resolve_mes_url

        return resolve_mes_url(raw, resolved_settings)
    if _is_agent_api_path(raw):
        base_url = resolve_agent_api_base_url(resolved_settings)
        relative_path = _agent_api_relative_path(raw, base_url)
    else:
        base_url = resolved_settings.internal_api.base_url.strip()
        relative_path = raw.lstrip("/")
    if not base_url:
        return raw
    return _join_internal_path(base_url, relative_path)


def resolve_agent_api_base_url(settings: Settings | None = None) -> str:
    """Return the explicitly configured agent gateway base URL."""
    resolved_settings = settings or load_settings()
    return resolved_settings.internal_api.agent_api_base_url.strip().rstrip("/")


def is_internal_api_url(url: str, settings: Settings | None = None) -> bool:
    """Return whether a URL origin is configured for token forwarding."""
    resolved_settings = settings or load_settings()
    target_origin = normalized_origin(url)
    if target_origin is None:
        return False
    allowlist = {
        origin
        for item in [
            *resolved_settings.internal_api.allowlist,
            resolve_agent_api_base_url(resolved_settings),
        ]
        for origin in [normalized_origin(item)]
        if origin is not None
    }
    return target_origin in allowlist


def _is_mes_api_path(url: str) -> bool:
    path = _decoded_path(url).lower()
    return path == "/mes-api" or path.startswith("/mes-api/")


def _is_agent_api_path(url: str) -> bool:
    path = _decoded_path(url).lower()
    return path == "/agent/api" or path.startswith("/agent/api/")


def _agent_api_relative_path(raw: str, base_url: str) -> str:
    """Avoid duplicating /agent/api/v1 when the configured base includes it."""
    normalized = raw.lstrip("/")
    base_path = urlparse(base_url).path.lower().rstrip("/")
    prefix = "agent/api/v1"
    if base_path.endswith(f"/{prefix}") or base_path == prefix:
        if normalized.lower() == prefix:
            return ""
        if normalized.lower().startswith(prefix + "/"):
            return normalized[len(prefix) + 1 :]
    return normalized


def _join_internal_path(base_url: str, relative_path: str) -> str:
    """Join an internal path without letting URL-like suffixes replace the origin."""
    parsed_base = urlparse(base_url)
    without_fragment, fragment_separator, fragment = relative_path.partition("#")
    suffix, query_separator, query = without_fragment.partition("?")
    base_path = parsed_base.path.rstrip("/")
    suffix_path = suffix.lstrip("/").replace("\\", "/")
    combined_path = f"{base_path}/{suffix_path}" if suffix_path else base_path or "/"
    return parsed_base._replace(
        path=combined_path,
        params="",
        query=query if query_separator else "",
        fragment=fragment if fragment_separator else "",
    ).geturl()


def _decoded_path(url: str) -> str:
    path = urlparse(url).path
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    return path


def apply_internal_api_auth(
    url: str,
    headers: Mapping[str, str] | None = None,
    *,
    metadata: Mapping[str, Any] | None = None,
    settings: Settings | None = None,
) -> tuple[str, dict[str, str], bool]:
    """Resolve URL and add Authorization when it targets an allowed internal API."""
    resolved_settings = settings or load_settings()
    resolved_url = resolve_internal_api_url(url, resolved_settings)
    next_headers = dict(headers or {})
    if _has_authorization_header(next_headers):
        return resolved_url, next_headers, False
    if not is_internal_api_url(resolved_url, resolved_settings):
        return resolved_url, next_headers, False
    token = resolve_hsjm_user_token(metadata)
    if not token:
        return resolved_url, next_headers, False
    next_headers["Authorization"] = f"Bearer {token}"
    return resolved_url, next_headers, True


def _normalize_bearer_token(value: str) -> str:
    token = (value or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def normalized_origin(url: str) -> str | None:
    """Normalize a URL or origin string to scheme://host:port."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    port = parsed.port or _DEFAULT_PORTS[parsed.scheme]
    host = parsed.hostname.lower()
    return f"{parsed.scheme.lower()}://{host}:{port}"


def _has_authorization_header(headers: Mapping[str, str]) -> bool:
    return any(key.lower() == "authorization" for key in headers)
