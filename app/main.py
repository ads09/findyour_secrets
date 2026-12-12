"""FastAPI app: API + UI statis untuk GitHub Duplicate Repository Scanner."""
from __future__ import annotations

import asyncio
import csv
import io
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .github_client import GitHubError, RateLimitError
from .scanner import JOBS, ScanRequest, compare_repos, create_job, parse_target, run_scan

STATIC = Path(__file__).parent / "static"

app = FastAPI(title="GitHub Duplicate Repo Scanner")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
_tasks: dict[str, asyncio.Task] = {}  # job_id → task


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/config")
async def config():
    return {"server_token": bool(os.getenv("GITHUB_TOKEN"))}


@app.post("/api/scan")
async def start_scan(req: ScanRequest):
    if req.target:
        try:
            parse_target(req.target)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    if not req.token:
        req.token = os.getenv("GITHUB_TOKEN") or None
    job = create_job(req)
    task = asyncio.create_task(run_scan(job))
    _tasks[job.id] = task
    task.add_done_callback(lambda _t, jid=job.id: _tasks.pop(jid, None))
    return {"id": job.id}


@app.get("/api/scans")
async def list_scans():
    """Riwayat scan di proses ini (terbaru dulu)."""
    def label(j):
        r = j.request
        return r.target if r.target else "kw: " + ", ".join(r.include_keywords + r.custom_queries)[:60]

    jobs = sorted(JOBS.values(), key=lambda j: j.started, reverse=True)
    return [{
        "id": j.id, "mode": j.request.mode, "status": j.status, "label": label(j),
        "results": len(j.results), "groups": len(j.groups),
        "started": j.started, "elapsed": round((j.finished or j.started) - j.started, 1),
    } for j in jobs]


class CompareRequest(BaseModel):
    a: str
    b: str
    token: str | None = None
    env_patterns: list[str] = []


@app.post("/api/compare")
async def compare(req: CompareRequest):
    token = req.token or os.getenv("GITHUB_TOKEN") or None
    try:
        return await compare_repos(req.a, req.b, token, req.env_patterns or None)
    except (ValueError, RateLimitError) as e:
        raise HTTPException(422, str(e)) from e
    except GitHubError as e:
        raise HTTPException(502, str(e)) from e


def _get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Job tidak ditemukan")
    return job


@app.get("/api/scan/{job_id}")
async def scan_status(job_id: str):
    return _get_job(job_id).public()


@app.post("/api/scan/{job_id}/cancel")
async def cancel_scan(job_id: str):
    job = _get_job(job_id)
    task = _tasks.get(job_id)
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    return {"status": job.status}


@app.get("/api/scan/{job_id}/export")
async def export(job_id: str, format: str = "csv"):
    job = _get_job(job_id)
    if format == "json":
        return JSONResponse(
            job.public(),
            headers={"Content-Disposition": f'attachment; filename="scan-{job_id}.json"'},
        )
    buf = io.StringIO()
    w = csv.writer(buf)
    sig_cols = ["content_sim", "readme_sim", "tree_sim", "name_sim", "description_sim"]
    tail = ["stars", "language", "created_at", "reasons", "description"]

    def sig(r):
        s = r["signals"]
        return [s.get("content"), s["readme"], s["tree"], s["name"], s["description"]]

    def info(r):
        return [r["stars"], r["language"], r["created_at"], "; ".join(r["reasons"]), r["description"] or ""]

    if job.request.mode == "keywords":
        w.writerow(["group", "full_name", "url", "likely_original", "best_match", "score",
                    *sig_cols, "shared_commit", "shared_files", *tail])
        for g in job.groups:
            for r in g["members"]:
                w.writerow([g["id"], r["full_name"], r["html_url"], bool(r.get("likely_original")),
                            r["best_match"], r["score"], *sig(r), r["shared_commit"],
                            len(r.get("shared_files") or []), *info(r)])
    else:
        w.writerow(["full_name", "url", "score", *sig_cols, "shared_commit", "fork_of_target",
                    "shared_files", *tail])
        for r in job.results:
            w.writerow([r["full_name"], r["html_url"], r["score"], *sig(r), r["shared_commit"],
                        r["is_fork_of_target"], len(r.get("shared_files") or []), *info(r)])
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="scan-{job_id}.csv"'},
    )
