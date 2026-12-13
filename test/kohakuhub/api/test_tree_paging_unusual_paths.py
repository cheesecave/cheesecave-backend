"""The next-page link of a tree listing works whatever characters the directory name has.

Found on production (2026-12-13): opening a directory named ``261101 小耳朵`` (three levels of it) with more than one page
of entries answered 500. The tree route builds its ``Link: <...>; rel="next"`` from ``request.url.path``, which Starlette
gives already percent-decoded: the CJK characters went into a response header, which must be latin-1
(``UnicodeEncodeError``), and the fallback decorator turned the exception into a 500. ASCII characters that mean something
in a URL (``#``, ``?``, ``%``, ``;``, ``>``, a space) went into the link unencoded too, so the link pointed elsewhere.
"""

from __future__ import annotations

import asyncio
import base64
import json
from urllib.parse import quote, unquote, urlsplit

import httpx
import pytest
from huggingface_hub import CommitOperationAdd, HfApi

CJK = "261101 小耳朵/261101 小耳朵/261101 小耳朵"
# Directory names a person can create that mean something in a URL
ODD = ["a b", "100%", "x#y", "q?r", "semi;colon", "gt>lt<", "plus+sign", "émoji-🙂"]
PER_DIR = 60  # the CJK directory: more than one page of the web's request (limit=50) and of an expanded listing (50)
ODD_PER_DIR = 7  # the other directories are paged with limit=5: two pages each, few files to commit
REPO = "owner/unusual-directory-names"


def _files(directory):
    return [f"{directory}/f{i:02d}.txt" for i in range(PER_DIR if directory == CJK else ODD_PER_DIR)]


async def _run(func, *args, **kwargs):
    return await asyncio.to_thread(func, *args, **kwargs)


@pytest.fixture
async def unusual(live_server_url, hf_api_token):
    """The dataset is made once per module (the backend state is kept within a module) and reused by every test."""
    api = HfApi(endpoint=live_server_url, token=hf_api_token)
    if not await _run(api.repo_exists, REPO, repo_type="dataset"):
        await _run(api.create_repo, REPO, repo_type="dataset", private=True)
        ops = [CommitOperationAdd("README.md", b"# unusual\n")]
        for directory in [CJK] + ODD:
            ops += [CommitOperationAdd(path, path.encode()) for path in _files(directory)]
        await _run(api.create_commit, REPO, repo_type="dataset", operations=ops, commit_message="unusual names")
    return api, REPO, live_server_url, hf_api_token


def _pages(base, token, repo, directory, limit, **params):
    """Follow the Link header the way a browser or requests does; returns the status of every page and every path."""
    url = f"{base}/api/datasets/{repo}/tree/main/{quote(directory)}"
    query = {"limit": str(limit), **params}
    statuses, paths = [], []
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=60) as client:
        while url:
            response = client.get(url, params=query)
            statuses.append(response.status_code)
            if response.status_code != 200:
                break
            paths += [entry["path"] for entry in response.json()]
            url, query = response.links.get("next", {}).get("url"), None
    return statuses, paths


@pytest.mark.hf_client
@pytest.mark.parametrize("directory", [CJK] + ODD)
async def test_every_page_of_a_directory_is_listed(unusual, directory):
    """The request of the web app (limit=50 for the CJK directory) and every page after it, for each directory name."""
    _, repo, base, token = unusual
    limit = 50 if directory == CJK else 5
    statuses, paths = await _run(_pages, base, token, repo, directory, limit, recursive="false")
    assert set(statuses) == {200} and len(statuses) >= 2, (directory, statuses)
    assert sorted(paths) == sorted(_files(directory)), directory


@pytest.mark.hf_client
async def test_the_next_link_is_the_directory_percent_encoded(unusual):
    _, repo, base, token = unusual
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as client:
        response = await client.get(f"{base}/api/datasets/{repo}/tree/main/{quote(CJK)}", params={"limit": "50"})
    assert response.status_code == 200
    link = response.headers["link"]
    assert link.isascii(), link
    next_url = response.links["next"]["url"]
    assert unquote(urlsplit(next_url).path) == f"/api/datasets/{repo}/tree/main/{CJK}"


@pytest.mark.hf_client
async def test_huggingface_hub_lists_a_cjk_directory_with_details(unusual):
    """``list_repo_tree(expand=True)`` (what HfFileSystem's detailed listing uses) pages by 50."""
    api, repo, _, _ = unusual
    entries = await _run(lambda: list(api.list_repo_tree(repo, path_in_repo=CJK, repo_type="dataset", expand=True)))
    assert len(entries) == PER_DIR


@pytest.mark.hf_client
async def test_huggingface_hub_lists_every_odd_directory_recursively_with_details(unusual):
    api, repo, _, _ = unusual
    for directory in ODD:
        entries = await _run(
            lambda d=directory: list(api.list_repo_tree(repo, path_in_repo=d, repo_type="dataset", recursive=True, expand=True))
        )
        assert sorted(e.path for e in entries) == sorted(_files(directory)), directory


@pytest.mark.hf_client
@pytest.mark.parametrize(
    "label, method, path, expected",
    [
        ("an existing CJK file, GET", "GET", "/datasets/{repo}/resolve/main/" + quote(CJK) + "/f00.txt", {302}),
        ("an existing CJK file, HEAD", "HEAD", "/datasets/{repo}/resolve/main/" + quote(CJK) + "/f00.txt", {200}),
        ("a missing CJK file, GET", "GET", "/datasets/{repo}/resolve/main/" + quote(CJK) + "/nothing.txt", {404}),
        ("a missing CJK file, HEAD", "HEAD", "/datasets/{repo}/resolve/main/" + quote(CJK) + "/nothing.txt", {404}),
        ("a missing CJK directory", "GET", "/api/datasets/{repo}/tree/main/" + quote("没有/这个"), {404}),
        ("a CJK revision", "GET", "/api/datasets/{repo}/tree/" + quote("主分支"), {404}),
        ("a CJK revision, resolve", "HEAD", "/datasets/{repo}/resolve/" + quote("主分支") + "/README.md", {404}),
        ("a CJK revision, commits", "GET", "/api/datasets/{repo}/commits/" + quote("主分支"), {404}),
        ("a CJK revision, paths-info", "POST", "/api/datasets/{repo}/paths-info/" + quote("主分支"), {404}),
        # h11 refuses a control character in a header at send time (a 500 that no handler sees)
        ("a NUL in a file name", "HEAD", "/datasets/{repo}/resolve/main/a%00b.txt", {400, 404}),
        ("a NUL in a revision", "HEAD", "/datasets/{repo}/resolve/a%00b/README.md", {400, 404}),
    ],
)
async def test_a_cjk_name_never_makes_a_500(unusual, label, method, path, expected):
    """Other answers that carry a path or a revision in a header (X-Error-Message, Content-Disposition)."""
    _, repo, base, token = unusual
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as client:
        kwargs = {"data": {"paths": ["README.md"]}} if method == "POST" else {}
        response = await client.request(method, base + path.format(repo=repo), **kwargs)
    assert response.status_code in expected, (label, response.status_code, response.text[:200])
