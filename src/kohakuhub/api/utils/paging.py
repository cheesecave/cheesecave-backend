"""``Link: <url>; rel="next"`` (RFC 8288), how the Hub pages a bare JSON array."""

from __future__ import annotations

from urllib.parse import quote, urlencode

from fastapi import Request

from kohakuhub.config import cfg


def _encoded_path(request) -> str:
    """The request's path, percent-encoded once, ready for a URL in a header (#158).

    ``scope["path"]`` is the decoded path. ``request.url.path`` is not usable: Starlette builds it from that decoded
    path and escapes only ``?``, ``#`` and ``\\``, so a CJK name or an emoji in it cannot go into a header (latin-1)
    and a ``;`` cuts the URL in ``requests``' and ``httpx``' Link parsers; quoting it again would turn its ``%3F``
    into ``%253F``. ``raw_path`` is what the client sent, not normalised, and not under the public base URL.
    """
    scope = getattr(request, "scope", None)
    # (a request without a scope is a test double whose ``url.path`` is the decoded path already)
    path = scope["path"] if isinstance(scope, dict) and "path" in scope else request.url.path
    return quote(path, safe="/")


def public_url(request, params) -> str:
    """Absolute public URL (the configured base URL) of this request's path with the query ``params``."""
    return f"{cfg.app.base_url.rstrip('/')}{_encoded_path(request)}?{urlencode(params)}"


def next_link(request: Request, cursor: str) -> str:
    """Absolute URL of the same request with ``cursor`` replaced (repeated parameters kept)."""
    kept = [(n, v) for n, v in request.query_params.multi_items() if n != "cursor"]
    kept.append(("cursor", cursor))
    return public_url(request, kept)


def link_header(request: Request, cursor: str | None) -> dict[str, str]:
    """The response headers for a page whose next page starts at ``cursor`` (none on the last page)."""
    return {"Link": f'<{next_link(request, cursor)}>; rel="next"'} if cursor else {}
