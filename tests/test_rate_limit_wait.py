"""Menunggu rate limit reset alih-alih gagal, dan membatalkan scan yang sedang menunggu."""
import asyncio

import httpx
import pytest
import respx

from app.github_client import GitHubClient, RateLimitError

API = "https://api.github.com"
NOW = 1_000_000.0


class FakeTime:
    """Jam palsu: sleep() memajukan waktu tanpa benar-benar menunggu."""

    def __init__(self):
        self.now = NOW
        self.slept = 0.0

    def clock(self):
        return self.now

    async def sleep(self, s):
        self.slept += s
        self.now += s


def limited(reset_in: int):
    return httpx.Response(
        403,
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-limit": "60",
                 "x-ratelimit-reset": str(int(NOW + reset_in)), "x-ratelimit-resource": "core"},
        json={"message": "API rate limit exceeded"},
    )


async def test_waits_until_reset_then_retries():
    t = FakeTime()
    events = []
    with respx.mock(base_url=API) as m:
        route = m.get("/repos/a/b").mock(side_effect=[limited(100), httpx.Response(200, json={"ok": 1})])
        async with GitHubClient(wait_on_limit=True, on_wait=lambda at, res: events.append((at, res)),
                                sleep=t.sleep, clock=t.clock) as gh:
            assert await gh.get_repo("a/b") == {"ok": 1}
    assert route.call_count == 2
    assert 100 <= t.slept <= 105
    assert events[0][1] == "core" and events[0][0] is not None  # mulai menunggu
    assert events[-1] == (None, "core")  # selesai menunggu


async def test_secondary_limit_uses_retry_after():
    t = FakeTime()
    with respx.mock(base_url=API) as m:
        m.get("/search/repositories").mock(side_effect=[
            httpx.Response(429, headers={"retry-after": "30"}, json={"message": "secondary rate limit"}),
            httpx.Response(200, json={"items": []}),
        ])
        async with GitHubClient(wait_on_limit=True, sleep=t.sleep, clock=t.clock) as gh:
            assert await gh.search_repos("x") == []
    assert 30 <= t.slept <= 32


async def test_gives_up_when_reset_exceeds_max_wait():
    t = FakeTime()
    with respx.mock(base_url=API) as m:
        m.get("/repos/a/b").mock(return_value=limited(3600))
        async with GitHubClient(wait_on_limit=True, max_wait=600, sleep=t.sleep, clock=t.clock) as gh:
            with pytest.raises(RateLimitError, match="melebihi batas tunggu"):
                await gh.get_repo("a/b")
    assert t.slept == 0


async def test_no_wait_raises_immediately():
    with respx.mock(base_url=API) as m:
        m.get("/repos/a/b").mock(return_value=limited(100))
        async with GitHubClient(wait_on_limit=False) as gh:
            with pytest.raises(RateLimitError, match="tunggu otomatis"):
                await gh.get_repo("a/b")


async def test_cancel_while_waiting_via_api():
    from app.main import app

    with respx.mock(base_url=API, assert_all_called=False) as m:
        m.get("/repos/orig/x").mock(return_value=limited(1800))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            jid = (await c.post("/api/scan", json={"target": "orig/x"})).json()["id"]
            for _ in range(50):  # tunggu sampai job masuk status menunggu
                d = (await c.get(f"/api/scan/{jid}")).json()
                if d["waiting_until"]:
                    break
                await asyncio.sleep(0.02)
            assert d["status"] == "running" and d["waiting_resource"] == "core"

            r = await c.post(f"/api/scan/{jid}/cancel")
            assert r.json()["status"] == "cancelled"
            d = (await c.get(f"/api/scan/{jid}")).json()
            assert d["status"] == "cancelled" and d["waiting_until"] is None
