"""Logika scanning.

Dua mode:
- target  : ada repo asli → cari repo lain yang menyalinnya.
- keywords: tanpa repo asli → cari repo berdasarkan keyword/filter, lalu kelompokkan
            hasil yang saling duplikat satu sama lain.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from .github_client import GitHubClient, GitHubError, RateLimitError, Tree
from .similarity import (
    DEFAULT_ENV_PATTERNS,
    build_haystack,
    combined_score,
    content_similarity,
    match_env_files,
    name_similarity,
    passes_keyword_filters,
    shared_blob_paths,
    text_similarity,
    tokens,
    tree_similarity,
)

# Field yang boleh dipilih untuk "cocokkan keyword di".
ALLOWED_MATCH_FIELDS = ("name", "description", "topics", "readme", "commits", "files", "env")
# Field yang bisa diperiksa dari metadata hasil search saja (tanpa API call tambahan).
_META_FIELDS = {"name", "description", "topics"}

_STOPWORDS = set(
    "a an and the of for to in on with by from is are this that it your you our be as at or "
    "using use based simple project repo repository app application".split()
)


class ScanRequest(BaseModel):
    target: str | None = Field(None, description="owner/repo atau URL GitHub; kosong = mode keyword")
    token: str | None = None
    include_keywords: list[str] = []
    include_mode: str = "any"  # any | all
    exclude_keywords: list[str] = []
    exclude_owners: list[str] = []
    match_fields: list[str] = ["name", "description", "topics", "readme"]
    env_patterns: list[str] = list(DEFAULT_ENV_PATTERNS)
    custom_queries: list[str] = []
    language: str | None = None
    min_stars: int = 0
    include_forks: bool = True
    use_code_search: bool = True
    min_score: float = Field(0.3, ge=0, le=1)
    max_candidates: int = Field(60, ge=1, le=300)
    wait_on_rate_limit: bool = True
    max_wait_minutes: int = Field(65, ge=1, le=180)

    @field_validator("include_keywords", "exclude_keywords", "exclude_owners", "custom_queries", "env_patterns")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        # buang duplikat sambil pertahankan urutan
        seen, out = set(), []
        for s in v:
            s = (s or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        return out

    @field_validator("match_fields")
    @classmethod
    def _fields(cls, v: list[str]) -> list[str]:
        out = [f for f in v if f in ALLOWED_MATCH_FIELDS]
        return out or ["name", "description", "topics", "readme"]

    @field_validator("include_mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        return "all" if v == "all" else "any"

    @field_validator("target")
    @classmethod
    def _target(cls, v: str | None) -> str | None:
        return v.strip() or None if v else None

    @model_validator(mode="after")
    def _need_something(self):
        if not self.target and not self.include_keywords and not self.custom_queries:
            raise ValueError(
                "Tanpa repo target (mode keyword), isi minimal satu include keyword atau query "
                "tambahan sebagai kata pencarian. Exclude saja tidak cukup: GitHub tidak bisa "
                "mencari 'semua repo kecuali X'."
            )
        return self

    @property
    def mode(self) -> str:
        return "target" if self.target else "keywords"


def parse_target(target: str) -> str:
    t = target.strip().removesuffix(".git").rstrip("/")
    m = re.search(r"github\.com[/:]([^/\s]+)/([^/\s#?]+)", t)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    if re.fullmatch(r"[\w.-]+/[\w.-]+", t):
        return t
    raise ValueError("Target harus berformat 'owner/repo' atau URL github.com/owner/repo")


@dataclass
class Job:
    id: str
    request: ScanRequest
    status: str = "queued"  # queued | running | done | error | cancelled
    stage: str = "Menunggu…"
    progress: int = 0
    total: int = 0
    collected: int = 0  # kandidat terkumpul selama fase pencarian
    target: dict | None = None
    results: list[dict] = field(default_factory=list)  # mode target
    groups: list[dict] = field(default_factory=list)  # mode keywords
    rejected: list[dict] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    rate: dict = field(default_factory=dict)
    waiting_until: float | None = None  # sedang menunggu rate limit reset
    waiting_resource: str | None = None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    _prints: list[dict] = field(default_factory=list, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mode": self.request.mode,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "total": self.total,
            "collected": self.collected,
            "target": self.target,
            "results": self.results,
            "groups": self.groups,
            "rejected": self.rejected,
            "queries": self.queries,
            "warnings": self.warnings,
            "error": self.error,
            "rate": self.rate,
            "waiting_until": self.waiting_until,
            "waiting_resource": self.waiting_resource,
            "now": time.time(),
            "request": self.request.model_dump(exclude={"token"}),
            "elapsed": round((self.finished or time.time()) - self.started, 1),
        }


JOBS: dict[str, Job] = {}
_MAX_JOBS = 50


_ACTIVE = {"queued", "running"}


def create_job(req: ScanRequest) -> Job:
    if len(JOBS) >= _MAX_JOBS:
        # Buang job SELESAI tertua; jangan pernah menggusur job yang masih berjalan.
        finished = [j for j in JOBS.values() if j.status not in _ACTIVE]
        if finished:
            JOBS.pop(min(finished, key=lambda j: j.started).id, None)
    job = Job(id=uuid.uuid4().hex[:12], request=req)
    JOBS[job.id] = job
    return job


# ---------------------------------------------------------------------- query builder


def _qualifiers(req: ScanRequest) -> str:
    q = []
    if req.language:
        q.append(f"language:{req.language}")
    if req.min_stars > 0:
        q.append(f"stars:>={req.min_stars}")
    if req.include_forks:
        q.append("fork:true")
    return " ".join(q)


def _quote(kw: str) -> str:
    return f'"{kw}"' if " " in kw else kw


def _distinctive_line(readme: str | None) -> str | None:
    """Ambil kalimat README yang cukup unik untuk code search."""
    if not readme:
        return None
    for line in readme.splitlines():
        line = re.sub(r"[`*_#>\[\]()!|]", " ", line).strip()
        words = tokens(line)
        if 6 <= len(words) <= 20 and "http" not in line:
            return " ".join(line.split()[:12]).replace('"', "")
    return None


def build_queries(req: ScanRequest, target: dict, readme: str | None) -> list[tuple[str, str]]:
    """Query untuk mode target. Kembalikan list (jenis, query)."""
    quals = _qualifiers(req)
    name = target["name"]
    queries: list[tuple[str, str]] = [("repo", f"{name} in:name {quals}".strip())]

    desc_words = [w for w in tokens(target.get("description") or "") if w not in _STOPWORDS]
    if len(desc_words) >= 3:
        queries.append(("repo", f"{' '.join(desc_words[:6])} in:description {quals}".strip()))

    for kw in req.include_keywords:
        queries.append(("repo", f"{name} {_quote(kw)} {quals}".strip()))
    for q in req.custom_queries:
        queries.append(("repo", q))

    line = _distinctive_line(readme)
    if req.use_code_search and line:
        queries.append(("code", f'"{line}" filename:README'))
    return queries


def build_keyword_queries(req: ScanRequest) -> list[tuple[str, str]]:
    """Query untuk mode keyword: include jadi query, exclude jadi NOT."""
    quals = _qualifiers(req)
    nots = " ".join(f"NOT {_quote(k)}" for k in req.exclude_keywords[:5])  # batas panjang query
    queries: list[tuple[str, str]] = []
    inc = [_quote(k) for k in req.include_keywords]
    if inc:
        groups = [" ".join(inc)] if req.include_mode == "all" else inc
        for g in groups:
            queries.append(("repo", " ".join(p for p in (g, nots, quals) if p)))
    for q in req.custom_queries:
        queries.append(("repo", q))
    return queries


# ---------------------------------------------------------------------- shared steps


async def _collect(job: Job, gh: GitHubClient, queries, candidates: dict, per_page: int) -> None:
    for kind, q in queries:
        if kind == "code" and not gh.authenticated:
            job.warnings.append("Code search README dilewati: butuh GitHub token")
            continue
        job.stage = f"Mencari: {q}"
        try:
            items = await (gh.search_code(q) if kind == "code" else gh.search_repos(q, per_page=per_page))
            job.queries.append(f"[{kind}] {q} → {len(items)} hasil")
            for it in items:
                key = it["full_name"].lower()
                if key not in candidates:
                    candidates[key] = it
                    job.collected += 1
            job.stage = f"Terkumpul {job.collected} kandidat…"
        except RateLimitError:
            raise
        except GitHubError as e:
            job.warnings.append(f"Query gagal ({q}): {e}")
        job.rate = gh.rate


def _prefilter(job: Job, candidates: dict[str, dict]) -> list[dict]:
    """Filter murah berbasis metadata saja agar hemat API call."""
    req = job.request
    excluded_owners = {o.lower() for o in req.exclude_owners}
    meta_fields = [f for f in req.match_fields if f in _META_FIELDS]
    pool = []
    for key, c in candidates.items():
        owner = key.split("/")[0]
        reason = None
        if owner in excluded_owners:
            reason = f"owner '{owner}' di-exclude"
        elif not req.include_forks and c.get("fork"):
            reason = "fork (fork tidak disertakan)"
        elif req.language and c.get("language") and c["language"].lower() != req.language.lower():
            reason = f"bahasa {c['language']}"
        elif c.get("stargazers_count") is not None and c["stargazers_count"] < req.min_stars:
            reason = f"stars < {req.min_stars}"
        else:
            hay = build_haystack(c, meta_fields)
            ok, why = passes_keyword_filters(hay, [], req.exclude_keywords)
            reason = None if ok else why
        if reason:
            job.rejected.append({"full_name": c["full_name"], "reason": reason})
        else:
            pool.append(c)
    return pool


def _cap(job: Job, pool: list[dict]) -> list[dict]:
    limit = job.request.max_candidates
    if len(pool) > limit:
        job.warnings.append(f"{len(pool)} kandidat ditemukan, hanya {limit} teratas yang dianalisis")
        return pool[:limit]
    return pool


async def _run_pool(job: Job, gh: GitHubClient, pool: list[dict], fn, concurrency: int) -> None:
    job.total, job.progress = len(pool), 0
    job.stage = f"Menganalisis {len(pool)} kandidat…"
    sem = asyncio.Semaphore(concurrency)

    async def one(c: dict) -> None:
        async with sem:
            try:
                await fn(c)
            except RateLimitError:
                raise
            except (GitHubError, httpx.HTTPError) as e:
                job.rejected.append({"full_name": c["full_name"], "reason": f"error API: {e}"})
            finally:
                job.progress += 1
                job.rate = gh.rate

    tasks = [asyncio.create_task(one(c)) for c in pool]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        # Error fatal (mis. rate limit lewat batas tunggu, atau pembatalan):
        # hentikan task lain agar tidak terus memakai kuota, lalu teruskan error.
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _reasons(signals: dict, shared: bool, is_fork: bool, env_leak: bool = False) -> list[str]:
    r = []
    if is_fork:
        r.append("fork langsung")
    if shared:
        r.append("commit awal sama")
    if (signals.get("content") or 0) >= 0.5:
        r.append("isi file identik")
    if (signals["readme"] or 0) >= 0.5:
        r.append("README mirip")
    if (signals["tree"] or 0) >= 0.5:
        r.append("struktur file mirip")
    if signals["name"] >= 0.85:
        r.append("nama mirip")
    if env_leak:
        r.append("⚠ .env ter-commit")
    return r


MAX_ENV_EXAMPLE_FILES = 3  # batas jumlah file contoh yang isinya diambil per repo


async def _enrich(gh: GitHubClient, req: ScanRequest, c: dict, tree: Tree | None):
    """
    Data tambahan sesuai match_fields. Kembalikan (env_files, commits, env_text).
    Isi diambil HANYA dari file env contoh (placeholder); file .env asli cukup didata namanya.
    """
    fields = set(req.match_fields)
    env_files = match_env_files(tree.paths if tree else None, req.env_patterns)
    commits = None
    if "commits" in fields:
        commits = await gh.get_commit_messages(c["full_name"])
    env_text = None
    if "env" in fields and (req.include_keywords or req.exclude_keywords):
        branch = c.get("default_branch") or "main"
        examples = [e["path"] for e in env_files if e["kind"] == "example"][:MAX_ENV_EXAMPLE_FILES]
        texts = await asyncio.gather(*(gh.get_file_text(c["full_name"], p, branch) for p in examples))
        env_text = "\n".join(t for t in texts if t) or None
    return env_files, commits, env_text


def _env_info(env_files: list[dict]) -> dict:
    secret = [e["path"] for e in env_files if e["kind"] == "secret"]
    return {"env_files": env_files, "env_leak": bool(secret), "env_secret_count": len(secret)}


def _signals(a: dict, b: dict) -> dict:
    """a, b: dict berisi repo, readme, tree (Tree|None)."""
    ta, tb = a.get("tree"), b.get("tree")
    return {
        "name": round(name_similarity(a["repo"]["name"], b["repo"]["name"]), 3),
        "description": text_similarity(a["repo"].get("description"), b["repo"].get("description")),
        "readme": text_similarity(a["readme"], b["readme"]),
        "tree": tree_similarity(ta.paths if ta else None, tb.paths if tb else None),
        "content": content_similarity(ta.blobs if ta else None, tb.blobs if tb else None),
    }


def _round(signals: dict) -> dict:
    return {k: (round(v, 3) if v is not None else None) for k, v in signals.items()}


# ---------------------------------------------------------------------- entry point


async def run_scan(job: Job, concurrency: int = 6) -> None:
    req = job.request
    job.status = "running"

    def on_wait(resume_at: float | None, resource: str) -> None:
        job.waiting_until, job.waiting_resource = resume_at, (resource if resume_at else None)

    try:
        async with GitHubClient(
            req.token,
            wait_on_limit=req.wait_on_rate_limit,
            max_wait=req.max_wait_minutes * 60,
            on_wait=on_wait,
        ) as gh:
            if req.mode == "target":
                await _scan_target(job, gh, parse_target(req.target), concurrency)
            else:
                await _scan_keywords(job, gh, concurrency)
            job.rate = gh.rate
        job.status = "done"
        if req.mode == "target":
            job.stage = f"Selesai — {len(job.results)} kemungkinan duplikat ditemukan"
        else:
            n = sum(g["size"] for g in job.groups)
            job.stage = f"Selesai — {len(job.groups)} grup duplikat ({n} repo)"
    except asyncio.CancelledError:
        job.status, job.stage = "cancelled", "Dibatalkan — hasil sejauh ini tetap ditampilkan"
        _finalise_partial(job)
    except (GitHubError, ValueError) as e:
        job.status, job.error = "error", str(e)
        _finalise_partial(job)
    except Exception as e:  # noqa: BLE001 — tampilkan error ke UI, jangan biarkan job menggantung
        job.status, job.error = "error", f"{type(e).__name__}: {e}"
    finally:
        job.finished = time.time()
        job.waiting_until = job.waiting_resource = None


def _finalise_partial(job: Job) -> None:
    """Saat scan berhenti di tengah jalan, rapikan hasil yang sudah terkumpul."""
    job.results.sort(key=lambda r: r["score"], reverse=True)
    if job.request.mode == "keywords" and not job.groups and job._prints:
        job.groups = group_duplicates(job._prints, job.request.min_score)


# ---------------------------------------------------------------------- mode target


async def _scan_target(job: Job, gh: GitHubClient, full_name: str, concurrency: int) -> None:
    req = job.request

    job.stage = f"Mengambil data target {full_name}…"
    target = await gh.get_repo(full_name)
    branch = target.get("default_branch") or "main"
    t_readme, t_tree, t_root = await asyncio.gather(
        gh.get_readme(full_name), gh.get_tree(full_name, branch), gh.get_root_commit(full_name)
    )
    t_env = match_env_files(t_tree.paths if t_tree else None, req.env_patterns)
    job.target = _summary(target) | {
        "root_commit": t_root, "files": len(t_tree.blobs) if t_tree else 0,
        "has_readme": bool(t_readme), "tree_truncated": bool(t_tree and t_tree.truncated),
    } | _env_info(t_env)
    job.rate = gh.rate
    if t_tree and t_tree.truncated:
        job.warnings.append("Daftar file target terpotong (repo sangat besar); skor isi/struktur mungkin kurang akurat")
    t_fp = {"repo": target, "readme": t_readme, "tree": t_tree}

    candidates: dict[str, dict] = {}
    forks_of_target: set[str] = set()
    if req.include_forks:
        job.stage = "Mengambil daftar fork…"
        try:
            forks = await gh.list_forks(full_name)
            for f in forks:
                candidates[f["full_name"].lower()] = f
                forks_of_target.add(f["full_name"].lower())
                job.collected += 1
            job.queries.append(f"forks of {full_name} → {len(forks)}")
            if len(forks) >= 400 and (target.get("forks_count") or 0) > 400:
                job.warnings.append(
                    f"Repo punya {target['forks_count']} fork; hanya 400 terpopuler yang diperiksa"
                )
        except GitHubError as e:
            job.warnings.append(f"Gagal mengambil fork: {e}")

    await _collect(job, gh, build_queries(req, target, t_readme), candidates, per_page=50)
    candidates.pop(full_name.lower(), None)
    candidates.pop(target["full_name"].lower(), None)

    pool = _prefilter(job, candidates)
    pool.sort(
        key=lambda c: (c["full_name"].lower() in forks_of_target, name_similarity(c["name"], target["name"])),
        reverse=True,
    )
    pool = _cap(job, pool)

    async def analyse(c: dict) -> None:
        if "default_branch" not in c or "stargazers_count" not in c:
            c = await gh.get_repo(c["full_name"])  # hasil code search tidak lengkap
        fn = c["full_name"]
        readme, tree = await asyncio.gather(
            gh.get_readme(fn), gh.get_tree(fn, c.get("default_branch") or "main")
        )
        env_files, commits, env_text = await _enrich(gh, req, c, tree)
        hay = build_haystack(
            c, req.match_fields, readme=readme, commits=commits,
            files=tree.paths if tree else None,
            env_paths=[e["path"] for e in env_files], env_text=env_text,
        )
        ok, why = passes_keyword_filters(hay, req.include_keywords, req.exclude_keywords, req.include_mode)
        if not ok:
            job.rejected.append({"full_name": fn, "reason": why})
            return

        shared = bool(t_root) and await gh.has_commit(fn, t_root)
        is_fork = fn.lower() in forks_of_target
        signals = _signals({"repo": c, "readme": readme, "tree": tree}, t_fp)
        score = combined_score(**signals, shared_commit=shared, is_fork=is_fork)
        env = _env_info(env_files)
        if score < req.min_score:
            job.rejected.append({"full_name": fn, "reason": f"skor {score:.0%} < minimum"})
            return
        shared_files = shared_blob_paths(
            tree.blobs if tree else None, t_tree.blobs if t_tree else None
        )
        job.results.append(_summary(c) | env | {
            "score": score, "signals": _round(signals), "shared_commit": shared,
            "is_fork_of_target": is_fork, "reasons": _reasons(signals, shared, is_fork, env["env_leak"]),
            "shared_files": shared_files,
            "tree_truncated": bool(tree and tree.truncated),
        })

    await _run_pool(job, gh, pool, analyse, concurrency)
    job.results.sort(key=lambda r: r["score"], reverse=True)


# ---------------------------------------------------------------------- mode keyword


async def _scan_keywords(job: Job, gh: GitHubClient, concurrency: int) -> None:
    req = job.request
    if not gh.authenticated:
        job.warnings.append(
            "Tanpa token, mode keyword cepat menghabiskan rate limit (±4 request per repo)"
        )

    candidates: dict[str, dict] = {}
    await _collect(job, gh, build_keyword_queries(req), candidates, per_page=100)
    pool = _cap(job, _prefilter(job, candidates))  # urutan = relevansi dari GitHub search

    # 1. Ambil "sidik jari" tiap repo: README, daftar file, root commit
    prints = job._prints

    async def fingerprint(c: dict) -> None:
        fn = c["full_name"]
        readme, tree, root = await asyncio.gather(
            gh.get_readme(fn), gh.get_tree(fn, c.get("default_branch") or "main"), gh.get_root_commit(fn)
        )
        env_files, commits, env_text = await _enrich(gh, req, c, tree)
        hay = build_haystack(
            c, req.match_fields, readme=readme, commits=commits,
            files=tree.paths if tree else None,
            env_paths=[e["path"] for e in env_files], env_text=env_text,
        )
        ok, why = passes_keyword_filters(hay, req.include_keywords, req.exclude_keywords, req.include_mode)
        if not ok:
            job.rejected.append({"full_name": fn, "reason": why})
            return
        prints.append({"repo": c, "readme": readme, "tree": tree, "root": root, "env": env_files})

    await _run_pool(job, gh, pool, fingerprint, concurrency)

    # 2. Bandingkan setiap pasangan & kelompokkan (union-find)
    job.stage = f"Membandingkan {len(prints)} repo satu sama lain…"
    job.groups = group_duplicates(prints, req.min_score)
    grouped = {m["full_name"] for g in job.groups for m in g["members"]}
    singles = len(prints) - len(grouped)
    if singles:
        job.warnings.append(f"{singles} repo lolos filter tapi tidak punya duplikat di antara hasil")


def group_duplicates(prints: list[dict], min_score: float) -> list[dict]:
    """Kelompokkan repo yang saling mirip. prints: [{repo, readme, tree, root}]."""
    n = len(prints)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    best: dict[int, tuple[float, int, dict, bool]] = {}
    for i, j in combinations(range(n), 2):
        a, b = prints[i], prints[j]
        shared = bool(a["root"]) and a["root"] == b["root"]
        signals = _signals(a, b)
        score = combined_score(**signals, shared_commit=shared)
        if score < min_score:
            continue
        parent[find(i)] = find(j)
        for x, y in ((i, j), (j, i)):
            if x not in best or score > best[x][0]:
                best[x] = (score, y, signals, shared)

    clusters: dict[int, list[int]] = {}
    for i in best:
        clusters.setdefault(find(i), []).append(i)

    groups = []
    for idxs in clusters.values():
        members = []
        for i in idxs:
            score, other, signals, shared = best[i]
            env = _env_info(prints[i].get("env") or [])
            ta, tb = prints[i].get("tree"), prints[other].get("tree")
            members.append(_summary(prints[i]["repo"]) | env | {
                "best_match": prints[other]["repo"]["full_name"],
                "score": score,
                "signals": _round(signals),
                "shared_commit": shared,
                "reasons": _reasons(signals, shared, False, env["env_leak"]),
                "shared_files": shared_blob_paths(ta.blobs if ta else None, tb.blobs if tb else None),
                "tree_truncated": bool(ta and ta.truncated),
            })
        # Repo tertua di grup = kemungkinan besar yang asli
        members.sort(key=lambda m: m.get("created_at") or "9999")
        members[0]["likely_original"] = True
        groups.append({
            "size": len(members),
            "max_score": max(m["score"] for m in members),
            "shared_commit": any(m["shared_commit"] for m in members),
            "original": members[0]["full_name"],
            "members": members,
        })
    groups.sort(key=lambda g: (g["max_score"], g["size"]), reverse=True)
    for k, g in enumerate(groups, 1):
        g["id"] = k
    return groups


async def compare_repos(a: str, b: str, token: str | None, env_patterns: list[str] | None = None) -> dict:
    """Bandingkan dua repo spesifik secara langsung. Dipakai endpoint /api/compare."""
    env_patterns = env_patterns or list(DEFAULT_ENV_PATTERNS)
    a, b = parse_target(a), parse_target(b)
    async with GitHubClient(token, wait_on_limit=False) as gh:
        ra, rb = await asyncio.gather(gh.get_repo(a), gh.get_repo(b))

        async def fp(repo: dict) -> dict:
            fn = repo["full_name"]
            readme, tree, root = await asyncio.gather(
                gh.get_readme(fn), gh.get_tree(fn, repo.get("default_branch") or "main"),
                gh.get_root_commit(fn),
            )
            return {"repo": repo, "readme": readme, "tree": tree, "root": root}

        fa, fb = await asyncio.gather(fp(ra), fp(rb))
        shared = bool(fa["root"]) and fa["root"] == fb["root"]
        signals = _signals(fa, fb)

        def env_of(f: dict) -> dict:
            return _env_info(match_env_files(f["tree"].paths if f["tree"] else None, env_patterns))

        return {
            "a": _summary(ra) | env_of(fa),
            "b": _summary(rb) | env_of(fb),
            "score": combined_score(**signals, shared_commit=shared),
            "signals": _round(signals),
            "shared_commit": shared,
            "reasons": _reasons(signals, shared, False),
            "shared_files": shared_blob_paths(
                fa["tree"].blobs if fa["tree"] else None, fb["tree"].blobs if fb["tree"] else None
            ),
            "rate": gh.rate,
        }


def _summary(r: dict) -> dict:
    return {
        "full_name": r.get("full_name"),
        "html_url": r.get("html_url"),
        "description": r.get("description"),
        "stars": r.get("stargazers_count"),
        "forks": r.get("forks_count"),
        "language": r.get("language"),
        "fork": r.get("fork"),
        "topics": r.get("topics") or [],
        "created_at": r.get("created_at"),
        "pushed_at": r.get("pushed_at"),
        "owner_avatar": (r.get("owner") or {}).get("avatar_url"),
    }
