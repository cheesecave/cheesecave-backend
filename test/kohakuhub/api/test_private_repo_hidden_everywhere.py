"""A private repository the caller may not see is answered like a repository that does not exist, on every route (CC-SEC-06).

The baseline has the private dataset ``acme-labs/private-dataset``; the anonymous caller and ``outsider`` cannot read it.
For every route of the application that names a repository in its path (and the few that name it in the body) the
answer for that dataset must be the answer for a name that exists nowhere: same status, same body, same headers.

The test reads the routes from the application's own OpenAPI document, so a route added later is checked too. A route
whose example request is refused by validation (422) before it reaches the handler cannot say anything and is skipped;
that the test judges a large number of routes is asserted, so it cannot pass by skipping everything.

Before the fix, a caller who was signed in but could not read the repository got ``403 You don't have permission to
modify repository '<id>'`` from every route that asks for write or delete permission, and a different JSON ``404``
from commit, preupload, resolve, the quota and the Xet token routes: both said that the repository exists.
"""

import json
import re

import pytest

from test.kohakuhub.support.live_server import start_live_server, stop_live_server
from test.kohakuhub.support.scenario_hf_server import build_scenario_hf_app

# (namespace, name, type) of the private repositories: one of an organization, one of a user
PRIVATES = [("acme-labs", "private-dataset", "dataset"), ("owner", "private-model", "model")]
PRIVATE = PRIVATES[0][:2]
VOLATILE = {"x-request-id", "date", "server"}
FILL = {
    "revision": "main",
    "path": "README.md",
    "branch": "main",
    "ref": "main",
    "tag": "v1",
    "source_ref": "main",
    "destination_branch": "dev",
    "filename": "README.md",
    "oid": "0" * 64,
    "upload_id": "u1",
}
# Routes that name the repository in the body
BODY_ROUTES = [
    ("DELETE", "/api/repos/delete", lambda ns, name, t: {"type": t, "name": name, "organization": ns}),
    ("POST", "/api/repos/move", lambda ns, name, t: {"fromRepo": f"{ns}/{name}", "toRepo": "outsider/moved-elsewhere", "type": t}),
    ("POST", "/api/repos/squash", lambda ns, name, t: {"repo": f"{ns}/{name}", "type": t}),
]


def _example(schemas, node, depth=0):
    """A request body that passes validation, from the OpenAPI schema."""
    if not isinstance(node, dict) or depth > 4:
        return "x"
    if "$ref" in node:
        return _example(schemas, schemas.get(node["$ref"].split("/")[-1], {}), depth + 1)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in node:
            parts = [p for p in node[key] if p.get("type") != "null"]
            return _example(schemas, parts[0] if parts else {}, depth + 1)
    kind = node.get("type")
    if "default" in node and kind != "object":
        return node["default"]
    if "enum" in node:
        return node["enum"][0]
    if kind == "object" or "properties" in node:
        required = node.get("required", [])
        return {k: _example(schemas, v, depth + 1) for k, v in node.get("properties", {}).items() if k in required}
    return {"array": [], "integer": 1, "number": 1.0, "boolean": False}.get(kind, "x")


def _requests(spec):
    """(method, path template, path parameter names, request kwargs) of every route naming a repository."""
    schemas = spec.get("components", {}).get("schemas", {})
    for path, operations in sorted(spec["paths"].items()):
        names = re.findall(r"\{([^}:]+)(?::path)?\}", path)
        if "namespace" not in names or not ({"name", "repo_name"} & set(names)) or path.startswith("/admin"):
            continue
        for method, operation in operations.items():
            method = method.upper()
            if method not in ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"):
                continue
            content = operation.get("requestBody", {}).get("content", {})
            kwargs = {}
            if "application/json" in content:
                kwargs = {"json": _example(schemas, content["application/json"].get("schema", {}))}
            elif "application/x-www-form-urlencoded" in content or "multipart/form-data" in content:
                form = content.get("application/x-www-form-urlencoded") or content["multipart/form-data"]
                kwargs = {"data": _example(schemas, form.get("schema", {}))}
            yield method, path, names, kwargs


def _fill(path, names, repo, repo_type):
    for n in names:
        value = (
            repo[0] if n == "namespace" else repo[1] if n in ("name", "repo_name") else repo_type if n in ("repo_type", "type") else FILL.get(n, "x")
        )
        path = re.sub(r"\{" + n + r"(?::path)?\}", value, path)
    return path


def _wire(response, repo):
    """Status, body and every header that is not per-request, with the repository's names taken out."""
    ns, name = repo

    def clean(text):
        return text.replace(f"{ns}/{name}", "<repo>").replace(name, "<name>").replace(ns, "<ns>")

    headers = {k.lower(): clean(v) for k, v in response.headers.items() if k.lower() not in VOLATILE}
    headers.pop("content-length", None)  # follows from the body, compared below
    return response.status_code, clean(response.text), headers


@pytest.fixture(scope="module")
def scenario_mock_url():
    handle = start_live_server(build_scenario_hf_app())
    try:
        yield handle.base_url
    finally:
        stop_live_server(handle)


@pytest.fixture(params=["fallback off", "404_repo_not_found", "401_bare_anti_enum"])
def fallback(request, backend_test_state, scenario_mock_url):
    cfg = backend_test_state.modules.config_module.cfg
    cache = backend_test_state.modules.fallback_cache_module
    old = (list(cfg.fallback.sources), cfg.fallback.enabled)
    cfg.fallback.enabled = request.param != "fallback off"
    cfg.fallback.sources = (
        [{"url": f"{scenario_mock_url}/scenario/{request.param}", "name": "Mock", "source_type": "huggingface", "priority": 1}]
        if cfg.fallback.enabled
        else []
    )
    cache.get_cache().clear()
    try:
        yield request.param
    finally:
        cfg.fallback.sources, cfg.fallback.enabled = old
        cache.get_cache().clear()


