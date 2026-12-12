"""Deteksi file env + match field tambahan (commit, files, env)."""
import base64

import httpx
import pytest
import respx

from app.scanner import ScanRequest, create_job, run_scan
from app.similarity import build_haystack, env_kind, match_env_files

API = "https://api.github.com"


@pytest.mark.parametrize("path,kind", [
    (".env", "secret"),
    (".env.prod", "secret"),
    (".env.dev", "secret"),
    (".env.local", "secret"),
    ("backend/.env", "secret"),
    (".env.example", "example"),
    (".env.sample", "example"),
    (".env.template", "example"),
    (".env.dist", "example"),
    ("config/.env.EXAMPLE", "example"),
])
def test_env_kind(path, kind):
    assert env_kind(path) == kind


def test_match_env_files_default_patterns():
    tree = ["main.py", ".env", ".env.example", ".env.prod", "docs/readme.md", "svc/.env.dev"]
    found = match_env_files(tree, [])  # kosong → pakai default [".env", ".env.*"]
    paths = [e["path"] for e in found]
    assert set(paths) == {".env", ".env.example", ".env.prod", "svc/.env.dev"}
    # file rahasia didahulukan, file contoh terklasifikasi benar
    assert found[0]["kind"] == "secret"
    assert next(e for e in found if e["path"] == ".env.example")["kind"] == "example"


def test_match_env_files_wildcard_and_custom():
    tree = [".env", ".env.prod", ".environment", "config.env"]
    assert {e["path"] for e in match_env_files(tree, [".env*"])} == {".env", ".env.prod", ".environment"}
    assert {e["path"] for e in match_env_files(tree, [".env.prod"])} == {".env.prod"}


def test_haystack_env_matches_paths_but_only_example_content():
    repo = {"full_name": "a/b", "description": "", "topics": []}
    hay = build_haystack(
        repo, ["env"],
        env_paths=[".env", ".env.prod", ".env.example"],
        env_text="database_url=postgres://example",  # hanya dari file contoh
    )
    assert ".env.prod" in hay and "database_url" in hay


def test_haystack_commits_and_files():
    repo = {"full_name": "a/b", "description": "", "topics": []}
    hay = build_haystack(repo, ["commits", "files"],
                         commits="fix login bug", files=["src/auth.py", "Dockerfile"])
    assert "login" in hay and "dockerfile" in hay
    # field tidak dipilih → tidak masuk haystack
    assert "login" not in build_haystack(repo, ["name"], commits="fix login bug")


def test_match_fields_validator_drops_unknown():
    assert ScanRequest(target="a/b", match_fields=["name", "bogus", "env"]).match_fields == ["name", "env"]
    assert ScanRequest(target="a/b", match_fields=["bogus"]).match_fields == \
        ["name", "description", "topics", "readme"]


def b64(s, size=None):
    enc = base64.b64encode(s.encode()).decode()
    return {"content": enc, "encoding": "base64", "size": size if size is not None else len(s)}


def repo(full_name, **kw):
    owner, name = full_name.split("/")
    return {"full_name": full_name, "name": name, "html_url": f"https://github.com/{full_name}",
            "description": kw.get("desc", ""), "stargazers_count": 1, "forks_count": 0,
            "language": "Python", "fork": False, "topics": [], "default_branch": "main",
            "created_at": "2023-01-01T00:00:00Z", "owner": {"login": owner, "avatar_url": ""}}


async def test_target_scan_detects_env_and_matches_commit():
    with respx.mock(base_url=API, assert_all_called=False) as m:
        m.get("/repos/orig/app").respond(json=repo("orig/app"))
        m.get("/repos/orig/app/readme").respond(json=b64("# App"))
        m.get("/repos/orig/app/git/trees/main").respond(json={"tree": [
            {"path": "main.py", "type": "blob"}, {"path": ".env", "type": "blob"},
            {"path": ".env.example", "type": "blob"},
        ]})
        m.get("/repos/orig/app/commits", params={"per_page": "1"}).respond(json=[{"sha": "r1"}])
        m.get("/repos/orig/app/forks").respond(json=[])
        m.get("/search/repositories").respond(json={"items": [repo("copy/app")]})

        m.get("/repos/copy/app/readme").respond(json=b64("# App"))
        m.get("/repos/copy/app/git/trees/main").respond(json={"tree": [
            {"path": "main.py", "type": "blob"}, {"path": ".env.prod", "type": "blob"},
            {"path": ".env.example", "type": "blob"},
        ]})
        m.get("/repos/copy/app/commits", params={"per_page": "1"}).respond(json=[{"sha": "r1"}])
        m.get("/repos/copy/app/commits", params={"per_page": "30"}).respond(
            json=[{"commit": {"message": "initial import from orig"}}])
        m.get("/repos/copy/app/commits/r1").respond(json={"sha": "r1"})
        # isi hanya file contoh yang boleh diambil
        m.get("/repos/copy/app/contents/.env.example").respond(json=b64("SECRET_KEY=changeme"))

        job = create_job(ScanRequest(
            target="orig/app", include_keywords=["import"], match_fields=["commits", "env"],
            min_score=0, include_forks=False,
        ))
        await run_scan(job)

    assert job.status == "done", job.error
    # target: .env terdeteksi sebagai kebocoran
    assert job.target["env_leak"] is True
    assert any(e["path"] == ".env" and e["kind"] == "secret" for e in job.target["env_files"])

    res = job.results[0]
    assert res["full_name"] == "copy/app"
    assert res["env_leak"] is True  # punya .env.prod
    assert "⚠ .env ter-commit" in res["reasons"]
    # keyword 'import' cocok via pesan commit
    assert {e["path"] for e in res["env_files"]} == {".env.prod", ".env.example"}

    # verifikasi isi file .env asli TIDAK pernah diminta (hanya .env.example)
    secret_reqs = [c.request.url.path for c in m.calls
                   if "/contents/" in c.request.url.path and "example" not in c.request.url.path]
    assert secret_reqs == []
