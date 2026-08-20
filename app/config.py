"""配置读写：JSON 文件持久化，默认值合并。"""
import copy
import json
import logging
import os
import threading

log = logging.getLogger(__name__)

DEFAULT_CONFIG: dict = {
    "mi_user": "",          # 小米账号（手机号/邮箱/小米ID）
    "mi_pass": "",          # 小米密码
    "mi_did": "",           # 音箱 deviceID（留空则需在 UI 选择）
    "moontv_url": "",       # 例如 http://192.168.1.10:3000
    "moontv_user": "",      # LunaTV 数据库模式的用户名（localstorage 模式留空）
    "moontv_pass": "",      # MoonTV/LunaTV 访问密码
    "tv_location": "",      # 固定电视 DLNA location URL；留空=自动发现第一台
    "tv_name": "",          # 仅展示用
    "lan_ip": "",           # 本机(NAS)局域网 IP；留空自动探测
    "poll_interval": 3,     # 语音轮询间隔（秒）
    "tv_offline_skip": 1,   # 电视不在线时跳过小米对话记录轮询（1/0）
    "tv_offline_interval": 15,  # 电视离线时的重探测间隔（秒）
    "port": 23744,          # Web/代理端口（host 网络模式）
}

_lock = threading.Lock()


def config_path(data_dir: str) -> str:
    return os.path.join(data_dir, "config.json")


def load_config(data_dir: str) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = config_path(data_dir)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            for k in cfg:
                if k in saved:
                    cfg[k] = saved[k]
        except Exception:  # noqa: BLE001
            log.exception("读取配置失败，使用默认配置: %s", path)
    # 环境变量可覆盖端口
    if os.environ.get("PORT"):
        try:
            cfg["port"] = int(os.environ["PORT"])
        except ValueError:
            pass
    return cfg


def save_config(data_dir: str, cfg: dict) -> None:
    os.makedirs(data_dir, exist_ok=True)
    with _lock:
        path = config_path(data_dir)
        merged = copy.deepcopy(DEFAULT_CONFIG)
        merged.update({k: v for k, v in cfg.items() if k in merged})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
    log.info("配置已保存: %s", path)


def _is_private_ip(ip: str) -> bool:
    if ip.startswith(("192.168.", "10.")):
        return True
    if ip.startswith("172."):
        try:
            return 16 <= int(ip.split(".")[1]) <= 31
        except (IndexError, ValueError):
            return False
    return False


def _iface_ips() -> list[str]:
    """枚举本机网卡的 IPv4 地址（不依赖第三方库）。"""
    import re
    import socket
    import subprocess

    ips: list[str] = []
    # 1) Linux ioctl SIOCGIFADDR 快速路径
    try:
        import fcntl
        import struct

        for _, name in socket.if_nameindex():
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                packed = fcntl.ioctl(
                    s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15])
                )
                ips.append(socket.inet_ntoa(packed[20:24]))
            except OSError:
                pass
            finally:
                s.close()
    except Exception:  # noqa: BLE001
        pass
    if ips:
        return ips

    # 2) 回退：解析 ip addr / ifconfig 输出（兼容 macOS 等）
    for cmd in (["ip", "-4", "-o", "addr"], ["ifconfig"]):
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, timeout=3
            ).stdout
        except Exception:  # noqa: BLE001
            continue
        ips = [
            ip
            for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out)
            if not ip.startswith("127.")
        ]
        if ips:
            break
    return ips


def detect_lan_ip() -> str:
    """探测本机在局域网的 IP（host 网络模式下即 NAS IP）。

    优先取网卡上的私网地址（192.168.x.x 优先），避免 VPN/代理的
    fake-ip（如 198.18.0.0/15）干扰。
    """
    import socket

    private = [ip for ip in _iface_ips() if _is_private_ip(ip)]
    if private:
        private.sort(key=lambda x: 0 if x.startswith("192.168.") else 1)
        return private[0]

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        if _is_private_ip(ip):
            return ip
    except Exception:  # noqa: BLE001
        pass
    finally:
        s.close()
    return "127.0.0.1"
