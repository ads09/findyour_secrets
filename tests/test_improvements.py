"""Tes untuk perbaikan grup 1–3 & 5: blob SHA, paginasi fork, truncation, eviction, compare."""
import base64
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from app.github_client import GitHubClient, Tree
from app.scanner import JOBS, Job, ScanRequest, create_job
from app.similarity import content_similarity, shared_blob_paths

API = "https://api.github.com"
STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


# ------------------------------------------------------------- grup 1: isi file (blob SHA)

def test_content_similarity():
    a = {"main.py": "s1", "lib.py": "s2"}
    assert content_similarity(a, {"x/main.py": "s1", "y/lib.py": "s2"}) == 1.0  # isi sama, path beda
    assert content_similarity(a, {"main.py": "s1", "other.py": "s9"}) == pytest.approx(1 / 3)
    assert content_similarity(a, {"main.py": "zzz"}) == 0.0


def test_content_similarity_none_when_sha_missing():
    assert content_similarity({"a": ""}, {"b": ""}) is None
    assert content_similarity({}, {"a": "s"}) is None
    assert content_similarity(None, {"a": "s"}) is None


def test_shared_blob_paths():
    a = {"main.py": "s1", "lib.py": "s2", "readme.md": "s3"}
    b = {"src/main.py": "s1", "lib.py": "s2"}
    assert shared_blob_paths(a, b) == ["lib.py", "main.py"]  # terurut
    assert shared_blob_paths({"a": ""}, {"b": ""}) == []  # SHA kosong diabaikan


# ------------------------------------------------------------- grup 2: tree + paginasi fork

async def test_get_tree_parses_blobs_and_truncated():
    with respx.mock(base_url=API) as m:
        m.get("/repos/a/b/git/trees/main").respond(json={"truncated": True, "tree": [
            {"path": "main.py", "type": "blob", "sha": "s1"},
            {"path": "pkg", "type": "tree", "sha": "t1"},  # folder diabaikan
            {"path": "lib.py", "type": "blob", "sha": "s2"},
        ]})
        async with GitHubClient() as gh:
            tree = await gh.get_tree("a/b", "main")
    assert isinstance(tree, Tree)
    assert tree.blobs == {"main.py": "s1", "lib.py": "s2"}
    assert tree.paths == ["main.py", "lib.py"]
    assert tree.truncated is True


async def test_get_tree_truncates_at_limit():
    with respx.mock(base_url=API) as m:
        m.get("/repos/a/b/git/trees/main").respond(json={"tree": [
            {"path": f"f{i}.py", "type": "blob", "sha": f"s{i}"} for i in range(5)
        ]})
        async with GitHubClient() as gh:
            tree = await gh.get_tree("a/b", "main", limit=2)
    assert len(tree.blobs) == 2 and tree.truncated is True


async def test_list_forks_paginates():
    def fork(i):
        return {"full_name": f"u{i}/r", "name": "r"}
    with respx.mock(base_url=API) as m:
        route = m.get("/repos/a/b/forks")
        route.side_effect = [
            httpx.Response(200, json=[fork(i) for i in range(100)]),  # halaman penuh → ambil lagi
            httpx.Response(200, json=[fork(i) for i in range(100, 105)]),
        ]
        async with GitHubClient() as gh:
            forks = await gh.list_forks("a/b")
    assert len(forks) == 105
    assert route.call_count == 2


# ------------------------------------------------------------- grup 3: eviction job

def _reset_jobs():
    JOBS.clear()


def test_eviction_never_removes_running_job():
    _reset_jobs()
    for i in range(50):
        j = Job(id=f"run{i}", request=ScanRequest(target="a/b"), status="running")
        JOBS[j.id] = j
    new = create_job(ScanRequest(target="c/d"))
    assert len(JOBS) == 51  # tidak ada yang digusur karena semua masih berjalan
    assert all(f"run{i}" in JOBS for i in range(50))
    assert new.id in JOBS
    _reset_jobs()


def test_eviction_removes_oldest_finished_job():
    _reset_jobs()
    done = Job(id="done-old", request=ScanRequest(target="a/b"), status="done", started=1.0)
    JOBS[done.id] = done
    for i in range(49):
        j = Job(id=f"run{i}", request=ScanRequest(target="a/b"), status="running", started=100.0 + i)
        JOBS[j.id] = j
    create_job(ScanRequest(target="c/d"))
    assert "done-old" not in JOBS  # job selesai tertua digusur
    assert len(JOBS) == 50
    _reset_jobs()


# ------------------------------------------------------------- grup 5: compare + scans + shared_files

def repo(full_name, created="2023-01-01T00:00:00Z"):
    owner, name = full_name.split("/")
    return {"full_name": full_name, "name": name, "html_url": f"https://github.com/{full_name}",
            "description": "app", "stargazers_count": 1, "forks_count": 0, "language": "Python",
            "fork": False, "topics": [], "default_branch": "main", "created_at": created,
            "owner": {"login": owner, "avatar_url": ""}}


