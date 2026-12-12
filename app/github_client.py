"""Client async minimal untuk GitHub REST API."""
from __future__ import annotations

import asyncio
import base64
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

API = "https://api.github.com"
_LAST_PAGE_RE = re.compile(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"')


@dataclass
class Tree:
    """Daftar file sebuah repo. blobs: path → blob SHA (identik = isi byte sama)."""

    blobs: dict[str, str] = field(default_factory=dict)
    truncated: bool = False

    @property
    def paths(self) -> list[str]:
        return list(self.blobs)


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class RateLimitError(GitHubError):
    pass


def _resource_for(path: str) -> str:
    if path.startswith("/search/code"):
        return "code_search"
    if path.startswith("/search/"):
        return "search"
    return "core"


class GitHubClient:
    """
    wait_on_limit: bila rate limit habis, tunggu sampai reset lalu ulangi request
                   (maksimal ``max_wait`` detik), alih-alih langsung gagal.
    on_wait:       callback(resume_at | None, resource) — dipanggil saat mulai & selesai menunggu.
    """

    def __init__(
        self,
        token: str | None = None,
        timeout: float = 20.0,
        *,
        wait_on_limit: bool = False,
        max_wait: float = 3900,
        on_wait: Callable[[float | None, str], None] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "repo-duplicate-scanner",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.authenticated = bool(token)
        # follow_redirects: GitHub membalas 301 untuk repo yang sudah di-rename/pindah owner.
        self._http = httpx.AsyncClient(
            base_url=API, headers=headers, timeout=timeout, follow_redirects=True
        )
        self.rate: dict[str, Any] = {}
        self.wait_on_limit = wait_on_limit
        self.max_wait = max_wait
        self._on_wait = on_wait or (lambda *_: None)
        self._sleep, self._clock = sleep, clock
        self._resume_at: dict[str, float] = {}  # per resource: jangan kirim request sebelum waktu ini

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._http.aclose()

    @staticmethod
    def _is_rate_limited(r: httpx.Response) -> bool:
        if r.status_code not in (403, 429):
            return False
        return (
            r.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in r.headers
            or "rate limit" in r.text.lower()
        )

    def _limit_wait(self, r: httpx.Response) -> float:
        """Berapa detik harus menunggu sebelum boleh mencoba lagi."""
        ra = r.headers.get("retry-after", "")
        if ra.isdigit():  # secondary rate limit
            return float(ra) + 1
        reset = r.headers.get("x-ratelimit-reset", "")
        if r.headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
            return max(int(reset) - self._clock(), 0) + 2
        return 60.0  # tidak ada petunjuk: saran GitHub = tunggu ≥ 1 menit

    async def _wait_until(self, resume_at: float, resource: str) -> None:
        self._on_wait(resume_at, resource)
        try:
            while (left := resume_at - self._clock()) > 0:
                await self._sleep(min(left, 5))  # potong kecil agar pembatalan cepat terasa
        finally:
            self._on_wait(None, resource)

    async def _get(self, path: str, params: dict | None = None, allow_404: bool = False):
        resource = _resource_for(path)
        while True:
            if self._resume_at.get(resource, 0) > self._clock():  # request lain sedang menunggu reset
                await self._wait_until(self._resume_at[resource], resource)

            r = await self._http.get(path, params=params)
            if "x-ratelimit-remaining" in r.headers:
                self.rate = {
                    "resource": r.headers.get("x-ratelimit-resource"),
                    "remaining": int(r.headers["x-ratelimit-remaining"]),
                    "limit": int(r.headers.get("x-ratelimit-limit", 0)),
                    "reset": int(r.headers.get("x-ratelimit-reset", 0)),
                }
            if not self._is_rate_limited(r):
                break

            wait = self._limit_wait(r)
            reset_txt = time.strftime("%H:%M:%S", time.localtime(self._clock() + wait))
            if not self.wait_on_limit:
                raise RateLimitError(
                    r.status_code,
                    f"rate limit {resource} habis (reset ±{reset_txt}) — gunakan GitHub token, "
                    "atau aktifkan 'tunggu otomatis'",
                )
            if wait > self.max_wait:
                raise RateLimitError(
                    r.status_code,
                    f"rate limit {resource} habis; reset ±{reset_txt} ({wait / 60:.0f} menit) "
                    f"melebihi batas tunggu {self.max_wait / 60:.0f} menit",
                )
            resume_at = self._clock() + wait
            self._resume_at[resource] = max(self._resume_at.get(resource, 0), resume_at)
            await self._wait_until(self._resume_at[resource], resource)

        if r.status_code == 404 and allow_404:
            return None
        if r.status_code == 409:  # repository kosong
            return None
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            raise GitHubError(r.status_code, msg)
        return r

    # ------------------------------------------------------------------ endpoints

    async def get_repo(self, full_name: str) -> dict:
        r = await self._get(f"/repos/{full_name}")
        return r.json()

    async def get_readme(self, full_name: str) -> str | None:
        r = await self._get(f"/repos/{full_name}/readme", allow_404=True)
        if r is None:
            return None
        data = r.json()
        try:
            return base64.b64decode(data.get("content", "")).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return None

    async def get_tree(self, full_name: str, branch: str, limit: int = 10000) -> "Tree | None":
        r = await self._get(
            f"/repos/{full_name}/git/trees/{branch}", params={"recursive": "1"}, allow_404=True
        )
        if r is None:
            return None
        data = r.json()
        blobs: dict[str, str] = {}
        total_blobs = 0
        for i in data.get("tree", []):
            if i.get("type") == "blob" and i.get("path"):
                total_blobs += 1
                if len(blobs) < limit:
                    blobs[i["path"]] = i.get("sha") or ""
        # truncated: GitHub memotong tree sangat besar, atau jumlah file melewati `limit` kita.
        truncated = bool(data.get("truncated")) or total_blobs > limit
        return Tree(blobs=blobs, truncated=truncated)

    async def get_root_commit(self, full_name: str) -> str | None:
        """SHA commit paling awal (root) dari default branch."""
        r = await self._get(f"/repos/{full_name}/commits", params={"per_page": 1}, allow_404=True)
        if r is None:
            return None
        m = _LAST_PAGE_RE.search(r.headers.get("link", ""))
        if m:
            r = await self._get(
                f"/repos/{full_name}/commits", params={"per_page": 1, "page": m.group(1)}
            )
            if r is None:
                return None
        commits = r.json()
        if isinstance(commits, list) and commits:
            return commits[-1].get("sha")
        return None

    async def get_commit_messages(self, full_name: str, limit: int = 30) -> str | None:
        """Gabungan pesan commit terbaru, untuk pencocokan keyword."""
        r = await self._get(
            f"/repos/{full_name}/commits", params={"per_page": min(limit, 100)}, allow_404=True
        )
        if r is None:
            return None
        msgs = [(c.get("commit") or {}).get("message", "") for c in r.json()]
        return "\n".join(m for m in msgs if m) or None

    async def get_file_text(self, full_name: str, path: str, ref: str, max_bytes: int = 20000) -> str | None:
        """Ambil isi satu file teks. Dipakai hanya untuk file env CONTOH (placeholder)."""
        r = await self._get(
            f"/repos/{full_name}/contents/{path}", params={"ref": ref}, allow_404=True
        )
        if r is None:
            return None
        data = r.json()
        if isinstance(data, list) or data.get("encoding") != "base64":
            return None
        if (data.get("size") or 0) > max_bytes:
            return None
        try:
            return base64.b64decode(data.get("content", "")).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return None

    async def has_commit(self, full_name: str, sha: str) -> bool:
        try:
            r = await self._get(f"/repos/{full_name}/commits/{sha}", allow_404=True)
        except GitHubError as e:
            if e.status == 422:  # "No commit found for SHA"
                return False
            raise
        return r is not None and r.status_code == 200

    async def search_repos(self, query: str, per_page: int = 50, pages: int = 1) -> list[dict]:
        out: list[dict] = []
        for page in range(1, pages + 1):
            r = await self._get(
                "/search/repositories",
                params={"q": query, "per_page": per_page, "page": page},
            )
            items = r.json().get("items", [])
            out.extend(items)
            if len(items) < per_page:
                break
        return out

    async def search_code(self, query: str, per_page: int = 30) -> list[dict]:
        """Code search (wajib token). Mengembalikan objek repository unik."""
        r = await self._get("/search/code", params={"q": query, "per_page": per_page})
        seen, repos = set(), []
        for item in r.json().get("items", []):
            repo = item.get("repository") or {}
            if repo.get("full_name") and repo["full_name"] not in seen:
                seen.add(repo["full_name"])
                repos.append(repo)
        return repos

    async def list_forks(self, full_name: str, max_forks: int = 400) -> list[dict]:
        """Daftar fork, berpaginasi sampai `max_forks` (fork terpopuler lebih dulu)."""
        out: list[dict] = []
        per_page = 100
        for page in range(1, (max_forks // per_page) + 2):
            r = await self._get(
                f"/repos/{full_name}/forks",
                params={"per_page": per_page, "page": page, "sort": "stargazers"},
            )
            items = r.json()
            out.extend(items)
            if len(items) < per_page or len(out) >= max_forks:
                break
        return out[:max_forks]
