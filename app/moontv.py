"""MoonTV / LunaTV 搜索客户端（兼容 localstorage 与数据库两种存储模式）。"""
import json
import logging
import urllib.parse

import aiohttp

log = logging.getLogger(__name__)

UA = "XiaoTV/0.1 (+https://github.com/local/xiaotv)"


class MoonTVClient:
    def __init__(self, base_url: str, username: str = "", password: str = ""):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.session: aiohttp.ClientSession | None = None
        self.logged_in = False

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                headers={"User-Agent": UA},
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self.session

    async def login(self) -> bool:
        if not self.password:
            # 未设置访问密码的 MoonTV 无需登录
            self.logged_in = True
            return True
        session = await self._ensure_session()
        payload: dict = {"password": self.password}
        if self.username:
            payload["username"] = self.username
        try:
            async with session.post(
                f"{self.base_url}/api/login", json=payload
            ) as r:
                data = await r.json(content_type=None)
                ok = r.status == 200 and data.get("ok", False)
        except Exception as e:  # noqa: BLE001
            log.error("MoonTV 登录请求失败: %s", e)
            self.logged_in = False
            return False
        self.logged_in = ok
        if ok:
            log.info("MoonTV 登录成功: %s", self.base_url)
        else:
            log.error("MoonTV 登录失败: %s", data)
        return ok

    def _forge_auth_cookie(self) -> None:
        """localstorage 模式下搜索接口校验 cookie.username 的兜底：
        手动构造 auth cookie（中间件只校验 password）。"""
        assert self.session is not None
        auth = {
            "role": "user",
            "password": self.password,
            "username": self.username or "xiaotv",
        }
        value = urllib.parse.quote(json.dumps(auth, ensure_ascii=False))
        self.session.cookie_jar.update_cookies(
            {"auth": value}, response_url=aiohttp.client.URL(self.base_url)
        )

    async def search(self, query: str) -> list[dict]:
        """搜索影片，返回 [{title, episodes, source_name, year, poster, ...}]"""
        session = await self._ensure_session()
        if self.password and not self.logged_in:
            await self.login()

        async def _do_search() -> tuple[int, dict]:
            async with session.get(
                f"{self.base_url}/api/search",
                params={"q": query},
            ) as r:
                try:
                    return r.status, await r.json(content_type=None)
                except Exception:  # noqa: BLE001
                    return r.status, {}

        status, data = await _do_search()
        if status == 401 and self.password:
            # 重新登录再试一次
            log.info("MoonTV 搜索 401，尝试重新登录")
            await self.login()
            status, data = await _do_search()
        if status == 401 and self.password:
            # localstorage 模式 cookie 无 username 的兼容兜底
            log.info("MoonTV 搜索仍 401，手动构造 auth cookie 重试")
            self._forge_auth_cookie()
            status, data = await _do_search()
        if status != 200:
            raise RuntimeError(f"MoonTV 搜索失败: HTTP {status}")
        results = data.get("results") or []
        # 过滤无播放地址的结果
        return [r for r in results if r.get("episodes")]

    async def search_first(self, query: str, media_type: str = "") -> dict:
        """返回第一个可用结果: {title, url, source_name, year, episode_count}"""
        results = await self.search(query)
        if not results:
            raise RuntimeError(f"MoonTV 没有搜到「{query}」")
        first = results[0]
        episodes = first.get("episodes") or []
        return {
            "title": first.get("title") or query,
            "url": episodes[0],
            "source_name": first.get("source_name") or "",
            "year": first.get("year") or "",
            "episode_count": len(episodes),
            "total_results": len(results),
        }

    @staticmethod
    async def measure_source(url: str, timeout: float = 6.0) -> float | None:
        """测源延迟：播放列表 + 首分片（读 1KB）总耗时（秒）；失败返回 None。"""
        import time

        t0 = time.monotonic()
        try:
            t = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=t) as s:
                headers = {"User-Agent": GENERIC_UA}
                async with s.get(url, headers=headers) as r:
                    if r.status != 200:
                        return None
                    body = await r.text(errors="replace")
                seg = next(
                    (l.strip() for l in body.splitlines()
                     if l.strip() and not l.startswith("#")),
                    None,
                )
                if not seg:
                    return None
                seg_url = urllib.parse.urljoin(url, seg)
                async with s.get(seg_url, headers=headers) as r2:
                    if r2.status not in (200, 206):
                        return None
                    await r2.content.read(1024)
            return time.monotonic() - t0
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _fmt(item: dict, latency: float | None, total: int) -> dict:
        episodes = item.get("episodes") or []
        return {
            "title": item.get("title") or "",
            "url": episodes[0] if episodes else "",
            "episodes": episodes,  # 全部剧集地址（选集用）
            "source_name": item.get("source_name") or "",
            "year": item.get("year") or "",
            "episode_count": len(episodes),
            "total_results": total,
            "latency": latency,  # None = 未通过预检/未检测
        }

    async def search_ranked(self, query: str, check_top: int = 8) -> list[dict]:
        """搜索并测延迟，返回按延迟升序排列的候选源（未通过预检的排最后）。"""
        import asyncio as _asyncio

        results = await self.search(query)
        if not results:
            raise RuntimeError(f"MoonTV 没有搜到「{query}」")

        total = len(results)
        candidates = results[:check_top]
        urls = [(r.get("episodes") or [""])[0] for r in candidates]
        # 第一轮：并发快速测量
        lats = list(await _asyncio.gather(*(self.measure_source(u, 6) for u in urls)))
        # 第二轮：全灭时逐个慢速复查（网络抖动容错）
        if all(lat is None for lat in lats):
            for i, u in enumerate(urls):
                lats[i] = await self.measure_source(u, 10)
        for r, lat in zip(candidates, lats):
            log.info(
                "测速 %s [%s] %s",
                f"{lat:.1f}s" if lat is not None else "✗",
                r.get("source_name"),
                r.get("title"),
            )
        paired = list(zip(candidates, lats))
        healthy = sorted((p for p in paired if p[1] is not None), key=lambda p: p[1])
        unhealthy = [p for p in paired if p[1] is None]
        ranked = [self._fmt(r, lat, total) for r, lat in healthy + unhealthy]
        # 未参与检测的剩余结果排最后（延迟 None，换源时可兜底尝试）
        ranked += [self._fmt(r, None, total) for r in results[check_top:]]
        return ranked

    async def close(self) -> None:
        self.logged_in = False
        try:
            if self.session and not self.session.closed:
                await self.session.close()
        except Exception:  # noqa: BLE001
            pass
