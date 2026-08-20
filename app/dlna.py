"""DLNA 发现与投屏（SSDP 发现 MediaRenderer，AVTransport 投放）。"""
import asyncio
import logging
import xml.sax.saxutils as saxutils

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.search import async_search

log = logging.getLogger(__name__)

RENDERER_ST = "urn:schemas-upnp-org:device:MediaRenderer:1"
AVT_SERVICE = "urn:schemas-upnp-org:service:AVTransport:1"

MIME_MP4 = "video/mp4"
MIME_HLS = "application/vnd.apple.mpegurl"

# 华为等电视响应 SOAP 动作较慢（SetAVTransportURI 可能 15 秒+），默认 5 秒会超时
_requester = AiohttpRequester(timeout=30)
_factory = UpnpFactory(_requester)


def _build_didl(url: str, title: str, mime: str) -> str:
    esc_url = saxutils.escape(url)
    esc_title = saxutils.escape(title or "XiaoTV")
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{esc_title}</dc:title>"
        "<upnp:class>object.item.videoItem</upnp:class>"
        f'<res protocolInfo="http-get:*:{mime}:*">{esc_url}</res>'
        "</item></DIDL-Lite>"
    )


async def discover(timeout: int = 6, with_names: bool = True) -> list[dict]:
    """SSDP 发现局域网内所有 DLNA 渲染器（电视/盒子）。
    返回 [{location, usn, name}]，按响应到达顺序排列。
    """
    found: dict[str, dict] = {}

    async def _on_response(headers) -> None:
        location = headers.get("location")
        usn = headers.get("usn") or location
        if location and usn not in found:
            found[usn] = {"location": location, "usn": usn, "name": ""}

    try:
        await async_search(
            async_callback=_on_response,
            timeout=timeout,
            search_target=RENDERER_ST,
        )
    except Exception:  # noqa: BLE001
        log.exception("SSDP 搜索失败")

    devices = list(found.values())

    if with_names and devices:
        async def _fill_name(dev: dict) -> None:
            try:
                device = await asyncio.wait_for(
                    _factory.async_create_device(dev["location"]), timeout=5
                )
                dev["name"] = device.friendly_name or ""
            except Exception:  # noqa: BLE001
                dev["name"] = ""

        await asyncio.gather(*(_fill_name(d) for d in devices))

    log.info("DLNA 发现 %d 台设备: %s", len(devices),
             [d["name"] or d["location"] for d in devices])
    return devices


async def is_online(location: str, timeout: float = 2.5) -> bool:
    """快速探测 DLNA 设备是否在线（短超时拉取设备描述 XML）。

    电视/盒子关机后其 description URL 不可达，可用它来决定是否跳过
    耗时的云端轮询。纯局域网请求，开销极小。
    """
    import aiohttp

    try:
        to = aiohttp.ClientTimeout(total=timeout, connect=timeout)
        async with aiohttp.ClientSession(timeout=to) as session:
            async with session.get(location) as resp:
                # 设备有 HTTP 响应即视为在线（个别设备返回 4xx/5xx 也算在线）
                return resp.status < 600
    except Exception:  # noqa: BLE001
        return False


async def _get_avt(location: str):
    device = await _factory.async_create_device(location)
    if not device.has_service(AVT_SERVICE):
        raise RuntimeError(f"设备 {device.friendly_name} 不支持 AVTransport 服务")
    return device.service(AVT_SERVICE), device.friendly_name


async def cast(location: str, url: str, title: str, mime: str = MIME_MP4) -> str:
    """把媒体 URL 投放到指定 DLNA 设备并播放。返回设备名。"""
    avt, name = await _get_avt(location)
    didl = _build_didl(url, title, mime)
    set_uri = avt.action("SetAVTransportURI")
    kwargs: dict = {"InstanceID": 0, "CurrentURI": url}
    # 元数据参数名各厂商不一：标准叫 CurrentURIMetaData，部分库/设备叫 CurrentURIDIDLLite
    arg_names = {a.name for a in set_uri.arguments}
    if "CurrentURIMetaData" in arg_names:
        kwargs["CurrentURIMetaData"] = didl
    elif "CurrentURIDIDLLite" in arg_names:
        kwargs["CurrentURIDIDLLite"] = didl
    await set_uri.async_call(**kwargs)
    await avt.async_call_action("Play", InstanceID=0, Speed="1")
    log.info("已投屏到 %s: %s (%s)", name, title, url)
    return name or location


async def stop(location: str) -> None:
    avt, name = await _get_avt(location)
    await avt.async_call_action("Stop", InstanceID=0)
    log.info("已停止 %s 的播放", name)


def _to_sec(t: str) -> int:
    try:
        h, m, s = (t or "0:0:0").split(":")
        return int(h) * 3600 + int(m) * 60 + int(float(s))
    except Exception:  # noqa: BLE001
        return 0


def _to_hms(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


async def get_position(location: str) -> tuple[int, int]:
    """返回 (当前播放秒, 总时长秒)。失败返回 (0, 0)。"""
    try:
        avt, _ = await _get_avt(location)
        info = await avt.async_call_action("GetPositionInfo", InstanceID=0)
        return _to_sec(info.get("RelTime", "")), _to_sec(info.get("TrackDuration", ""))
    except Exception:  # noqa: BLE001
        return 0, 0


async def get_transport_state(location: str) -> str:
    try:
        avt, _ = await _get_avt(location)
        info = await avt.async_call_action("GetTransportInfo", InstanceID=0)
        return info.get("CurrentTransportState") or ""
    except Exception:  # noqa: BLE001
        return ""


async def seek(location: str, seconds: int) -> None:
    """跳转到指定秒（REL_TIME）。部分电视/HLS 不支持，调用方需容忍异常。"""
    avt, name = await _get_avt(location)
    await avt.async_call_action(
        "Seek", InstanceID=0, Unit="REL_TIME", Target=_to_hms(seconds)
    )
    log.info("已Seek到 %s: %s", name, _to_hms(seconds))
