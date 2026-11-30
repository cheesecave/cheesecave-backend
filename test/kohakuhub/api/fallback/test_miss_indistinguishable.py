"""A repository the caller may not see and one that does not exist answer alike (CC-SEC-06).

A private repository the caller cannot read is hidden on purpose: the global handler answers ``404`` + ``RepoNotFound`` with
an empty body and the upstream chain is never asked. A name that exists nowhere locally goes through the chain, and when
every source misses it, the aggregate answer used to carry a JSON body listing the sources and an ``X-Source-Count`` header.
The two answers differed, so anyone could tell a private repository from a free name on ``info``, ``revision``, ``tree``,
``paths-info`` and ``resolve``.

The chain, its trace and its simulation are not changed: only what reaches the caller when the miss is "repository not
found". Upstream answers that mean something else (gated, disabled, server error, a missing file) are not touched.
"""

from __future__ import annotations

import pytest

from test.kohakuhub.support.live_server import start_live_server, stop_live_server
from test.kohakuhub.support.scenario_hf_server import build_scenario_hf_app

# The baseline has the private dataset ``acme-labs/private-dataset``; ``outsider`` cannot read it.
PRIVATE = "acme-labs/private-dataset"
MISSING = ["acme-labs/no-such-dataset", "no-such-org/no-such-dataset", "owner/no-such-dataset"]

# The upstream says the repository is not there, in each of the ways the Hub does (an anonymous caller gets the bare 401,
# one with a token the 404 with its code). ``404_bare`` is a 404 without any code: Hugging Face never answers that, and for
# a per-file call (``paths-info``, ``resolve``) it can only mean "the file is not there", so only the repository-level
# calls are compared for it.
REPO_MISSES = ["404_repo_not_found", "401_bare_anti_enum", "404_bare"]
PER_FILE = {"paths-info", "resolve GET", "resolve HEAD"}

# Headers that are different on every request, or that the transport adds.
VOLATILE = {"x-request-id", "date", "server"}


def _routes(repo_id):
    """(label, method, path, form fields) for every fallback-decorated read of a dataset."""
    return [
        ("info", "GET", f"/api/datasets/{repo_id}", None),
        ("revision", "GET", f"/api/datasets/{repo_id}/revision/main", None),
        ("tree", "GET", f"/api/datasets/{repo_id}/tree/main", None),
        ("paths-info", "POST", f"/api/datasets/{repo_id}/paths-info/main", {"paths": ["README.md"]}),
        ("resolve GET", "GET", f"/datasets/{repo_id}/resolve/main/README.md", None),
        ("resolve HEAD", "HEAD", f"/datasets/{repo_id}/resolve/main/README.md", None),
    ]


def _wire(response):
    """What a caller can observe: status, body and every header but the per-request ones."""
    headers = {k.lower(): v for k, v in response.headers.items() if k.lower() not in VOLATILE}
    return response.status_code, response.content, headers


@pytest.fixture(scope="module")
def scenario_mock_url():
    handle = start_live_server(build_scenario_hf_app())
    try:
        yield handle.base_url
    finally:
        stop_live_server(handle)


@pytest.fixture
def chain(backend_test_state, scenario_mock_url):
    """``chain(*scenarios)``: the fallback chain is one source per scenario of the mock upstream."""
    cfg = backend_test_state.modules.config_module.cfg
    cache = backend_test_state.modules.fallback_cache_module
    old_sources, old_enabled = list(cfg.fallback.sources), cfg.fallback.enabled
    cfg.fallback.enabled = True

    def configure(*names):
        cfg.fallback.sources = [
            {"url": f"{scenario_mock_url}/scenario/{n}", "name": f"Mock-{n}-{i}", "source_type": "huggingface", "priority": i + 1}
            for i, n in enumerate(names)
        ]
        cache.get_cache().clear()

    cache.get_cache().clear()
    try:
        yield configure
    finally:
        cfg.fallback.sources, cfg.fallback.enabled = old_sources, old_enabled
        cache.get_cache().clear()


async def _call(client, method, path, body):
    return await client.request(method, path, data=body) if body is not None else await client.request(method, path)


@pytest.mark.parametrize("scenario", REPO_MISSES)
async def test_a_missing_repository_is_answered_like_a_private_one(chain, client, outsider_client, scenario):
    """Anonymous and signed-in callers who may not read the private dataset get the answer a free name gets."""
    chain(scenario)
    for caller, who in ((client, "anonymous"), (outsider_client, "outsider")):
        for label, method, path, body in _routes(PRIVATE):
            if scenario == "404_bare" and label in PER_FILE:
                continue
            private = await _call(caller, method, path, body)
            assert private.status_code == 404, (who, label, private.status_code)
            assert private.headers["x-error-code"] == "RepoNotFound", (who, label)
            for missing_id in MISSING:
                miss = await _call(caller, method, path.replace(PRIVATE, missing_id), body)
                private_wire, miss_wire = _wire(private), _wire(miss)
                # the message names the repository that was asked for, so compare it with that name taken out
                private_wire[2]["x-error-message"] = private_wire[2]["x-error-message"].replace(PRIVATE, "<repo>")
                miss_wire[2]["x-error-message"] = miss_wire[2]["x-error-message"].replace(missing_id, "<repo>")
                assert miss_wire == private_wire, (who, label, scenario, missing_id)


async def test_the_message_of_a_missing_repository_is_the_one_of_a_private_one(chain, client):
    chain("404_repo_not_found")
    private = await client.get(f"/api/datasets/{PRIVATE}")
    missing = await client.get("/api/datasets/acme-labs/no-such-dataset")
    assert private.headers["x-error-message"] == f"Repository '{PRIVATE}' (dataset) not found"
    assert missing.headers["x-error-message"] == "Repository 'acme-labs/no-such-dataset' (dataset) not found"
    assert missing.content == b"" and "x-source-count" not in missing.headers


async def test_the_chain_trace_is_still_there_for_the_chain_tester(chain, client):
    """Only the answer a normal caller sees changed: the chain tester still gets its trace."""
    chain("404_repo_not_found")
    response = await client.get("/api/datasets/acme-labs/no-such-dataset", headers={"X-Khub-Probe-Id": "probe-1"})
    assert response.status_code == 404
    assert response.headers["x-error-code"] == "RepoNotFound"
    assert response.headers.get("x-chain-trace")


# --- answers that mean something else are not touched ----------------------------------------------------------------


async def test_a_gated_repository_is_still_reported_as_gated(chain, client):
    chain("401_gated")
    response = await client.get("/api/models/no-such-org/gated-model")
    assert response.status_code == 401
    assert response.headers["x-error-code"] == "GatedRepo"


async def test_a_server_error_of_every_source_is_still_a_bad_gateway(chain, client):
    chain("503")
    response = await client.get("/api/models/no-such-org/whatever")
    assert response.status_code == 502
    assert response.json()["error"] == "UpstreamFailure"
    assert response.headers["x-source-count"] == "1"


async def test_a_missing_file_of_an_upstream_repository_is_still_a_missing_file(chain, client):
    chain("404_entry_not_found")
    response = await client.get("/no-such-org/whatever/resolve/main/nothing.bin")
    assert response.status_code == 404
    assert response.headers["x-error-code"] == "EntryNotFound"


async def test_a_repository_an_upstream_serves_is_still_served(chain, client):
    chain("200_ok")
    response = await client.get("/api/models/no-such-org/served-elsewhere")
    assert response.status_code == 200
    assert response.json()["id"] == "owner/scenario-repo"
