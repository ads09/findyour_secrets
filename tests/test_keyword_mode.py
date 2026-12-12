"""Mode keyword: tanpa repo target, cari via keyword lalu kelompokkan yang saling duplikat."""
import base64

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.github_client import Tree
from app.scanner import ScanRequest, build_keyword_queries, create_job, group_duplicates, run_scan

API = "https://api.github.com"
README_A = "# Shop API\nA REST API for an online shop built with FastAPI and PostgreSQL database support."
README_B = "# Weather bot\nTelegram bot that sends daily weather forecasts to subscribed users every morning."


def repo(full_name, desc="", created="2023-01-01T00:00:00Z", **kw):
    owner, name = full_name.split("/")
    return {
        "full_name": full_name, "name": name, "html_url": f"https://github.com/{full_name}",
        "description": desc, "stargazers_count": 1, "forks_count": 0, "language": "Python",
        "fork": False, "topics": [], "default_branch": "main", "created_at": created,
        "owner": {"login": owner, "avatar_url": ""}, **kw,
    }


def fp(full_name, readme, tree, root, created="2023-01-01T00:00:00Z"):
    # tree: list path → Tree dengan blob SHA = "blob-<path>" (isi identik bila path sama)
    t = Tree(blobs={p: f"blob-{p}" for p in tree})
    return {"repo": repo(full_name, created=created), "readme": readme, "tree": t, "root": root}


def test_request_needs_target_or_keyword():
    with pytest.raises(ValidationError):
        ScanRequest()
    with pytest.raises(ValidationError):
        ScanRequest(target="  ", include_keywords=[" "])
    assert ScanRequest(include_keywords=["fastapi"]).mode == "keywords"
    assert ScanRequest(target="a/b").mode == "target"


def test_keyword_queries_any_all_and_not():
    any_q = build_keyword_queries(ScanRequest(
        include_keywords=["fastapi", "online shop"], exclude_keywords=["tutorial"], include_forks=False,
    ))
    assert [q for _, q in any_q] == ['fastapi NOT tutorial', '"online shop" NOT tutorial']
    all_q = build_keyword_queries(ScanRequest(
        include_keywords=["fastapi", "shop"], include_mode="all", language="Python", include_forks=False,
    ))
    assert [q for _, q in all_q] == ["fastapi shop language:Python"]


def test_group_duplicates_clusters_and_picks_oldest():
    prints = [
        fp("copy1/shop-api", README_A, ["main.py", "db.py"], "r1", "2024-05-01T00:00:00Z"),
        fp("orig/shop-api", README_A, ["main.py", "db.py"], "r1", "2022-01-01T00:00:00Z"),
        fp("copy2/my-shop", README_A, ["main.py", "db.py", "x.py"], "r9", "2024-06-01T00:00:00Z"),
        fp("solo/weather-bot", README_B, ["bot.py"], "r5"),
    ]
    groups = group_duplicates(prints, min_score=0.5)
    assert len(groups) == 1
    g = groups[0]
    assert {m["full_name"] for m in g["members"]} == {"copy1/shop-api", "orig/shop-api", "copy2/my-shop"}
    assert g["original"] == "orig/shop-api"
    assert g["members"][0]["likely_original"] is True
    assert g["shared_commit"] is True
    copy2 = next(m for m in g["members"] if m["full_name"] == "copy2/my-shop")
    assert not copy2["shared_commit"] and "README mirip" in copy2["reasons"]


def test_group_duplicates_ignores_missing_root_commit():
    prints = [fp("a/x", README_A, ["a"], None), fp("b/y", README_B, ["b"], None)]
    assert group_duplicates(prints, min_score=0.5) == []


def b64(s):
    return {"content": base64.b64encode(s.encode()).decode()}


async def test_keyword_scan_end_to_end():
    with respx.mock(base_url=API, assert_all_called=False) as m:
        m.get("/search/repositories").respond(json={"items": [
            repo("orig/shop-api", "FastAPI shop", "2022-01-01T00:00:00Z"),
            repo("copy/shop-api", "FastAPI shop", "2024-01-01T00:00:00Z"),
            repo("learn/shop-tutorial", "FastAPI shop tutorial"),
            repo("other/weather", "FastAPI weather"),
        ]})
        for fn, readme, root in (
            ("orig/shop-api", README_A, "r1"), ("copy/shop-api", README_A, "r1"), ("other/weather", README_B, "r2"),
        ):
            m.get(f"/repos/{fn}/readme").respond(json=b64(readme))
            m.get(f"/repos/{fn}/git/trees/main").respond(json={"tree": [{"path": "main.py", "type": "blob"}]})
            m.get(f"/repos/{fn}/commits").respond(json=[{"sha": root}])

        job = create_job(ScanRequest(
            include_keywords=["fastapi"], exclude_keywords=["tutorial"], min_score=0.5, include_forks=False,
        ))
        await run_scan(job)

    assert job.status == "done", job.error
    data = job.public()
    assert data["mode"] == "keywords"
    assert len(job.groups) == 1
    assert job.groups[0]["original"] == "orig/shop-api"
    assert {mm["full_name"] for mm in job.groups[0]["members"]} == {"orig/shop-api", "copy/shop-api"}
    assert any("tutorial" in r["reason"] for r in job.rejected)
    assert any("tidak punya duplikat" in w for w in job.warnings)


async def test_api_accepts_empty_target_with_keywords():
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/api/scan", json={"target": "", "include_keywords": []})
        assert r.status_code == 422
        assert "include keyword" in r.text


@pytest.mark.parametrize(
    "kwargs,mode",
    [
        ({"target": "a/b"}, "target"),                                     # tanpa filter
        ({"target": "a/b", "include_keywords": ["x"]}, "target"),          # include saja
        ({"target": "a/b", "exclude_keywords": ["x"]}, "target"),          # exclude saja
        ({"include_keywords": ["x"]}, "keywords"),                         # include saja
        ({"include_keywords": ["x"], "exclude_keywords": ["y"]}, "keywords"),
        ({"custom_queries": ["topic:shop"], "exclude_keywords": ["y"]}, "keywords"),
        ({"exclude_keywords": ["y"]}, None),                               # exclude saja, tanpa target
        ({"exclude_keywords": ["y"], "language": "Python"}, None),
    ],
)
def test_filter_combinations(kwargs, mode):
    if mode is None:
        with pytest.raises(ValidationError, match="Exclude saja tidak cukup"):
            ScanRequest(**kwargs)
    else:
        assert ScanRequest(**kwargs).mode == mode


def test_keyword_query_include_only_has_no_not():
    q = build_keyword_queries(ScanRequest(include_keywords=["fastapi"], include_forks=False))
    assert q == [("repo", "fastapi")]
