"""内存环形日志缓冲：供 Web UI 轮询查看运行日志。"""
import logging
import time
from collections import deque


class RingLogHandler(logging.Handler):
    def __init__(self, maxlen: int = 500):
        super().__init__()
        self.records: deque[dict] = deque(maxlen=maxlen)
        self.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(
                {
                    "ts": int(record.created * 1000),
                    "time": time.strftime(
                        "%H:%M:%S", time.localtime(record.created)
                    ),
                    "level": record.levelname,
                    "msg": self.format(record),
                }
            )
        except Exception:  # noqa: BLE001
            pass


ring_handler = RingLogHandler()


def setup_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(h, RingLogHandler) for h in root.handlers):
        root.addHandler(ring_handler)
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(sh)


def get_logs(limit: int = 200) -> list[dict]:
    items = list(ring_handler.records)
    return items[-limit:]