async def _judge(caller, who, spec, private_repo):
    ns, name, repo_type = private_repo
    private = (ns, name)
    missing_repos = [(ns, f"no-such-{repo_type}"), ("no-such-org", f"no-such-{repo_type}")]
    judged, skipped, differ = 0, 0, []
    todo = [(m, p, n, kw, None) for m, p, n, kw in _requests(spec)]
    todo += [(m, p, [], {}, body) for m, p, body in BODY_ROUTES]
    for method, path, names, kwargs, body in todo:
        private_kwargs = {"json": body(ns, name, repo_type)} if body else kwargs
        answer = await caller.request(method, _fill(path, names, private, repo_type), **private_kwargs)
        if answer.status_code == 422:
            skipped += 1
            continue
        judged += 1
        for missing in missing_repos:
            missing_kwargs = {"json": body(*missing, repo_type)} if body else kwargs
            other = await caller.request(method, _fill(path, names, missing, repo_type), **missing_kwargs)
            a, b = _wire(answer, private), _wire(other, missing)
            if a != b:
                differ.append(f"{who}: {method} {path}\n      private: {a[0]} {a[1][:90]!r} {a[2]}\n      missing: {b[0]} {b[1][:90]!r} {b[2]}")
                break
    return judged, skipped, differ


async def test_every_route_answers_a_private_repository_like_a_missing_one(app, client, outsider_client, fallback):
    from kohakuhub.db import Repository, User
    from test.kohakuhub.support.factories import make_repo

    if Repository.get_or_none((Repository.namespace == "owner") & (Repository.name == "private-model")) is None:
        make_repo(User.get(User.username == "owner"), "private-model", repo_type="model", private=True)
    spec = app.openapi()
    problems, judged_total, skipped_total = [], 0, 0
    for private_repo in PRIVATES:
        for who, caller in (("anonymous", client), ("signed in, no access", outsider_client)):
            judged, skipped, differ = await _judge(caller, f"{who}, {private_repo[2]} of {private_repo[0]}", spec, private_repo)
            judged_total += judged
            skipped_total += skipped
            problems += differ
    assert judged_total >= 160, f"only {judged_total} requests were judged: the example requests are refused before the handlers"
    assert skipped_total <= 12, f"{skipped_total} routes were not judged (422 before the handler)"
    assert not problems, f"{len(problems)} routes tell a private repository from a missing one ({fallback}):\n  " + "\n  ".join(problems)


async def test_a_caller_who_can_read_but_not_write_still_gets_the_403(visitor_client):
    """The visitor of the organization sees the private dataset: for them the repository exists, and a write is refused."""
    response = await visitor_client.post(
        "/api/datasets/acme-labs/private-dataset/branch", json={"branch": "side"}
    )
    assert response.status_code == 403
    assert "private-dataset" in json.dumps(response.json())


async def test_the_owner_side_of_the_routes_still_works(member_client):
    """An administrator of the organization reads the quota of the private dataset as before."""
    response = await member_client.get("/api/quota/repo/dataset/acme-labs/private-dataset")
    assert response.status_code == 200
    assert response.json()["repo_id"] == "acme-labs/private-dataset"


# --- what a content hash or a count can still tell (found by the review of this change) --------------------------------


def _private_dataset_hash():
    """The sha256 of a file the baseline committed to the private dataset (nothing public holds it)."""
    from kohakuhub.db import File, Repository

    row = (
        File.select(File.sha256)
        .join(Repository, on=(File.repository == Repository.id))
        .where((Repository.full_id == "acme-labs/private-dataset") & (File.is_deleted == False))
        .first()
    )
    assert row is not None, "the baseline has no file in the private dataset"
    return row.sha256


async def test_a_content_hash_of_a_private_file_is_an_unknown_hash_for_whoever_cannot_read_it(client, outsider_client):
    """``/reconstructions/<sha256>`` named the private repository in its 404 and said "not found" for an unknown hash."""
    known, unknown = _private_dataset_hash(), "f" * 64
    for caller in (client, outsider_client):
        asked = await caller.get(f"/reconstructions/{known}")
        other = await caller.get(f"/reconstructions/{unknown}")
        assert asked.status_code == other.status_code == 404
        assert asked.text.replace(known, "<sha>") == other.text.replace(unknown, "<sha>")
        assert "private-dataset" not in asked.text and "private-dataset" not in str(dict(asked.headers))
        assert {k: v for k, v in asked.headers.items() if k not in VOLATILE | {"content-length"}} == {
            k: v for k, v in other.headers.items() if k not in VOLATILE | {"content-length"}
        }


async def test_a_member_still_reads_the_reconstruction_of_a_private_file(member_client):
    response = await member_client.get(f"/reconstructions/{_private_dataset_hash()}")
    assert response.status_code == 200


async def test_the_organization_counts_only_the_repositories_the_caller_may_read(client, outsider_client, member_client):
    """``repo_count`` of ``GET /org/<org>`` counted private repositories for anonymous callers."""
    anonymous = (await client.get("/org/acme-labs")).json()["repo_count"]
    outsider = (await outsider_client.get("/org/acme-labs")).json()["repo_count"]
    member = (await member_client.get("/org/acme-labs")).json()["repo_count"]

    assert anonymous == outsider == {"model": 0, "dataset": 0, "space": 0, "total": 0}
    assert member["dataset"] == 1 and member["total"] == 1
