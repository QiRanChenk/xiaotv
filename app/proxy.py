"""媒体代理：为电视补 Referer/UA 头，并改写 m3u8 播放列表的分片地址。

电视直接拉取 B站 CDN 会因缺少 Referer 被 403；MoonTV 的 m3u8 分片
也可能有防盗链。统一经本服务中转。
"""
import logging
import re
import urllib.parse

import aiohttp
from fastapi import APIRouter, Query, Request
from fastapi.responses import Response, StreamingResponse

log = logging.getLogger(__name__)

router = APIRouter()

BILI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
GENERIC_UA = (
    "Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

BILI_HOST_SUFFIXES = (
    "bilivideo.com",
    "bilivideo.cn",
    "biliapi.net",
    "hdslb.com",
    "acgvideo.com",
    "bilibili.com",
)

_M3U8_CT = ("mpegurl", "m3u8", "octet-stream")
_KEY_URI_RE = re.compile(r'URI="([^"]+)"')


def _is_bili_host(host: str) -> bool:
    return any(host.endswith(s) for s in BILI_HOST_SUFFIXES)


def _proxy_url(base: str, target: str) -> str:
    """生成代理 URL。路径带与目标一致的扩展名（部分电视按扩展名判断媒体类型）。"""
    ext = ""
    try:
        ext = re.sub(r"[^A-Za-z0-9.]", "", urllib.parse.urlparse(target).path.rsplit("/", 1)[-1])
        ext = ext[ext.rfind("."):] if "." in ext else ""
    except Exception:  # noqa: BLE001
        ext = ""
    if not ext or len(ext) > 8:
        ext = ".bin"
    return f"{base}proxy/media{ext}?url={urllib.parse.quote(target, safe='')}"


def _rewrite_m3u8(body: str, playlist_url: str, base: str) -> str:
    """把播放列表里的分片/子列表地址全部改写到本代理。"""
    out_lines = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            out_lines.append(line)
            continue
        if stripped.startswith("#"):
            # EXT-X-KEY / EXT-X-MAP 等带 URI 属性的行
            def _sub(m: re.Match) -> str:
                abs_url = urllib.parse.urljoin(playlist_url, m.group(1))
                return f'URI="{_proxy_url(base, abs_url)}"'

            out_lines.append(_KEY_URI_RE.sub(_sub, line))
            continue
        abs_url = urllib.parse.urljoin(playlist_url, stripped)
        out_lines.append(_proxy_url(base, abs_url))
    return "\n".join(out_lines)


@router.api_route("/proxy/{filename}", methods=["GET", "HEAD"])
@router.api_route("/proxy", methods=["GET", "HEAD"])
async def proxy(request: Request, url: str = Query(...), filename: str = "") -> Response:
    target = urllib.parse.unquote(url)
    parsed = urllib.parse.urlparse(target)
    if parsed.scheme not in ("http", "https"):
        return Response("非法地址", status_code=400)

    session: aiohttp.ClientSession = request.app.state.proxy_session
    base = str(request.base_url)

    headers = {}
    if _is_bili_host(parsed.hostname or ""):
        headers["User-Agent"] = BILI_UA
        headers["Referer"] = "https://www.bilibili.com"
    else:
        headers["User-Agent"] = GENERIC_UA
    if "range" in request.headers:
        headers["Range"] = request.headers["range"]

    req_timeout = aiohttp.ClientTimeout(total=None, sock_connect=15)
    try:
        resp = await session.get(
            target, headers=headers, timeout=req_timeout, allow_redirects=True
        )
    except Exception as e:  # noqa: BLE001
        log.warning("代理请求失败 %s: %s", target, e)
        return Response(f"代理请求失败: {e}", status_code=502)

    content_type = (resp.headers.get("Content-Type") or "").lower()
    is_m3u8 = (
        any(t in content_type for t in ("mpegurl", "m3u8"))
        or parsed.path.lower().endswith(".m3u8")
    )

    if is_m3u8:
        if request.method == "HEAD":
            resp.close()
            return Response(
                status_code=resp.status,
                media_type="application/vnd.apple.mpegurl",
            )
        try:
            body = await resp.text(errors="replace")
        finally:
            resp.close()
        rewritten = _rewrite_m3u8(body, str(resp.url), base)
        return Response(
            rewritten,
            media_type="application/vnd.apple.mpegurl",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    out_headers = {}
    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        if h in resp.headers:
            out_headers[h] = resp.headers[h]
    out_headers["Access-Control-Allow-Origin"] = "*"

    if request.method == "HEAD":
        resp.close()
        return Response(status_code=resp.status, headers=out_headers)

    async def _stream():
        try:
            async for chunk in resp.content.iter_chunked(64 * 1024):
                yield chunk
        except (aiohttp.ClientError, ConnectionError):
            pass
        finally:
            resp.close()

    return StreamingResponse(
        _stream(), status_code=resp.status, headers=out_headers
    )
