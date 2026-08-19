"""B站搜索 + 播放直链解析（WBI 签名，免登录）。"""
import hashlib
import logging
import re
import time
import urllib.parse

import aiohttp

log = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_EM_TAG = re.compile(r"</?em[^>]*>")


def _mixin_key(raw: str) -> str:
    return "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def wbi_sign(params: dict, img_key: str, sub_key: str) -> dict:
    mixin = _mixin_key(img_key + sub_key)
    params = dict(params)
    params["wts"] = int(time.time())
    params = {
        k: "".join(c for c in str(v) if c not in "!'()*")
        for k, v in sorted(params.items())
    }
    query = urllib.parse.urlencode(params)
    params["w_rid"] = hashlib.md5((query + mixin).encode()).hexdigest()
    return params


class BilibiliClient:
    def __init__(self):
        self.session: aiohttp.ClientSession | None = None
        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_ts = 0.0
        self._cookies_ready = False

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                headers={"User-Agent": UA, "Referer": "https://www.bilibili.com"},
                timeout=aiohttp.ClientTimeout(total=20),
            )
        return self.session

    async def _ensure_cookies(self) -> None:
        """拿 buvid3/buvid4，降低搜索接口风控概率。"""
        if self._cookies_ready:
            return
        session = await self._ensure_session()
        try:
            async with session.get(
                "https://api.bilibili.com/x/frontend/finger/spi"
            ) as r:
                data = await r.json(content_type=None)
                d = data.get("data") or {}
                if d.get("b_3"):
                    session.cookie_jar.update_cookies(
                        {"buvid3": d["b_3"], "buvid4": d.get("b_4", "")},
                        response_url=aiohttp.client.URL("https://api.bilibili.com"),
                    )
            self._cookies_ready = True
        except Exception:  # noqa: BLE001
            log.warning("获取 B站 buvid 失败（将继续尝试搜索）")

    async def _get_wbi_keys(self) -> tuple[str, str]:
        if self._wbi_keys and time.time() - self._wbi_ts < 3600:
            return self._wbi_keys
        session = await self._ensure_session()
        async with session.get(
            "https://api.bilibili.com/x/web-interface/nav"
        ) as r:
            data = await r.json(content_type=None)
        wbi_img = (data.get("data") or {}).get("wbi_img") or {}
        img_key = wbi_img.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
        sub_key = wbi_img.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
        if not img_key or not sub_key:
            raise RuntimeError(f"获取 WBI 密钥失败: {data}")
        self._wbi_keys = (img_key, sub_key)
        self._wbi_ts = time.time()
        return self._wbi_keys

    async def search(self, keyword: str, limit: int = 5) -> list[dict]:
        """搜索视频，返回 [{bvid, title, author, duration, play}]"""
        await self._ensure_cookies()
        session = await self._ensure_session()
        img_key, sub_key = await self._get_wbi_keys()
        params = wbi_sign(
            {
                "search_type": "video",
                "keyword": keyword,
                "page": 1,
                "order": "totalrank",
            },
            img_key,
            sub_key,
        )
        async with session.get(
            "https://api.bilibili.com/x/web-interface/wbi/search/type",
            params=params,
        ) as r:
            data = await r.json(content_type=None)
        if data.get("code") != 0:
            raise RuntimeError(f"B站搜索失败: code={data.get('code')} {data.get('message')}")
        results = (data.get("data") or {}).get("result") or []
        out = []
        for item in results:
            bvid = item.get("bvid")
            if not bvid:
                continue
            out.append(
                {
                    "bvid": bvid,
                    "title": _EM_TAG.sub("", item.get("title") or ""),
                    "author": item.get("author") or "",
                    "duration": item.get("duration") or "",
                    "play": item.get("play") or 0,
                }
            )
            if len(out) >= limit:
                break
        return out

    async def get_cid(self, bvid: str) -> tuple[int, str]:
        """返回 (第一个分P的 cid, 视频标题)"""
        session = await self._ensure_session()
        async with session.get(
            "https://api.bilibili.com/x/web-interface/view",
            params={"bvid": bvid},
        ) as r:
            data = await r.json(content_type=None)
        if data.get("code") != 0:
            raise RuntimeError(f"获取视频信息失败: {data.get('message')}")
        d = data["data"]
        pages = d.get("pages") or []
        if not pages:
            raise RuntimeError("视频无分P信息")
        return int(pages[0]["cid"]), d.get("title") or bvid

    async def get_playlist(self, bvid: str, search_fallback: list[dict] | None = None) -> tuple[str, list[dict]]:
        """把一个搜索结果展开成播放列表。

        返回 (列表类型, [{bvid, cid, title}])：
        - "season" 合集（up主建的合集，各集 bvid 不同）
        - "pages"  多分P视频（同 bvid 不同 cid）
        - "search" 普通单集视频 → 用搜索结果列表作为播放列表
        """
        session = await self._ensure_session()
        async with session.get(
            "https://api.bilibili.com/x/web-interface/view",
            params={"bvid": bvid},
        ) as r:
            data = await r.json(content_type=None)
        if data.get("code") != 0:
            raise RuntimeError(f"获取视频信息失败: {data.get('message')}")
        d = data["data"]

        # 合集优先
        season = d.get("ugc_season") or {}
        sections = season.get("sections") or []
        episodes = sections[0].get("episodes", []) if sections else []
        if len(episodes) > 1:
            items = [
                {
                    "bvid": ep.get("bvid") or bvid,
                    "cid": int(ep.get("cid") or 0),
                    "title": ep.get("title") or d.get("title") or "",
                }
                for ep in episodes
                if ep.get("bvid") and ep.get("cid")
            ]
            if len(items) > 1:
                log.info("命中合集《%s》共 %d 集", season.get("title") or d.get("title"), len(items))
                return "season", items

        # 多分P
        pages = d.get("pages") or []
        if len(pages) > 1:
            items = [
                {
                    "bvid": bvid,
                    "cid": int(p["cid"]),
                    "title": f"{d.get('title', '')} P{p.get('page', i + 1)}"
                    + (f" {p['part']}" if p.get("part") else ""),
                }
                for i, p in enumerate(pages)
            ]
            log.info("多分P视频《%s》共 %d 集", d.get("title"), len(items))
            return "pages", items

        # 单集 → 用搜索列表
        if search_fallback:
            items = [
                {"bvid": it["bvid"], "cid": 0, "title": it["title"]}
                for it in search_fallback
                if it.get("bvid")
            ]
            log.info("单集视频，使用搜索列表（%d 条）作为播放列表", len(items))
            return "search", items
        return "single", [{"bvid": bvid, "cid": int(pages[0]["cid"]), "title": d.get("title") or bvid}]

    async def resolve(self, bvid: str, cid: int = 0) -> tuple[str, str]:
        """解析 (bvid, cid) 的 mp4 直链，返回 (url, 页面标题)。"""
        if not cid:
            cid, title = await self.get_cid(bvid)
            return await self.playurl(bvid, cid), title
        return await self.playurl(bvid, cid), ""

    async def playurl(self, bvid: str, cid: int) -> str:
        """解析 mp4 直链（platform=html5 免登录，清晰度以返回为准）。"""
        session = await self._ensure_session()
        async with session.get(
            "https://api.bilibili.com/x/player/playurl",
            params={
                "bvid": bvid,
                "cid": cid,
                "platform": "html5",
                "high_quality": 1,
                "type": "mp4",
            },
        ) as r:
            data = await r.json(content_type=None)
        if data.get("code") != 0:
            raise RuntimeError(f"解析播放地址失败: {data.get('message')}")
        durl = (data.get("data") or {}).get("durl") or []
        if not durl:
            raise RuntimeError("未返回可用播放地址")
        return durl[0]["url"]

    async def search_first_playable(self, keyword: str) -> dict:
        """搜索并解析第一条结果的直链。返回 {title, bvid, url}"""
        results = await self.search(keyword, limit=5)
        if not results:
            # 偶发风控/空结果：重建会话（刷新 cookie）后重试一次
            log.info("B站搜索为空，重建会话重试")
            await self.close()
            self._cookies_ready = False
            self._wbi_keys = None
            results = await self.search(keyword, limit=5)
        if not results:
            raise RuntimeError(f"B站没有搜到「{keyword}」相关视频")
        last_err: Exception | None = None
        for item in results:
            try:
                cid, title = await self.get_cid(item["bvid"])
                url = await self.playurl(item["bvid"], cid)
                return {"title": title, "bvid": item["bvid"], "url": url}
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("解析 %s 失败: %s，尝试下一条", item["bvid"], e)
        raise RuntimeError(f"B站视频解析全部失败: {last_err}")

    async def close(self) -> None:
        try:
            if self.session and not self.session.closed:
                await self.session.close()
        except Exception:  # noqa: BLE001
            pass
