"""User text that ends up in a response header is encoded for one (#158).

A header holds Latin-1 only. A next-page ``Link`` built from the decoded request path, and an ``X-Error-Message`` that
repeats a path, a revision or a title the user typed, made the answer a 500 (``UnicodeEncodeError``) as soon as that
text was CJK or an emoji. The end-to-end cases (real services, a live server, ``huggingface_hub``) are in
``test_tree_paging_unusual_paths.py``; these pin each helper and each place on its own.
"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

import pytest
from fastapi import HTTPException
from starlette.requests import Request

ODD = "/api/datasets/owner/demo/tree/main/261101 小耳朵/a;b c/100%/x#y/q?r/back\\slash/émoji-🙂"


def _request(path: str, query: str = "") -> Request:
    """A real Starlette request for ``path`` as the server decodes it (``scope["path"]`` is percent-decoded)."""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "server": ("internal", 80),
            "path": path,
            "root_path": "",
            "query_string": query.encode(),
            "headers": [(b"host", b"internal")],
        }
    )


def _latin1(value: str) -> str:
    value.encode("latin-1")  # raises on anything a header cannot hold
    return value


def test_the_public_url_encodes_the_path_once_and_keeps_its_meaning(monkeypatch):
    from kohakuhub.api.utils import paging

    monkeypatch.setattr(paging.cfg.app, "base_url", "https://hub.example/")
    url = paging.public_url(_request(ODD), [("limit", "50"), ("cursor", "c/小;d")])

    assert url.isascii()
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc) == ("https", "hub.example")  # the configured public URL, not the Host header
    assert unquote(parts.path) == ODD  # decodes back to the very path: nothing lost, nothing encoded twice
    assert "%253F" not in url and "%2523" not in url and "%255C" not in url
    assert ";" not in url.split("?")[0]  # a ';' would cut the URL in requests' and httpx's Link parsers
    assert parts.query == "limit=50&cursor=c%2F%E5%B0%8F%3Bd"
    assert parts.fragment == ""


def test_next_link_and_link_header_use_the_public_url(monkeypatch):
    from kohakuhub.api.utils import paging

    monkeypatch.setattr(paging.cfg.app, "base_url", "https://hub.example")
    request = _request("/api/models/owner/小耳朵", "limit=5&cursor=old&tag=a&tag=b")
    link = paging.link_header(request, "new")["Link"]

    _latin1(link)
    assert link == '<https://hub.example/api/models/owner/%E5%B0%8F%E8%80%B3%E6%9C%B5?limit=5&tag=a&tag=b&cursor=new>; rel="next"'


def test_the_tree_link_uses_the_public_url(monkeypatch):
    from kohakuhub.api.repo.routers import tree as tree_api

    monkeypatch.setattr(tree_api.cfg.app, "base_url", "https://hub.example")
    link = tree_api._build_public_link(_request(ODD, "recursive=false&limit=50"), limit=50, cursor="next")
    assert link.isascii() and unquote(urlsplit(link).path) == ODD
    assert urlsplit(link).query == "recursive=false&limit=50&cursor=next"


async def test_the_commit_history_link_uses_the_public_url(monkeypatch):
    from kohakuhub.api.commit.routers import history

    monkeypatch.setattr(history.cfg.app, "base_url", "https://hub.example")
    request = _request("/api/models/owner/demo/commits/main", "limit=1&after=old&expand[]=formatted")
    link = history._next_page_link(request, "c2")
    assert link == "https://hub.example/api/models/owner/demo/commits/main?limit=1&expand%5B%5D=formatted&after=c2"


# --- X-Error-Message ----------------------------------------------------------------------------------------------


def test_every_error_message_header_can_be_written():
    from kohakuhub.api import collections
    from kohakuhub.api.repo.routers import crud
    from kohakuhub.api.repo.utils import branch_lock
    from kohakuhub.api.commit.routers import operations
    from kohakuhub.api import files

    text = "分支-🙂"
    responses = [
        files._resolve_error(404, "EntryNotFound", f"Entry '{text}' not found"),
        operations._revision_not_found("owner/demo", text),
        operations._bad_path(f"Invalid path {text}", text),
        branch_lock._lost(text),
        collections._err(400, f"Bad title {text}"),
        crud._repo_exists_response("model", "owner/demo", message=f"Repository {text} already exists"),
    ]
    assert all(response is not None for response in responses)
    for response in responses:
        headers = response.headers if isinstance(response, HTTPException) else dict(response.headers)
        message = headers.get("X-Error-Message") or headers.get("x-error-message")
        assert message is not None
        _latin1(message)
        assert "\\u5206" in message  # the character is kept, written as its escape


async def test_a_revision_not_in_history_has_a_writable_message(monkeypatch):
    from types import SimpleNamespace

    from kohakuhub.api.repo.utils import hf

    async def never(*args, **kwargs):
        return False

    monkeypatch.setattr(hf, "ref_in_history", never)
    with pytest.raises(HTTPException) as refused:
        await hf.ensure_revision_in_history(None, SimpleNamespace(full_id="owner/demo"), "repo", "主分支")
    assert refused.value.status_code == 404
    _latin1(refused.value.headers["X-Error-Message"])


async def test_any_http_exception_keeps_its_status_with_unwritable_header_text():
    """The last line: an ``HTTPException`` a future place raises with raw text is still answered with its own status."""
    from kohakuhub.main import _http_exception_handler

    response = await _http_exception_handler(
        _request("/x"), HTTPException(404, detail={"error": "无"}, headers={"X-Error-Message": "无此文件 🙂", "X-Error-Code": "EntryNotFound"})
    )
    assert response.status_code == 404
    assert dict(response.headers)["x-error-message"] == "\\u65e0\\u6b64\\u6587\\u4ef6 \\U0001f642"
    assert dict(response.headers)["x-error-code"] == "EntryNotFound"


def test_a_control_character_is_escaped_too():
    """h11 refuses a header value with a NUL or another control character at send time, after every handler: a 500."""
    from kohakuhub.api.repo.utils.hf import safe_header_value

    value = safe_header_value("Entry 'a\x00b\x01c\x7fd 小' not found")
    _latin1(value)
    assert not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value), value
    assert value == "Entry 'a\\x00b\\x01c\\x7fd \\u5c0f' not found"


def test_a_fallback_source_named_in_cjk_can_be_attributed():
    """``X-Source`` and ``X-Source-URL`` carry the name and URL an administrator gave a fallback source."""
    from types import SimpleNamespace

    from kohakuhub.api.fallback.utils import add_source_headers

    headers = add_source_headers(SimpleNamespace(status_code=200), "镜像源", "https://mirror.example/镜像")
    for value in headers.values():
        _latin1(value)
    assert headers["X-Source"] == "\\u955c\\u50cf\\u6e90"


async def test_the_http_exception_handler_is_the_one_the_app_uses(app, client):
    """Not only the function: the application answers an ``HTTPException`` with raw text through it."""
    from fastapi.routing import APIRoute

    async def raises():
        raise HTTPException(404, detail={"error": "无"}, headers={"X-Error-Message": "无此文件 🙂", "X-Error-Code": "EntryNotFound"})

    app.add_api_route("/__test__/raw-header-text", raises, methods=["GET"])
    try:
        response = await client.get("/__test__/raw-header-text")
    finally:
        app.router.routes[:] = [r for r in app.router.routes if not (isinstance(r, APIRoute) and r.path == "/__test__/raw-header-text")]
    assert response.status_code == 404
    assert response.headers["x-error-message"] == "\\u65e0\\u6b64\\u6587\\u4ef6 \\U0001f642"
