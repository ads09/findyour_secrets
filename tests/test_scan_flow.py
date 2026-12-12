"""Alur scan end-to-end dengan GitHub API yang di-mock."""
import base64

import httpx
import pytest
import respx

from app.scanner import ScanRequest, create_job, run_scan

API = "https://api.github.com"
README = "# Dup Finder\nThis tool scans public repositories and finds duplicated projects on GitHub easily."
ROOT = "a" * 40


def repo(full_name, desc="Find duplicate repos", **kw):
    owner, name = full_name.split("/")
    return {
        "full_name": full_name, "name": name, "html_url": f"https://github.com/{full_name}",
        "description": desc, "stargazers_count": kw.pop("stars", 1), "forks_count": 0,
        "language": kw.pop("language", "Python"), "fork": kw.pop("fork", False), "topics": [],
        "default_branch": "main", "owner": {"login": owner, "avatar_url": ""}, **kw,
    }


def b64(s):
    return {"content": base64.b64encode(s.encode()).decode()}


def tree(*paths):
    return {"tree": [{"path": p, "type": "blob"} for p in paths]}


@pytest.fixture
def gh():
    with respx.mock(base_url=API, assert_all_called=False) as m:
        # target
        m.get("/repos/orig/dupfinder").respond(json=repo("orig/dupfinder"))
        m.get("/repos/orig/dupfinder/readme").respond(json=b64(README))
        m.get("/repos/orig/dupfinder/git/trees/main").respond(json=tree("main.py", "lib.py", "README.md"))
        m.get("/repos/orig/dupfinder/commits", params={"per_page": "1"}).respond(json=[{"sha": ROOT}])
        m.get("/repos/orig/dupfinder/forks").respond(json=[repo("forker/dupfinder", fork=True)])
        m.get("/search/repositories").respond(json={"items": [
            repo("orig/dupfinder"),               # target sendiri → dibuang
            repo("copycat/dupfinder"),            # salinan dengan history
            repo("tutor/dupfinder-tutorial", desc="a tutorial"),  # di-exclude keyword
            repo("bigcorp/dupfinder"),            # di-exclude owner
            repo("other/unrelated", desc="cooking recipes"),
        ]})
        # kandidat
        for fn in ("forker/dupfinder", "copycat/dupfinder"):
            m.get(f"/repos/{fn}/readme").respond(json=b64(README))
            m.get(f"/repos/{fn}/git/trees/main").respond(json=tree("main.py", "lib.py", "README.md"))
        m.get(f"/repos/copycat/dupfinder/commits/{ROOT}").respond(json={"sha": ROOT})
        m.get(f"/repos/forker/dupfinder/commits/{ROOT}").respond(json={"sha": ROOT})
        m.get("/repos/other/unrelated/readme").respond(json=b64("Pasta and pizza recipes for every day of the week."))
        m.get("/repos/other/unrelated/git/trees/main").respond(json=tree("recipes.md"))
        m.get(f"/repos/other/unrelated/commits/{ROOT}").respond(422, json={"message": "No commit found for SHA"})
        yield m


async def test_scan_finds_duplicates_and_applies_filters(gh):
    job = create_job(ScanRequest(
        target="https://github.com/orig/dupfinder",
        exclude_keywords=["tutorial"],
        exclude_owners=["BigCorp"],
        min_score=0.3,
        use_code_search=False,
    ))
    await run_scan(job)
    assert job.status == "done", job.error
    names = [r["full_name"] for r in job.results]
    assert set(names) == {"copycat/dupfinder", "forker/dupfinder"}
    copy = next(r for r in job.results if r["full_name"] == "copycat/dupfinder")
    assert copy["shared_commit"] and "commit awal sama" in copy["reasons"]
    assert copy["score"] >= 0.95
    fork = next(r for r in job.results if r["full_name"] == "forker/dupfinder")
    assert fork["is_fork_of_target"]

    rejected = {r["full_name"]: r["reason"] for r in job.rejected}
    assert "tutorial" in rejected["tutor/dupfinder-tutorial"]
    assert "bigcorp" in rejected["bigcorp/dupfinder"]
    assert "minimum" in rejected["other/unrelated"]
    assert "orig/dupfinder" not in names + list(rejected)


async def test_include_all_mode_rejects_partial_match(gh):
    job = create_job(ScanRequest(
        target="orig/dupfinder", include_keywords=["duplicate", "rust"], include_mode="all",
        exclude_keywords=["tutorial"], exclude_owners=["bigcorp"],
        use_code_search=False, min_score=0,
    ))
    await run_scan(job)
    assert job.status == "done", job.error
    assert job.results == []
    analysed = [r for r in job.rejected if r["full_name"] not in ("tutor/dupfinder-tutorial", "bigcorp/dupfinder")]
    assert analysed and all("rust" in r["reason"] for r in analysed)


async def test_rate_limit_reported_as_error():
    with respx.mock(base_url=API) as m:
        m.get("/repos/orig/x").respond(403, headers={"x-ratelimit-remaining": "0"}, json={"message": "API rate limit exceeded"})
        job = create_job(ScanRequest(target="orig/x", wait_on_rate_limit=False))
        await run_scan(job)
    assert job.status == "error"
    assert "rate limit" in job.error


async def test_api_endpoints():
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/api/scan", json={"target": "bad input"})
        assert r.status_code == 422
        r = await c.get("/")
        assert r.status_code == 200 and "Duplicate Repo Scanner" in r.text
        r = await c.get("/api/scan/nope")
        assert r.status_code == 404


async def test_get_repo_follows_rename_redirect():
    """Repo yang di-rename → GitHub balas 301; client harus mengikuti ke lokasi baru."""
    with respx.mock(base_url=API) as m:
        m.get("/repos/old/name").respond(301, headers={"Location": f"{API}/repos/new/name"})
        m.get("/repos/new/name").respond(json=repo("new/name"))
        from app.github_client import GitHubClient
        async with GitHubClient() as gh:
            assert (await gh.get_repo("old/name"))["full_name"] == "new/name"


async def test_get_root_commit_tolerates_non_list_body():
    """Body tak terduga (dict) tidak boleh membuat crash KeyError."""
    with respx.mock(base_url=API) as m:
        m.get("/repos/a/b/commits").respond(json={"message": "moved", "url": "x"})
        from app.github_client import GitHubClient
        async with GitHubClient() as gh:
            assert await gh.get_root_commit("a/b") is None
