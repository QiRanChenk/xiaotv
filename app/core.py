"""核心编排：轮询小爱音箱语音 → 解析指令 → 搜索 → 投屏。"""
import asyncio
import logging
import time

from . import bilibili, commands, dlna, moontv, proxy, xiaomi
from .config import detect_lan_ip

log = logging.getLogger(__name__)

# 常见语音识别混淆词纠正（小爱同学容易把片名听成同音词）
ASR_CORRECTIONS = {
    "西红柿首富": "西虹市首富",
}


class CoreService:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.cfg: dict = {}
        self.mi: xiaomi.XiaomiClient | None = None
        self.bili = bilibili.BilibiliClient()
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

        # 状态（供 Web UI 展示）
        self.state = "stopped"          # stopped / waiting_config / logging_in / running / error
        self.state_detail = ""
        self.last_question = ""
        self.last_action = ""
        self.last_question_ts = 0

        self._last_ts = 0               # 已处理语音记录的时间戳
        self._seen_ids: set[str] = set()  # 已处理记录的 requestId（去重）
        self._tv_cache: dict | None = None
        self._tv_cache_ts = 0.0
        self._tv_offline_since = 0.0    # 电视离线起始时间（0 = 在线/未检测）
        self._ctx: dict | None = None   # 当前播放上下文（换源/换集/续播用）
        self._pos_task: asyncio.Task | None = None  # 播放进度跟踪任务

    # ---------- 生命周期 ----------

    async def start(self, cfg: dict) -> None:
        await self.stop()
        self.cfg = cfg
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="xiaotv-core")

    async def stop(self) -> None:
        self._cancel_position_tracker()
        if self._task and not self._task.done():
            self._stop_event.set()
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._task = None
        if self.mi:
            await self.mi.close()
            self.mi = None
        self.state = "stopped"
        self.state_detail = ""

    # ---------- 主循环 ----------

    async def _run(self) -> None:
        cfg = self.cfg
        if not (cfg.get("mi_user") and cfg.get("mi_pass")):
            self.state = "waiting_config"
            self.state_detail = "请先在配置页填写小米账号"
            log.warning("小米账号未配置，核心服务未启动")
            return
        if not cfg.get("mi_did"):
            self.state = "waiting_config"
            self.state_detail = "请先选择音箱设备"
            log.warning("未选择音箱设备，核心服务未启动")
            return

        self.mi = xiaomi.XiaomiClient(self.data_dir)
        self.state = "logging_in"

        # 登录重试（指数退避，上限 10 分钟；触发安全验证时固定 3 分钟一次）
        backoff = 10
        while not self._stop_event.is_set():
            try:
                result = await self.mi.login(cfg["mi_user"], cfg["mi_pass"])
                if result.ok:
                    break
                if result.need_verify:
                    # 验证链接是一次性 context，每次登录尝试都会作废旧链接。
                    # 放慢重试节奏（3 分钟），给用户留出完成验证的时间，
                    # 否则链接几秒就失效，永远无法完成验证。
                    self.state_detail = f"需要安全验证：{result.verify_url}"
                    log.warning(
                        "小米要求安全验证，请在 10 分钟内打开链接完成验证（验证后自动恢复）: %s",
                        result.verify_url,
                    )
                    wait = 600
                else:
                    self.state_detail = f"小米登录失败：{result.error}，{backoff} 秒后重试"
                    wait = backoff
                    backoff = min(backoff * 2, 600)
            except Exception:  # noqa: BLE001
                log.exception("登录异常")
                self.state_detail = "登录异常，稍后重试"
                wait = backoff
                backoff = min(backoff * 2, 600)
            self.state = "error"
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
        if self._stop_event.is_set():
            return

        self.state = "running"
        self.state_detail = "语音监听中"
        log.info("XiaoTV 核心服务已启动，开始监听音箱指令")

        # 确定音箱型号（云端对话记录接口需要 hardware 参数）
        try:
            did = cfg["mi_did"]
            for d in await self.mi.devices():
                if d["deviceID"] == did:
                    self.mi.hardware = d["hardware"]
                    self.mi.miot_did = d["miotDID"]
                    log.info("音箱: %s (%s) miotDID=%s", d["name"], d["hardware"], d["miotDID"])
                    break
        except Exception:  # noqa: BLE001
            log.warning("获取音箱型号失败，云端对话记录可能不可用")

        # 预登录 xiaomiio（MIoT TTS/文本指令通道，新固件必需），失败不影响主流程
        try:
            r2 = await self.mi.login(cfg["mi_user"], cfg["mi_pass"], sid="xiaomiio")
            if r2.ok:
                log.info("xiaomiio(MIoT) 登录成功")
            else:
                log.warning("xiaomiio(MIoT) 登录失败: %s %s", r2.error, r2.verify_url)
        except Exception:  # noqa: BLE001
            log.warning("xiaomiio(MIoT) 登录异常")

        self._last_ts = int(time.time() * 1000)  # 不处理启动前的历史记录
        interval = max(int(cfg.get("poll_interval") or 3), 2)
        skip_offline = bool(int(cfg.get("tv_offline_skip", 1) or 0))
        offline_interval = max(int(cfg.get("tv_offline_interval") or 15), 5)

        while not self._stop_event.is_set():
            wait = interval
            try:
                if skip_offline and not await self._tv_online():
                    # 电视没开机/不在线：跳过小米云端轮询，避免长时间请求小米接口
                    if not self._tv_offline_since:
                        self._tv_offline_since = time.time()
                        log.info("电视不在线，暂停查询小爱对话记录（每 %d 秒本地探测一次）",
                                 offline_interval)
                    self.state = "running"
                    self.state_detail = "电视不在线，已暂停查询（电视开机后自动恢复）"
                    wait = offline_interval
                else:
                    if self._tv_offline_since:
                        # 恢复在线：离线期间积压的历史指令不再补执行
                        mins = int((time.time() - self._tv_offline_since) / 60)
                        log.info("电视恢复在线（离线约 %d 分钟），忽略离线期间的指令，继续监听", mins)
                        self._last_ts = int(time.time() * 1000)
                        self._tv_offline_since = 0
                        self.state_detail = "语音监听中"
                    await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("轮询异常: %s", e)
                self.state = "error"
                self.state_detail = f"轮询异常: {e}"
                # 登录态过期 → 自动重登（带冷却，避免高频打登录接口触发风控）
                if self.mi and not self.mi.logged_in:
                    log.info("尝试重新登录小米账号")
                    await self.mi.auto_relogin(cfg["mi_user"], cfg["mi_pass"])
                await asyncio.sleep(5)
                if self.state == "error":
                    self.state = "running"
                    self.state_detail = "语音监听中"
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def _poll_once(self) -> None:
        assert self.mi is not None
        did = self.cfg["mi_did"]
        records = await self.mi.latest_ask(did, self.mi.hardware)
        new = []
        for r in records:
            rid = r.get("request_id") or ""
            if rid and rid in self._seen_ids:
                continue                      # 已处理过（同 requestId）
            if r["timestamp_ms"] < self._last_ts:
                continue                      # 比已处理的旧
            if r["timestamp_ms"] == self._last_ts and not rid:
                continue                      # 同时间戳且无 id 可判重，跳过
            new.append(r)
        if not new:
            return
        new.sort(key=lambda r: r["timestamp_ms"])
        self._last_ts = max(r["timestamp_ms"] for r in new)
        for r in new:
            if r.get("request_id"):
                self._seen_ids.add(r["request_id"])
        if len(self._seen_ids) > 200:
            self._seen_ids = set(list(self._seen_ids)[-100:])
        for rec in new:
            await self._handle_question(rec["question"], rec.get("answer", ""))

    # ---------- 指令处理 ----------

    # 小爱的兜底拒绝话术（命中这些时掐断音箱播报）
    _REFUSAL_KEYWORDS = ("暂不支持", "还在学习", "还在努力学习", "无法回答",
                         "不知道", "没听清", "听不懂", "不会")

    async def _handle_question(self, question: str, answer: str = "") -> None:
        cmd = commands.parse(question)
        if not cmd:
            return
        self.last_question = question
        self.last_question_ts = int(time.time() * 1000)
        log.info("识别到指令: %s → %s(%s)", question, cmd.action, cmd.keyword)

        did = self.cfg["mi_did"]
        # 打断小爱的兜底回答（「抱歉，暂不支持该功能」等）
        if any(k in answer for k in self._REFUSAL_KEYWORDS):
            log.info("检测到兜底回答，掐断音箱播报")
            await self.mi.stop_speaker_playback(did)
        try:
            if cmd.action == commands.ACT_STOP:
                self.last_action = "停止投屏"
                self._ctx = None
                self._cancel_position_tracker()
                await self._stop_cast()
                await self._tts("好的，已停止投屏")
            elif cmd.action == commands.ACT_SWITCH:
                await self._switch_source()
            elif cmd.action == commands.ACT_RESUME:
                await self._resume()
            elif cmd.action == commands.ACT_EPISODE:
                await self._cast_moontv(cmd.keyword, "电视剧", cmd.episode)
            elif cmd.action == commands.ACT_EPISODE_ONLY:
                await self._jump_episode(cmd.episode)
            elif cmd.action == commands.ACT_NEXT_EP:
                await self._shift_episode(1)
            elif cmd.action == commands.ACT_PREV_EP:
                await self._shift_episode(-1)
            elif cmd.action == commands.ACT_BILIBILI:
                await self._cast_bilibili(cmd.keyword)
            elif cmd.action in (commands.ACT_MOVIE, commands.ACT_SERIES):
                kind = "电影" if cmd.action == commands.ACT_MOVIE else "电视剧"
                await self._cast_moontv(cmd.keyword, kind)
        except Exception as e:  # noqa: BLE001
            log.exception("指令执行失败")
            self.last_action = f"失败: {e}"
            await self._tts(f"出错了：{e}")

    async def _tts(self, text: str) -> None:
        if self.mi:
            await self.mi.tts(self.cfg["mi_did"], text)

    # ---------- 投屏 ----------

    def _media_base(self) -> str:
        ip = self.cfg.get("lan_ip") or detect_lan_ip()
        port = int(self.cfg.get("port") or 23744)
        return f"http://{ip}:{port}"

    async def _tv_online(self) -> bool:
        """投屏电视是否在线（纯局域网探测，不消耗小米云端接口）。

        - 固定电视：短超时拉取其 description URL
        - 自动模式：先探测缓存的电视，不在线则做一次短 SSDP 发现
        """
        loc = self.cfg.get("tv_location")
        if loc:
            return await dlna.is_online(loc)
        if self._tv_cache and await dlna.is_online(self._tv_cache["location"]):
            return True
        devices = await dlna.discover(timeout=2, with_names=False)
        if not devices:
            self._tv_cache = None
            return False
        self._tv_cache = devices[0]
        self._tv_cache_ts = time.time()
        return True

    async def _resolve_tv(self) -> dict:
        if self.cfg.get("tv_location"):
            return {
                "location": self.cfg["tv_location"],
                "name": self.cfg.get("tv_name") or self.cfg["tv_location"],
            }
        now = time.time()
        if self._tv_cache and now - self._tv_cache_ts < 600:
            return self._tv_cache
        devices = await dlna.discover(timeout=6)
        if not devices:
            raise RuntimeError("局域网内没有发现可投屏的电视（DLNA 渲染器）")
        self._tv_cache = devices[0]
        self._tv_cache_ts = now
        log.info("自动选择第一台电视: %s", self._tv_cache.get("name"))
        return self._tv_cache

    async def _cast(self, media_url: str, title: str, mime: str) -> str:
        tv = await self._resolve_tv()
        try:
            return await dlna.cast(tv["location"], media_url, title, mime)
        except Exception:  # noqa: BLE001
            if self.cfg.get("tv_location"):
                raise
            # 自动模式：缓存可能失效，重新发现再试一次
            log.info("投屏失败，重新发现电视后重试")
            self._tv_cache = None
            tv = await self._resolve_tv()
            return await dlna.cast(tv["location"], media_url, title, mime)

    async def _stop_cast(self) -> None:
        tv = await self._resolve_tv()
        await dlna.stop(tv["location"])

    async def _cast_bilibili(self, keyword: str) -> None:
        await self._tts(f"好的，正在B站搜索{keyword}")
        self.last_action = f"B站搜索: {keyword}"
        self._ctx = None
        self._cancel_position_tracker()
        results = await self.bili.search(keyword, limit=10)
        if not results:
            raise RuntimeError(f"B站没有搜到「{keyword}」相关视频")
        first = results[0]
        # 展开为播放列表：合集/分P 用全集，单集视频用搜索结果列表
        try:
            kind, items = await self.bili.get_playlist(first["bvid"], results)
        except Exception as e:  # noqa: BLE001
            log.warning("展开播放列表失败（%s），退化为单集", e)
            kind, items = "single", [{"bvid": first["bvid"], "cid": 0, "title": first["title"]}]
        self._ctx = {
            "type": "bilibili",
            "kind": kind,
            "query": keyword,
            "items": items,
            "index": -1,
        }
        if not await self._cast_bili_next():
            self._ctx = None
            raise RuntimeError("B站视频解析全部失败")
        if kind in ("season", "pages") and len(items) > 1:
            await self._tts(f"共{len(items)}集，看完会自动连播，也可以说下一集")

    async def _cast_bili_next(self, delta: int = 1) -> bool:
        """投放 B站播放列表中当前位置 +delta 的条目，失败自动顺延。返回是否成功。"""
        ctx = self._ctx
        if not ctx or ctx["type"] != "bilibili":
            return False
        items = ctx["items"]
        n = len(items)
        start = ctx["index"]
        for i in range(1, n + 1):
            idx = start + i * delta
            if idx < 0 or idx >= n:
                return False
            item = items[idx]
            try:
                url, page_title = await self.bili.resolve(item["bvid"], item.get("cid") or 0)
            except Exception as e:  # noqa: BLE001
                log.warning("解析 %s 失败: %s，顺延", item["bvid"], e)
                continue
            title = item["title"] or page_title or item["bvid"]
            media = proxy._proxy_url(self._media_base() + "/", url)
            try:
                name = await self._cast(media, title, dlna.MIME_MP4)
            except Exception as e:  # noqa: BLE001
                log.warning("投屏 %s 失败: %s，顺延", item["bvid"], e)
                continue
            ctx["index"] = idx
            ctx["cast_ts"] = time.time()
            ep = f"（第{idx + 1}/{n}集）" if n > 1 else ""
            self.last_action = f"已投屏B站《{title}》到 {name}{ep}"
            await self._tts(f"正在播放{title}{ep}")
            self._start_position_tracker()
            return True
        return False

    # ---------- 播放状态持久化（断点续播） ----------

    @property
    def _state_path(self) -> str:
        import os

        return os.path.join(self.data_dir, "play_state.json")

    def _save_play_state(self) -> None:
        ctx = self._ctx
        if not ctx or ctx["type"] != "moontv" or ctx["index"] < 0:
            return
        import json

        c = ctx["candidates"][ctx["index"]]
        state = {
            "type": "moontv",
            "kind": ctx["kind"],
            "query": ctx["query"],
            "title": c["title"],
            "source_name": c["source_name"],
            "source_index": ctx["index"],
            "episode_index": ctx["episode_index"],
            "episode_count": c["episode_count"],
            "episodes": c.get("episodes") or [],
            "position": ctx.get("position", 0),
            "updated": int(time.time()),
        }
        try:
            with open(self._state_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            log.exception("保存播放状态失败")

    def _load_play_state(self) -> dict | None:
        import json
        import os

        if not os.path.isfile(self._state_path):
            return None
        try:
            with open(self._state_path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return None

    # ---------- 播放进度跟踪 + 自动连播 ----------

    def _cancel_position_tracker(self) -> None:
        task = self._pos_task
        self._pos_task = None
        if task and not task.done():
            task.cancel()

    def _start_position_tracker(self) -> None:
        self._cancel_position_tracker()
        self._pos_task = asyncio.create_task(self._watch_playback())

    async def _watch_playback(self) -> None:
        """播放监视器（每 10 秒）：
        - MoonTV：记录播放进度（断点续播）
        - 检测播完 → 自动连播下一条（B站列表 / 电视剧下一集）
        """
        last_pos = 0
        had_progress = False
        try:
            while True:
                await asyncio.sleep(10)
                ctx = self._ctx
                if not ctx:
                    return
                # 投放后 25 秒宽限期（电视起播较慢）
                if time.time() - ctx.get("cast_ts", 0) < 25:
                    continue
                try:
                    tv = await self._resolve_tv()
                    state = await dlna.get_transport_state(tv["location"])
                    pos, dur = await dlna.get_position(tv["location"])
                except Exception:  # noqa: BLE001
                    continue

                if ctx["type"] == "moontv" and pos > 0:
                    ctx["position"] = pos
                    self._save_play_state()

                # 播完判定
                ended = False
                if dur > 0 and pos >= dur - 5:
                    ended = True
                elif state in ("STOPPED", "NO_MEDIA_PRESENT") and had_progress and pos <= last_pos:
                    ended = True
                had_progress = had_progress or pos > 0
                last_pos = pos
                if not ended:
                    continue

                log.info("检测到播完（state=%s pos=%s/%s），自动连播", state, pos, dur)
                had_progress = False
                last_pos = 0
                if ctx["type"] == "bilibili":
                    if ctx["index"] + 1 < len(ctx["items"]):
                        await self._cast_bili_next(1)
                    else:
                        await self._tts("播放列表已全部播完")
                        return
                elif ctx["type"] == "moontv":
                    c = ctx["candidates"][ctx["index"]]
                    if ctx["episode_index"] + 1 < c["episode_count"]:
                        await self._jump_episode(ctx["episode_index"] + 2)
                    else:
                        await self._tts("已经是最后一集了")
                        return
        except asyncio.CancelledError:
            pass

    # ---------- MoonTV 投屏 ----------

    async def _cast_moontv(self, keyword: str, kind: str, episode: int = 0) -> None:
        if not self.cfg.get("moontv_url"):
            await self._tts("还没有配置MoonTV地址，请先在网页上配置")
            raise RuntimeError("MoonTV 未配置")
        ep_text = f"第{episode}集" if episode > 0 else ""
        await self._tts(f"好的，正在搜索{kind}{keyword}{ep_text}")
        self.last_action = f"MoonTV 搜索{kind}: {keyword}{ep_text}"
        client = moontv.MoonTVClient(
            self.cfg["moontv_url"],
            self.cfg.get("moontv_user") or "",
            self.cfg.get("moontv_pass") or "",
        )
        try:
            try:
                ranked = await client.search_ranked(keyword)
            except RuntimeError:
                # 语音识别同音字纠正后重试
                fixed = ASR_CORRECTIONS.get(keyword)
                if not fixed:
                    raise
                log.info("关键词「%s」无结果，按同音纠正为「%s」重试", keyword, fixed)
                ranked = await client.search_ranked(fixed)
                keyword = fixed
        finally:
            await client.close()

        self._ctx = {
            "type": "moontv",
            "kind": kind,
            "query": keyword,
            "candidates": ranked,
            "index": -1,
            "episode_index": 0,
            "position": 0,
        }
        if episode > 0:
            max_ep = max((c["episode_count"] for c in ranked), default=0)
            if episode > max_ep:
                await self._tts(f"{keyword}只有{max_ep}集，没有第{episode}集，为你播放第{max_ep}集")
                episode = max_ep
            self._ctx["episode_index"] = episode - 1
        if not await self._cast_candidate():  # 从延迟最低的源开始
            self._ctx = None
            raise RuntimeError("所有播放源均投屏失败")

    async def _cast_candidate(self) -> bool:
        """从当前位置按顺序尝试投放候选源（自动跳过失败的），成功返回 True。"""
        ctx = self._ctx
        if not ctx or ctx["type"] != "moontv":
            return False
        cands = ctx["candidates"]
        n = len(cands)
        start = ctx["index"]
        for i in range(1, n + 1):
            idx = (start + i) % n
            c = cands[idx]
            # 按当前集数取地址（换源不换集）
            episodes = c.get("episodes") or [c["url"]]
            ep_idx = min(ctx["episode_index"], len(episodes) - 1)
            url = episodes[ep_idx]
            lat = f"，延迟{c['latency']:.1f}秒" if c["latency"] is not None else ""
            log.info("尝试源 %d/%d [%s]%s %s 第%d集",
                     idx + 1, n, c["source_name"], lat, c["title"], ep_idx + 1)
            media = proxy._proxy_url(self._media_base() + "/", url)
            try:
                name = await self._cast(media, c["title"], dlna.MIME_HLS)
            except Exception as e:  # noqa: BLE001
                log.warning("源 %d 投屏失败: %s，尝试下一个", idx + 1, e)
                continue
            ctx["index"] = idx
            ctx["episode_index"] = ep_idx
            ctx["position"] = 0
            ctx["cast_ts"] = time.time()
            self._save_play_state()
            self._start_position_tracker()
            ep = f"第{ep_idx + 1}集，" if c["episode_count"] > 1 else ""
            self.last_action = (
                f"已投屏《{c['title']}》{ep}到 {name}"
                f"（源 {idx + 1}/{n}: {c['source_name']}{lat}）"
            )
            await self._tts(
                f"正在播放{c['title']}{ep}来源{c['source_name']}"
                f"，第{idx + 1}个播放源"
            )
            return True
        return False

    # ---------- 换源 / 换集 / 续播 ----------

    async def _switch_source(self) -> None:
        """「更改播放源」：循环切换到下一个候选源。"""
        ctx = self._ctx
        if not ctx or ctx["type"] != "moontv" or not ctx["candidates"]:
            self.last_action = "切换播放源：当前没有可切换的源"
            await self._tts("当前没有可切换的播放源，请先搜索电影或电视剧")
            return
        n = len(ctx["candidates"])
        if n < 2:
            await self._tts("只有一个播放源，无法切换")
            return
        self.last_action = "切换播放源"
        cur = ctx["index"]
        ok = await self._cast_candidate()
        if not ok:
            ctx["index"] = cur
            self.last_action = "切换播放源失败：所有源均不可用"
            await self._tts("所有播放源都不可用，请稍后再试")

    async def _jump_episode(self, episode: int) -> None:
        """「第五集」：当前内容跳到指定集（支持电视剧与B站播放列表）。"""
        ctx = self._ctx
        if not ctx or ctx["index"] < 0:
            await self._tts("当前没有在播的内容，请先说出片名和集数")
            return
        if ctx["type"] == "bilibili":
            n = len(ctx["items"])
            if episode > n:
                await self._tts(f"一共只有{n}集，没有第{episode}集")
                return
            if episode == ctx["index"] + 1:
                await self._tts(f"已经在播第{episode}集了")
                return
            ctx["index"] = episode - 2  # _cast_bili_next 会 +1
            await self._cast_bili_next(1)
            return
        c = ctx["candidates"][ctx["index"]]
        total = c["episode_count"]
        if episode > total:
            await self._tts(f"《{c['title']}》只有{total}集，没有第{episode}集")
            return
        if episode == ctx["episode_index"] + 1:
            await self._tts(f"已经在播第{episode}集了")
            return
        ctx["episode_index"] = episode - 1
        # 从当前源重新投指定集
        episodes = c.get("episodes") or [c["url"]]
        url = episodes[min(ctx["episode_index"], len(episodes) - 1)]
        media = proxy._proxy_url(self._media_base() + "/", url)
        name = await self._cast(media, c["title"], dlna.MIME_HLS)
        ctx["position"] = 0
        ctx["cast_ts"] = time.time()
        self._save_play_state()
        self._start_position_tracker()
        self.last_action = f"已投屏《{c['title']}》第{episode}集到 {name}"
        await self._tts(f"好的，正在播放{c['title']}第{episode}集")

    async def _shift_episode(self, delta: int) -> None:
        """「下一集/上一集」（支持电视剧与B站播放列表）。"""
        ctx = self._ctx
        if not ctx or ctx["index"] < 0:
            await self._tts("当前没有在播的内容")
            return
        if ctx["type"] == "bilibili":
            n = len(ctx["items"])
            target = ctx["index"] + delta
            if target < 0:
                await self._tts("已经是第一集了")
                return
            if target >= n:
                await self._tts("已经是最后一集了")
                return
            await self._cast_bili_next(delta)
            return
        c = ctx["candidates"][ctx["index"]]
        target = ctx["episode_index"] + 1 + delta  # 1-based
        if target < 1:
            await self._tts("已经是第一集了")
            return
        if target > c["episode_count"]:
            await self._tts("已经是最后一集了")
            return
        await self._jump_episode(target)

    async def _resume(self) -> None:
        """「继续播放」：续播上次的内容（尽量从断点 Seek）。"""
        state = self._load_play_state()
        if not state or not state.get("episodes"):
            await self._tts("没有上次播放的记录")
            return
        self.last_action = "继续播放上次的内容"
        ep_idx = min(state["episode_index"], len(state["episodes"]) - 1)
        url = state["episodes"][ep_idx]
        title = state["title"]
        position = int(state.get("position") or 0)
        ep = f"第{ep_idx + 1}集，" if state.get("episode_count", 0) > 1 else ""

        # 恢复上下文（换源/换集可继续用）
        self._ctx = {
            "type": "moontv",
            "kind": state["kind"],
            "query": state["query"],
            "candidates": [{
                "title": title,
                "url": url,
                "episodes": state["episodes"],
                "source_name": state["source_name"],
                "year": "",
                "episode_count": state["episode_count"],
                "total_results": 1,
                "latency": None,
            }],
            "index": 0,
            "episode_index": ep_idx,
            "position": position,
        }

        async def _cast_url(u: str) -> str:
            media = proxy._proxy_url(self._media_base() + "/", u)
            return await self._cast(media, title, dlna.MIME_HLS)

        try:
            name = await _cast_url(url)
        except Exception as e:  # noqa: BLE001
            # 直链可能已过期：按片名+源重新搜索同一集
            log.info("续播直链失效（%s），重新搜索 %s", e, state["query"])
            client = moontv.MoonTVClient(
                self.cfg["moontv_url"],
                self.cfg.get("moontv_user") or "",
                self.cfg.get("moontv_pass") or "",
            )
            try:
                ranked = await client.search_ranked(state["query"])
            finally:
                await client.close()
            picked = next(
                (r for r in ranked if r["source_name"] == state["source_name"]),
                ranked[0],
            )
            self._ctx["candidates"] = ranked
            episodes = picked.get("episodes") or [picked["url"]]
            ep_idx = min(ep_idx, len(episodes) - 1)
            self._ctx["episode_index"] = ep_idx
            url = episodes[ep_idx]
            name = await _cast_url(url)

        # 断点 Seek（>30 秒才值得跳，失败不阻断）
        seek_note = ""
        if position > 30:
            await asyncio.sleep(10)  # 等电视起播
            try:
                tv = await self._resolve_tv()
                await dlna.seek(tv["location"], position)
                seek_note = f"，从{position // 60}分钟处继续"
            except Exception as e:  # noqa: BLE001
                log.info("断点 Seek 失败（电视可能不支持）: %s", e)
                position = 0
        self._ctx["position"] = position
        self._ctx["cast_ts"] = time.time()
        self._save_play_state()
        self._start_position_tracker()
        self.last_action = f"已续播《{title}》{ep}到 {name}{seek_note}"
        await self._tts(f"继续播放{title}{ep}{seek_note}")

    # ---------- 状态 ----------

    def status(self) -> dict:
        playing = None
        ctx = self._ctx
        if ctx and ctx["type"] == "moontv" and ctx["index"] >= 0:
            c = ctx["candidates"][ctx["index"]]
            playing = {
                "title": c["title"],
                "source": c["source_name"],
                "index": ctx["index"] + 1,
                "total": len(ctx["candidates"]),
                "latency": c["latency"],
                "episode": ctx["episode_index"] + 1,
                "episode_count": c["episode_count"],
                "position": ctx.get("position", 0),
            }
        elif ctx and ctx["type"] == "bilibili" and ctx["index"] >= 0:
            item = ctx["items"][ctx["index"]]
            playing = {
                "title": item["title"],
                "source": "B站",
                "index": ctx["index"] + 1,
                "total": len(ctx["items"]),
                "latency": None,
                "episode": ctx["index"] + 1,
                "episode_count": len(ctx["items"]),
                "position": 0,
            }
        return {
            "state": self.state,
            "detail": self.state_detail,
            "last_question": self.last_question,
            "last_question_ts": self.last_question_ts,
            "last_action": self.last_action,
            "tv": (self._tv_cache or {}).get("name", ""),
            "playing": playing,
        }
