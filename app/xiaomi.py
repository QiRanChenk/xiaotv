"""小米账号 / 音箱交互（基于 miservice-fork，与 xiaomusic 同方案）。

登录流程在 miservice 基础上自实现，额外支持：
- 风控身份验证（notificationUrl）：把验证链接交给用户，验证后重试
- 图片验证码（captchaUrl）：返回链接提示用户
- 结构化错误信息（密码错误 / 风控等）
"""
import asyncio
import hashlib
import json
import logging
import os
import time

import aiohttp
from miservice import MiAccount, MiNAService
from miservice.miaccount import get_random

log = logging.getLogger(__name__)

MI_SID = "micoapi"

# 常见错误码 → 友好提示
_ERR_MAP = {
    70016: "用户名或密码错误",
    70017: "用户名或密码错误",
    87001: "需要输入图片验证码，请打开返回的链接完成验证后重试",
}


class LoginResult:
    def __init__(self, ok=False, error="", need_verify=False, verify_url=""):
        self.ok = ok
        self.error = error
        self.need_verify = need_verify
        self.verify_url = verify_url

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "error": self.error,
            "need_verify": self.need_verify,
            "verify_url": self.verify_url,
        }


class XiaomiClient:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.session: aiohttp.ClientSession | None = None
        self.account: MiAccount | None = None
        self.mina: MiNAService | None = None
        self.logged_in = False
        self._lock = asyncio.Lock()
        self._cred: tuple[str, str] | None = None  # 当前会话对应的账号
        self._ask_mode = "ubus"  # 对话记录获取方式：ubus / cloud
        self.hardware = ""       # 当前音箱型号（云端接口需要）
        self.miot_did = ""       # 当前音箱的 MIoT DID
        self._alt: dict[str, tuple] = {}  # sid → (session, account)，非 micoapi 的独立会话
        self._next_auto_login = 0.0  # 自动重登冷却截止时间（time.monotonic）

    @property
    def token_path(self) -> str:
        return os.path.join(self.data_dir, "mi_token.json")

    def _save_token(self, account: MiAccount) -> None:
        """合并式保存 token：多 sid 各自登录时互不覆盖。"""
        data: dict = {}
        try:
            with open(self.token_path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            pass
        data.update(account.token)
        try:
            with open(self.token_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:  # noqa: BLE001
            log.exception("保存 token 失败")

    def _patch_mi_request_for(self, account: MiAccount, sid: str) -> None:
        """替换 mi_request：401 重登走我们自己的风控友好流程（不删 token）。"""
        orig_mi_request = account.mi_request
        client = self

        async def _patched(sid_, url, data, headers, relogin=True):
            try:
                return await orig_mi_request(sid_, url, data, headers, relogin=False)
            except Exception:
                if not relogin or client._cred is None:
                    raise
                log.info("请求鉴权失效，走自定义流程重新登录 sid=%s", sid)
                if not await client.auto_relogin(client._cred[0], client._cred[1], sid=sid):
                    raise RuntimeError("重新登录失败或冷却中（详见上一条日志）")
                # 重新登录后 account 可能已重建，用新 account 重发（不再重登）
                new_account = client.account if sid == MI_SID else client._alt[sid][1]
                return await new_account.mi_request(sid_, url, data, headers, relogin=False)

        account.mi_request = _patched

    async def _new_session(self, user: str, password: str) -> None:
        """（调用方需持有锁）按账号重建会话；同账号重试时复用以保持 deviceId/cookie。"""
        if self._cred == (user, password) and self.session and not self.session.closed:
            return
        try:
            if self.session and not self.session.closed:
                await self.session.close()
        except Exception:  # noqa: BLE001
            pass
        self.session = aiohttp.ClientSession()
        self.account = MiAccount(self.session, user, password, self.token_path)
        self._patch_mi_request_for(self.account, MI_SID)
        self.mina = MiNAService(self.account)
        self._cred = (user, password)

    async def _alt_account(self, user: str, password: str, sid: str) -> MiAccount:
        """非 micoapi 的 sid 使用独立干净会话。

        同一会话登录过 micoapi 后再换 sid，小米会返回缺 nonce/ssecurity 的
        “紧凑响应”而无法换取 serviceToken；全新会话则返回完整响应。
        每次登录重建会话（登录后 cookie jar 即“脏”）。
        """
        old = self._alt.pop(sid, None)
        if old:
            try:
                await old[0].close()
            except Exception:  # noqa: BLE001
                pass
        session = aiohttp.ClientSession()
        account = MiAccount(session, user, password, self.token_path)
        self._patch_mi_request_for(account, sid)
        self._alt[sid] = (session, account)
        return account

    async def login(self, user: str, password: str, sid: str = MI_SID) -> LoginResult:
        """完整登录流程。同账号重复调用会复用会话（验证后重试成功率更高）。

        每个 sid 独立会话、独立换取 serviceToken，合并存入同一 token 文件。
        """
        async with self._lock:
            if sid == MI_SID:
                await self._new_session(user, password)
                account = self.account
            else:
                account = await self._alt_account(user, password, sid)
            assert account is not None
            if not account.token:
                account.token = {"deviceId": get_random(16).upper()}
                # 立即落盘：风控验证与 deviceId 绑定，若重启后换了新 deviceId，
                # 用户刚完成的验证就作废了（会一直循环要求验证）
                self._save_token(account)
            try:
                resp = {}
                for attempt in range(3):
                    # 第一步：serviceLogin 拿 qs/_sign（已有 passToken 时可能直接成功）
                    resp = await account._serviceLogin(
                        f"serviceLogin?sid={sid}&_json=true"
                    )
                    if resp.get("code") != 0:
                        # 第二步：账号密码认证
                        data = {
                            "_json": "true",
                            "qs": resp.get("qs", ""),
                            "sid": resp.get("sid", sid),
                            "_sign": resp.get("_sign", ""),
                            "callback": resp.get("callback", ""),
                            "user": user,
                            "hash": hashlib.md5(password.encode())
                            .hexdigest()
                            .upper(),
                        }
                        resp = await account._serviceLogin("serviceLoginAuth2", data)

                    # 图片验证码
                    captcha = resp.get("captchaUrl")
                    if captcha and captcha != "0":
                        url = (
                            "https://account.xiaomi.com" + captcha
                            if captcha.startswith("/")
                            else captcha
                        )
                        return LoginResult(
                            error="小米要求输入图片验证码，请打开链接查看验证码后重试登录",
                            need_verify=True,
                            verify_url=url,
                        )

                    # 风控身份验证（短信/邮箱/设备确认）
                    if resp.get("notificationUrl"):
                        log.info("小米要求身份验证: %s", resp["notificationUrl"])
                        return LoginResult(
                            error="小米触发了安全验证，请打开链接完成验证后点击「重试」",
                            need_verify=True,
                            verify_url=resp["notificationUrl"],
                        )

                    if resp.get("code") != 0:
                        code = resp.get("code")
                        desc = resp.get("desc") or resp.get("description") or ""
                        msg = _ERR_MAP.get(code) or desc or f"登录被拒绝（code={code}）"
                        log.error("小米登录失败: %s", resp)
                        account.token = {"deviceId": account.token["deviceId"]}
                        return LoginResult(error=msg)

                    required = ("userId", "location", "nonce", "ssecurity")
                    missing = [k for k in required if k not in resp]
                    if not missing:
                        break
                    # 小米偶发返回不完整的成功响应（常见于连续换 sid），稍后重试
                    log.warning(
                        "登录响应不完整，缺 %s（第 %d 次）: %s",
                        missing, attempt + 1,
                        {k: v for k, v in resp.items()
                         if k in ("code", "result", "desc", "description")},
                    )
                    if account.token.get("passToken"):
                        # 带着旧 passToken 请求时小米可能直接返回缺
                        # nonce/ssecurity 的“紧凑响应”；清掉它强制下一步走
                        # 完整的密码认证（serviceLoginAuth2）
                        log.info("清除旧 passToken，强制完整密码认证后重试")
                        account.token = {"deviceId": account.token["deviceId"]}
                    await asyncio.sleep(2)
                else:
                    return LoginResult(
                        error="登录响应不完整，账号可能被小米风控：请在浏览器登录 "
                              "account.xiaomi.com 完成安全验证后重试"
                    )

                # 换取 serviceToken
                account.token["userId"] = resp["userId"]
                # 已认证态下换 sid 登录时响应可能不含 passToken，缺省则保留原值
                if resp.get("passToken"):
                    account.token["passToken"] = resp["passToken"]
                service_token = await account._securityTokenService(
                    resp["location"], resp["nonce"], resp["ssecurity"]
                )
                account.token[sid] = (resp["ssecurity"], service_token)
                self._save_token(account)

            except Exception as e:  # noqa: BLE001
                log.exception("小米登录异常")
                return LoginResult(error=f"登录请求异常: {e}")

            self.logged_in = True
            log.info("小米账号登录成功: %s", user)
            return LoginResult(ok=True)

    async def ensure_login(self, user: str, password: str) -> bool:
        if self.logged_in and self.account and self.account.token:
            return True
        return (await self.login(user, password)).ok

    async def auto_relogin(self, user: str, password: str, sid: str = MI_SID) -> bool:
        """自动重登（60 秒冷却）。

        轮询故障时每轮都会触发重登，高频打小米登录接口会被风控，
        让“登录响应不完整”雪上加霜；失败后在冷却期内直接拒绝。
        """
        if time.monotonic() < self._next_auto_login:
            log.info("自动重登冷却中，跳过（60 秒一次）")
            return False
        result = await self.login(user, password, sid=sid)
        if not result.ok:
            self._next_auto_login = time.monotonic() + 60
            log.error("自动重登失败: %s（60 秒后重试）", result.error)
            return False
        return True

    async def devices(self) -> list[dict]:
        """返回音箱设备列表: [{deviceID, name, hardware, ...}]"""
        if not self.mina:
            raise RuntimeError("尚未登录")
        result = await self.mina.device_list()
        if not result:
            return []
        return [
            {
                "deviceID": d.get("deviceID", ""),
                "name": d.get("name", ""),
                "hardware": d.get("hardware", ""),
                "miotDID": d.get("miotDID", ""),
            }
            for d in result
        ]

    async def latest_ask(self, did: str, hardware: str = "") -> list[dict]:
        """轮询音箱最近对话记录。返回 [{timestamp_ms, question, answer}]

        优先走 ubus nlp_result_get（低延迟）；部分新固件音箱不支持该方法，
        自动回退到小米云端对话记录接口（与 xiaomusic 相同）。
        """
        if not self.mina:
            raise RuntimeError("尚未登录")
        try:
            messages = await self.mina.get_latest_ask(did)
            return self._normalize_ubus(messages)
        except Exception as e:  # noqa: BLE001
            if self._ask_mode != "cloud":
                log.info("ubus 对话记录不可用（%s），切换到云端对话记录接口", e)
            self._ask_mode = "cloud"
        return await self._latest_ask_cloud(did, hardware)

    @staticmethod
    def _normalize_ubus(messages: list) -> list[dict]:
        out = []
        for msg in messages or []:
            answers = (msg.get("response") or {}).get("answer") or []
            for ans in answers:
                question = ans.get("question") or ""
                if question:
                    out.append(
                        {
                            "timestamp_ms": int(msg.get("timestamp_ms") or 0),
                            "request_id": msg.get("request_id", ""),
                            "question": question,
                            "answer": ans.get("content") or "",
                        }
                    )
        return out

    async def _latest_ask_cloud(self, did: str, hardware: str) -> list[dict]:
        """云端对话记录（小米音箱 App 的「对话记录」H5 同款接口）。

        关键发现：该接口按 Cookie 中的 deviceId 关联记录，
        必须是【音箱的 deviceID】（不是登录账号的随机 deviceId）。
        """
        token = self.account.token
        cookies = {
            "userId": token["userId"],
            "serviceToken": token[MI_SID][1],
            "deviceId": did,  # 音箱 deviceID，记录按此关联
        }
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Version/4.0 Chrome/113.0.5672.136 "
                "Mobile Safari/537.36 /XiaoMi/HybridView/ micoSoundboxApp/i"
            ),
            "Referer": "https://userprofile.mina.mi.com/dialogue-note/index.html",
        }
        # 与 H5 首页加载一致：不带 timestamp 返回最新记录
        url = (
            "https://userprofile.mina.mi.com/device_profile/v2/conversation"
            f"?source=dialogu&hardware={hardware}&limit=4"
            f"&requestId=app_ios_{get_random(13).lower()}"
        )
        async with self.session.get(url, cookies=cookies, headers=headers) as r:
            status = r.status
            raw = await r.text()
        try:
            result = json.loads(raw)
        except ValueError:
            # 登录态失效时该接口常返回空 body 或 HTML 拦截页（旧代码直接
            # r.json() 抛 JSONDecodeError，掩盖了真实的鉴权问题）
            self.logged_in = False
            raise RuntimeError(
                f"云端对话记录返回非 JSON（HTTP {status}，{len(raw)} 字节），"
                "按登录态失效处理"
            )
        if result.get("code") != 0:
            msg = str(result.get("message") or "")
            if status in (401, 403) or "auth" in msg.lower():
                self.logged_in = False
                raise RuntimeError("小米登录态已过期，需要重新登录")
            raise RuntimeError(f"云端对话记录获取失败: {result}")
        data = result.get("data")
        if isinstance(data, str):
            # data 是二次编码的 JSON 字符串
            import json as _json

            try:
                data = _json.loads(data)
            except ValueError:
                data = {}
        records = (data or {}).get("records") or []
        out = []
        for rec in records:
            question = rec.get("query") or ""
            if not question:
                continue
            answer = ""
            for ans in rec.get("answers") or []:
                if ans.get("type") == "TTS":
                    answer = (ans.get("tts") or {}).get("text") or ""
                    break
            out.append(
                {
                    "timestamp_ms": int(rec.get("time") or 0),
                    "request_id": rec.get("requestId") or "",
                    "question": question,
                    "answer": answer,
                }
            )
        return out

    async def tts(self, did: str, text: str) -> None:
        """TTS 播报：MIoT 优先（新固件 ubus 假成功不出声），失败回退 ubus。"""
        if self.miot_did and "xiaomiio" in self._alt:
            try:
                code = await self.miot_action(self.miot_did, 5, 3,
                                              [{"piid": 1, "value": text}])
                if code == 0:
                    return
                log.warning("MIoT TTS code=%s，回退 ubus", code)
            except Exception:  # noqa: BLE001
                log.exception("MIoT TTS 异常，回退 ubus")
        if not self.mina:
            return
        try:
            await self.mina.text_to_speech(did, text)
        except Exception:  # noqa: BLE001
            log.exception("TTS 播报失败")

    async def stop_speaker_playback(self, did: str) -> None:
        """掐断音箱当前播报（用于打断「抱歉，暂不支持该功能」兜底回答）。"""
        stopped = False
        if self.miot_did and "xiaomiio" in self._alt:
            try:
                # Play Control 服务：siid=3 aiid=4 Stop
                code = await self.miot_action(self.miot_did, 3, 4, [])
                stopped = code == 0
                if not stopped:
                    log.warning("MIoT Stop code=%s", code)
            except Exception:  # noqa: BLE001
                log.exception("MIoT 停止播放异常")
        if not stopped and self.mina:
            try:
                await self.mina.player_stop(did)
            except Exception:  # noqa: BLE001
                pass

    async def miot_action(self, miot_did: str, siid: int, aiid: int, args: list) -> int:
        """调用 MIoT 动作（需 xiaomiio sid 已登录，使用其独立会话）。"""
        from miservice import MiIOService

        if "xiaomiio" not in self._alt:
            raise RuntimeError("xiaomiio 尚未登录")
        miio = MiIOService(self._alt["xiaomiio"][1])
        return await miio.miot_action(miot_did, (siid, aiid), args)

    async def execute_text_directive(self, text: str, silent: bool = False) -> int:
        """让音箱执行一条文本指令（如同口述）。siid=5 aiid=4。"""
        args = [{"piid": 1, "value": text}]
        if silent:
            args.append({"piid": 2, "value": True})
        return await self.miot_action(self.miot_did, 5, 4, args)

    async def close(self) -> None:
        self.logged_in = False
        self._cred = None
        for session, _ in self._alt.values():
            try:
                if not session.closed:
                    await session.close()
            except Exception:  # noqa: BLE001
                pass
        self._alt.clear()
        try:
            if self.session and not self.session.closed:
                await self.session.close()
        except Exception:  # noqa: BLE001
            pass
