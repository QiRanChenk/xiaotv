"""FastAPI 主程序：Web 配置页 + 控制 API + 媒体代理。"""
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import commands, dlna, logutil, moontv, proxy, xiaomi
from .config import detect_lan_ip, load_config, save_config
from .core import CoreService

log = logging.getLogger(__name__)

DATA_DIR = os.environ.get("DATA_DIR", "/data")
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    logutil.setup_logging()
    os.makedirs(DATA_DIR, exist_ok=True)
    app.state.proxy_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=15)
    )
    app.state.mi_scratch = xiaomi.XiaomiClient(DATA_DIR)  # 供网页登录测试复用（保持 deviceId）
    app.state.core = CoreService(DATA_DIR)
    cfg = load_config(DATA_DIR)
    app.state.config = cfg
    await app.state.core.start(cfg)
    log.info("XiaoTV 已启动，Web 端口 %s", cfg.get("port"))
    yield
    await app.state.core.stop()
    await app.state.core.bili.close()
    await app.state.mi_scratch.close()
    await app.state.proxy_session.close()


app = FastAPI(title="XiaoTV", lifespan=lifespan)
app.include_router(proxy.router)


# ---------- 请求模型 ----------

class ConfigIn(BaseModel):
    mi_user: str = ""
    mi_pass: str = ""
    mi_did: str = ""
    moontv_url: str = ""
    moontv_user: str = ""
    moontv_pass: str = ""
    tv_location: str = ""
    tv_name: str = ""
    lan_ip: str = ""
    poll_interval: int = 3
    tv_offline_skip: int = 1
    tv_offline_interval: int = 15


class MiDevicesIn(BaseModel):
    mi_user: str = ""
    mi_pass: str = ""


class MoonTVTestIn(BaseModel):
    url: str
    username: str = ""
    password: str = ""
    query: str = ""


class TvStopIn(BaseModel):
    location: str


class ParseIn(BaseModel):
    text: str


class AskIn(BaseModel):
    text: str


# ---------- API ----------

@app.get("/api/config")
async def get_config():
    cfg = dict(app.state.config)
    cfg["detected_lan_ip"] = detect_lan_ip()
    return cfg


@app.post("/api/config")
async def post_config(cfg: ConfigIn):
    data = cfg.model_dump()
    save_config(DATA_DIR, data)
    app.state.config = load_config(DATA_DIR)
    await app.state.core.start(app.state.config)
    return {"ok": True}


@app.get("/api/status")
async def get_status():
    return app.state.core.status()


@app.get("/api/logs")
async def get_logs(limit: int = 200):
    return {"logs": logutil.get_logs(limit)}


@app.post("/api/mi/devices")
async def mi_devices(body: MiDevicesIn):
    user = body.mi_user or app.state.config.get("mi_user", "")
    password = body.mi_pass or app.state.config.get("mi_pass", "")
    if not (user and password):
        return {"ok": False, "error": "请填写小米账号和密码"}
    client = app.state.mi_scratch
    try:
        result = await client.login(user, password)
        if not result.ok:
            resp = {"ok": False, "error": result.error}
            if result.need_verify:
                resp["need_verify"] = True
                resp["verify_url"] = result.verify_url
            return resp
        devices = await client.devices()
        return {"ok": True, "devices": devices}
    except Exception as e:  # noqa: BLE001
        log.exception("获取设备列表失败")
        return {"ok": False, "error": str(e)}


@app.post("/api/moontv/test")
async def moontv_test(body: MoonTVTestIn):
    if not body.url:
        return {"ok": False, "error": "请填写 MoonTV 地址"}
    client = moontv.MoonTVClient(body.url, body.username, body.password)
    try:
        if not await client.login():
            return {"ok": False, "error": "登录失败，请检查密码/用户名"}
        result: dict = {"ok": True, "login": True}
        if body.query:
            results = await client.search(body.query)
            result["search_count"] = len(results)
            result["first"] = results[0].get("title") if results else ""
        return result
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    finally:
        await client.close()


@app.post("/api/tv/scan")
async def tv_scan():
    try:
        devices = await dlna.discover(timeout=6, with_names=True)
        return {"ok": True, "devices": devices}
    except Exception as e:  # noqa: BLE001
        log.exception("DLNA 扫描失败")
        return {"ok": False, "error": str(e)}


@app.post("/api/tv/stop")
async def tv_stop(body: TvStopIn):
    try:
        await dlna.stop(body.location)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


@app.post("/api/parse")
async def parse_test(body: ParseIn):
    cmd = commands.parse(body.text)
    if cmd:
        return {"matched": True, "action": cmd.action, "keyword": cmd.keyword}
    return {"matched": False}


@app.post("/api/ask")
async def ask_simulate(body: AskIn):
    """模拟一条语音指令，走完整链路（调试/演示用）。"""
    core: CoreService = app.state.core
    await core._handle_question(body.text)
    return {
        "ok": True,
        "last_question": core.last_question,
        "last_action": core.last_action,
    }


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/", StaticFiles(directory=STATIC_DIR), name="static")


def main():
    import uvicorn

    cfg = load_config(DATA_DIR)
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(cfg.get("port") or 23744),
        log_level="info",
    )


if __name__ == "__main__":
    main()
