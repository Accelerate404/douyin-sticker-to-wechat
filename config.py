"""
配置文件 - 路径、预设、并发参数与原子化历史记录
"""
import json
import sys
import threading
import time
from pathlib import Path

# 应用根目录（兼容 PyInstaller 单文件打包）
APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent

STICKER_DIR = APP_DIR / "downloaded_stickers"
PREVIEW_DIR = APP_DIR / "preview_cache"
THUMBS_DIR = PREVIEW_DIR / "thumbs"
CONVERTED_DIR = APP_DIR / "converted_stickers"
EDGE_PROFILE_DIR = APP_DIR / "edge_profile"
CDP_PORT_FILE = EDGE_PROFILE_DIR / "cdp_port.txt"
HISTORY_FILE = APP_DIR / "sticker_history.json"

for _d in (STICKER_DIR, PREVIEW_DIR, THUMBS_DIR, CONVERTED_DIR):
    _d.mkdir(parents=True, exist_ok=True)

_HISTORY_LOCK = threading.Lock()

DOUYIN_URL = "https://www.douyin.com"
DEFAULT_SCRAPE_LIMIT = 0
DOWNLOAD_CONCURRENCY = 16
WECHAT_SEND_DELAY = 0.5

PRESET_HD = {
    "label": "高清模式 (≤950KB, 推荐)",
    "max_size": 950 * 1024,
    "max_dim": 360,
}
PRESET_COMPAT = {
    "label": "兼容模式 (≤500KB)",
    "max_size": 490 * 1024,
    "max_dim": 300,
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.douyin.com/",
}

LOG_LEVEL = "INFO"


def atomic_write(path: Path, data: bytes | str) -> None:
    """原子写入 bytes 或 UTF-8 文本，重试以规避 Windows 杀毒/索引器短暂占锁"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if isinstance(data, bytes):
        tmp.write_bytes(data)
    else:
        tmp.write_text(data, encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except OSError:
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def _read_history_unlocked() -> dict[str, list[str]]:
    if not HISTORY_FILE.exists():
        return {"scraped": [], "sent": []}
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "scraped": [str(x) for x in data.get("scraped", []) if isinstance(x, str)],
                "sent": [str(x) for x in data.get("sent", []) if isinstance(x, str)],
            }
    except Exception:
        pass
    return {"scraped": [], "sent": []}


def load_history() -> dict[str, list[str]]:
    """读取已抓取/已发送的表情哈希历史"""
    with _HISTORY_LOCK:
        return _read_history_unlocked()


def record_history(kind: str, hashes: list[str]) -> None:
    """增量追加指定类型的哈希记录（scraped 或 sent）"""
    if kind not in ("scraped", "sent") or not hashes:
        return
    with _HISTORY_LOCK:
        data = _read_history_unlocked()
        data[kind] = list(dict.fromkeys([*data[kind], *(str(h) for h in hashes if h)]))
        atomic_write(HISTORY_FILE, json.dumps(data, ensure_ascii=False, indent=2))