def tree_resp(*blobs):
    return {"tree": [{"path": p, "type": "blob", "sha": s} for p, s in blobs]}


def b64(s):
    return {"content": base64.b64encode(s.encode()).decode(), "encoding": "base64", "size": len(s)}


async def test_compare_endpoint():
    from app.main import app
    with respx.mock(base_url=API, assert_all_called=False) as m:
        for fn in ("orig/app", "copy/app"):
            m.get(f"/repos/{fn}").respond(json=repo(fn))
            m.get(f"/repos/{fn}/readme").respond(json=b64("# App\nSame readme content here for both repos."))
            m.get(f"/repos/{fn}/commits", params={"per_page": "1"}).respond(json=[{"sha": "root1"}])
        m.get("/repos/orig/app/git/trees/main").respond(json=tree_resp(("main.py", "s1"), ("lib.py", "s2")))
        m.get("/repos/copy/app/git/trees/main").respond(json=tree_resp(("app.py", "s1"), ("lib.py", "s2")))

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.post("/api/compare", json={"a": "orig/app", "b": "https://github.com/copy/app"})
    assert r.status_code == 200
    d = r.json()
    assert d["signals"]["content"] == 1.0  # s1,s2 identik di kedua sisi
    assert d["shared_commit"] is True
    assert d["score"] >= 0.95
    assert d["shared_files"] == ["lib.py", "main.py"]
    assert "isi file identik" in d["reasons"]


async def test_compare_endpoint_bad_target():
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/api/compare", json={"a": "not a repo", "b": "x/y"})
    assert r.status_code == 422


async def test_scans_listing():
    from app.main import app
    _reset_jobs()
    j = Job(id="abc123", request=ScanRequest(target="orig/app"), status="done")
    j.results = [{"full_name": "x/y"}]
    JOBS[j.id] = j
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/api/scans")
    assert r.status_code == 200
    entry = next(e for e in r.json() if e["id"] == "abc123")
    assert entry["mode"] == "target" and entry["label"] == "orig/app" and entry["results"] == 1
    _reset_jobs()


# ------------------------------------------------------------- grup 6: smoke UI

async def test_ui_serves_new_controls():
    from app.main import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        html = (await c.get("/")).text
    for token in ('value="commits"', 'value="files"', 'value="env"', 'data-name="env_patterns"'):
        assert token in html, token


def test_app_js_parses():
    if not shutil.which("node"):
        pytest.skip("node tidak tersedia")
    r = subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------- bug fixes (review)

def test_name_only_match_is_capped():
    """Bug: nama sama tapi tanpa isi/README/struktur tidak boleh jadi 100%."""
    from app.similarity import combined_score
    s = combined_score(name=1.0, description=None, readme=None, tree=None, content=None)
    assert s <= 0.6
    # tapi commit awal sama / fork tetap memaksa tinggi
    assert combined_score(name=1.0, description=None, readme=None, tree=None,
                          shared_commit=True) == 0.95
    # bila ada sinyal substantif, skor penuh boleh
    assert combined_score(name=1.0, description=1.0, readme=1.0, tree=1.0, content=1.0) == 1.0


def test_boilerplate_files_excluded_from_content():
    """Bug: LICENSE/.gitignore/file kosong tidak boleh dihitung sebagai 'isi identik'."""
    from app.similarity import content_similarity, shared_blob_paths
    empty = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    a = {"src/__init__.py": empty, "LICENSE": "mit", ".gitignore": "gi", "core.py": "uniqA"}
    b = {"pkg/__init__.py": empty, "LICENSE": "mit", ".gitignore": "gi", "other.py": "uniqB"}
    assert content_similarity(a, b) == 0.0          # tidak ada file bermakna yang sama
    assert shared_blob_paths(a, b) == []            # boilerplate tidak masuk daftar
    # file bermakna yang benar-benar identik tetap terdeteksi
    c = {"core.py": "same", "LICENSE": "mit"}
    d = {"lib/core.py": "same", "LICENSE": "mit"}
    assert content_similarity(c, d) == 1.0
    assert shared_blob_paths(c, d) == ["core.py"]


async def test_get_tree_no_false_truncation_with_many_dirs():
    """Banyak entri folder tidak boleh memicu flag truncated palsu."""
    entries = [{"path": f"d{i}", "type": "tree", "sha": f"t{i}"} for i in range(20)]
    entries += [{"path": "a.py", "type": "blob", "sha": "s1"}, {"path": "b.py", "type": "blob", "sha": "s2"}]
    with respx.mock(base_url=API) as m:
        m.get("/repos/a/b/git/trees/main").respond(json={"tree": entries})
        async with GitHubClient() as gh:
            tree = await gh.get_tree("a/b", "main", limit=10)
    assert len(tree.blobs) == 2 and tree.truncated is False
