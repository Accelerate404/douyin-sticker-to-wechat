"""
抖音表情包抓取模块（零 Playwright / 零 asyncio）
- 纯标准库直连 Chrome DevTools Protocol (CDP) WebSocket
- 代理隔离 (trust_env=False) + 动态端口 + Edge 快速失败检测
- 双通道网络拦截（原图 / 预览图严格保留真实签名 URL，绝不篡改）
- 二维网格结构化 DOM 面板检测 + 统一并发重试下载与 64x64 缩略图生成
"""
import base64
import hashlib
import io
import json
import logging
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from PIL import Image

import config

logger = logging.getLogger(__name__)

_EMOTICON_API_KWS = ("emoticon", "sticker", "favorite_emoji", "emoji_list", "im/emoji")
_EXCLUDE_URL_KWS = (
    "aweme-client-static-resource", "chat_dialog", "chat_default", "edit_", "ai_mix",
    "specia", "im_gol", "avatar", "circle-head", "head-img", "user-avatar", "aweme-avatar",
    "emblem", "badge", "medal", "gift", "cover", "background", "banner", "logo",
    "/icon", "_icon", "icon_", "icon.", "poster", "thumb",
)

_EXTRACT_JS = r"""(() => {
  const SKIP = ['cover','avatar','circle-head','head-img','poster','emblem','badge','medal','gift','banner','logo','/icon','_icon','icon_'];
  function isCircular(img, r) {
    if (Math.abs(r.width - r.height) > 2) return false;
    const br = (getComputedStyle(img).borderRadius || '').trim();
    if (br.includes('50%')) return true;
    const px = parseFloat(br);
    return !isNaN(px) && px >= r.width * 0.45;
  }
  function isCdn(src) {
    return src.includes('emoticon') || src.includes('im-emoticon') || src.includes('sticker');
  }
  function maxRowCols(items) {
    let best = 0;
    for (let i = 0; i < items.length; i++) {
      const seen = new Set();
      for (let j = 0; j < items.length; j++) {
        if (Math.abs(items[i].y - items[j].y) <= 15) seen.add(Math.round(items[j].x / 20));
      }
      if (seen.size > best) best = seen.size;
    }
    return best;
  }
  const map = new Map();
  const imgs = document.querySelectorAll('img');
  for (const img of imgs) {
    const src = img.src || img.getAttribute('src') || '';
    if (!src.startsWith('http')) continue;
    const lower = src.toLowerCase();
    const cdn = isCdn(lower);
    if (!cdn && SKIP.some(k => lower.includes(k))) continue;
    const nw = img.naturalWidth || img.width || 0;
    const nh = img.naturalHeight || img.height || 0;
    if (nw > 1000 || nh > 1000) continue;
    const r = img.getBoundingClientRect();
    if (r.width < 24 || r.width > 220 || r.height < 24 || r.height > 220) continue;
    if (isCircular(img, r)) continue;
    const info = { src, w: nw, h: nh, x: r.left, y: r.top, cdn };
    let node = img.parentElement;
    for (let depth = 0; node && depth < 10 && node.tagName !== 'BODY'; depth++, node = node.parentElement) {
      const cr = node.getBoundingClientRect();
      if (cr.width > 850) break;
      if (cr.width < 150 || cr.height < 120) continue;
      let entry = map.get(node);
      if (!entry) {
        entry = { el: node, items: [], cdnCount: 0, area: cr.width * cr.height };
        map.set(node, entry);
      }
      entry.items.push(info);
      if (cdn) entry.cdnCount++;
    }
  }
  let best = null;
  for (const entry of map.values()) {
    if (entry.items.length < 3) continue;
    const st = getComputedStyle(entry.el);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity || '1') <= 0) continue;
    const cols = maxRowCols(entry.items);
    if (cols < 3) continue;
    const isPopup = st.position === 'fixed' || st.position === 'absolute';
    if (entry.cdnCount < 3 && !(isPopup && entry.items.length >= 4)) continue;
    const score = entry.cdnCount * 10 + entry.items.length;
    if (!best || score > best.score || (score === best.score && entry.area < best.area)) {
      best = { score, area: entry.area, cols, items: entry.items, cdnCount: entry.cdnCount };
    }
  }
  return best ? { method: best.cdnCount >= 3 ? 'grid_cdn' : 'grid_popup', cols: best.cols, urls: best.items } : null;
})()"""

_DUMP_JS = r"""(() => {
  const imgs = [...document.querySelectorAll('img')]
    .filter(el => (el.src || '').startsWith('http'))
    .map(el => {
      const r = el.getBoundingClientRect();
      return { src: (el.src || '').slice(0, 180), nw: el.naturalWidth || 0, nh: el.naturalHeight || 0, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
    });
  const emoticonImgs = imgs.filter(i => /emoticon|sticker/i.test(i.src));
  return {
    url: location.href, title: document.title,
    viewport: { w: innerWidth, h: innerHeight },
    emoticonCount: emoticonImgs.length,
    emoticons: emoticonImgs.slice(0, 80),
    sampleImages: imgs.slice(0, 40),
  };
})()"""


def _detect_image_ext(data: bytes, url: str = "", headers: dict | None = None) -> str:
    """优先根据文件魔数判断真实图片扩展名"""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    ul = url.lower()
    for ext in (".gif", ".webp", ".png", ".jpg"):
        if ext in ul:
            return ext
    if ".jpeg" in ul:
        return ".jpg"
    ct = (headers or {}).get("content-type", "").lower()
    for key, ext in (("webp", ".webp"), ("gif", ".gif"), ("jpeg", ".jpg"), ("jpg", ".jpg"), ("png", ".png")):
        if key in ct:
            return ext
    return ".png"


def _index_dir(folder: Path) -> dict[str, Path]:
    if not folder.exists():
        return {}
    index: dict[str, Path] = {}
    for p in folder.iterdir():
        if p.is_file() and p.stat().st_size > 0:
            index.setdefault(p.stem, p)
    return index


def _cdp_http_get(port: int, path: str, timeout: float = 2.0) -> dict | None:
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}{path}", timeout=timeout, trust_env=False)
        return resp.json() if resp.status_code == 200 else None
    except Exception:
        return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _validate_image_bytes(data: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
        if max(w, h) > 1200 or min(w, h) < 24:
            return None
        return w, h
    except Exception:
        return None


def _save_thumb(source: bytes | Path, url_hash: str) -> Path | None:
    """生成并原子缓存 64x64 白底 RGB 缩略图，供主线程虚拟网格秒级绘制"""
    out = config.THUMBS_DIR / f"{url_hash}.png"
    try:
        opener = io.BytesIO(source) if isinstance(source, bytes) else source
        with Image.open(opener) as im:
            frame = im.convert("RGBA")
        frame.thumbnail((64, 64))
        base = Image.new("RGBA", frame.size, (255, 255, 255, 255))
        base.alpha_composite(frame)
        buf = io.BytesIO()
        base.convert("RGB").save(buf, format="PNG")
        config.atomic_write(out, buf.getvalue())
        return out
    except Exception as e:
        logger.debug(f"缩略图生成失败 {url_hash}: {type(e).__name__}: {e}")
        return None


def _sleep_cancelable(seconds: float, cancel_event: threading.Event | None) -> bool:
    if cancel_event is None:
        time.sleep(seconds)
        return False
    return cancel_event.wait(seconds)


class _CDPClient:
    """纯标准库最小 RFC 6455 WebSocket CDP 客户端（线程安全，支持分片与 Ping/Pong）"""

    def __init__(self, ws_url: str, on_event=None, sock=None, timeout: float = 15.0):
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self._on_event = on_event
        self._sock = sock or socket.create_connection((host, port), timeout=timeout)
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._next_id = 0
        self._closed = False

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                self._safe_close_sock()
                raise RuntimeError("CDP WebSocket 握手断开")
            self._buf.extend(chunk)
        head_end = self._buf.index(b"\r\n\r\n")
        status_line = bytes(self._buf[:head_end]).split(b"\r\n", 1)[0]
        del self._buf[: head_end + 4]
        if b" 101 " not in status_line and not status_line.endswith(b" 101"):
            self._safe_close_sock()
            raise RuntimeError(f"CDP WebSocket 握手失败: {status_line.decode('latin1', 'replace')}")
        if hasattr(self._sock, "settimeout"):
            self._sock.settimeout(None)

        self._reader = threading.Thread(target=self._recv_loop, daemon=True)
        self._reader.start()

    def _safe_close_sock(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_frame(self) -> tuple[int, int, bytes]:
        b0, b1 = self._read_exact(2)
        fin, opcode = b0 >> 7, b0 & 0x0F
        masked, length = b1 >> 7, b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length) if length else b""
        if masked:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        masked_payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + mask + masked_payload)

    def _recv_loop(self) -> None:
        frag_buf = bytearray()
        frag_opcode = 0
        try:
            while not self._closed:
                fin, opcode, payload = self._read_frame()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    try:
                        self._send_frame(0xA, payload)
                    except Exception:
                        break
                    continue
                if opcode == 0xA:
                    continue
                if opcode == 0:
                    frag_buf.extend(payload)
                    if not fin:
                        continue
                    opcode, data = frag_opcode, bytes(frag_buf)
                    frag_buf.clear()
                elif not fin:
                    frag_opcode = opcode
                    frag_buf = bytearray(payload)
                    continue
                else:
                    data = payload

                if opcode != 1:
                    continue
                try:
                    msg = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if "id" in msg:
                    with self._lock:
                        waiter = self._pending.pop(msg["id"], None)
                    if waiter:
                        waiter[1].append(msg)
                        waiter[0].set()
                elif "method" in msg and self._on_event:
                    try:
                        self._on_event(msg["method"], msg.get("params") or {}, msg.get("sessionId"))
                    except Exception as e:
                        logger.debug(f"CDP 事件处理异常: {type(e).__name__}: {e}")
        except Exception:
            pass
        finally:
            self._closed = True
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for ev, slot in pending:
                slot.append({"error": {"message": "CDP 连接已关闭"}})
                ev.set()

    def send(self, method: str, params: dict | None = None, session_id: str | None = None, timeout: float = 15.0) -> dict:
        if self._closed:
            raise RuntimeError("CDP 连接已关闭")
        ev = threading.Event()
        slot: list[dict] = []
        with self._lock:
            self._next_id += 1
            msg_id = self._next_id
            self._pending[msg_id] = (ev, slot)
        body: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            body["params"] = params
        if session_id:
            body["sessionId"] = session_id
        try:
            self._send_frame(0x1, json.dumps(body).encode("utf-8"))
        except Exception as e:
            with self._lock:
                self._pending.pop(msg_id, None)
            raise RuntimeError(f"CDP 发送失败: {type(e).__name__}: {e}") from e
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(msg_id, None)
            raise TimeoutError(f"CDP 调用超时: {method}")
        resp = slot[0]
        if "error" in resp:
            raise RuntimeError(f"CDP 错误 ({method}): {resp['error'].get('message', resp['error'])}")
        return resp.get("result") or {}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8)
        except Exception:
            pass
        self._safe_close_sock()


class DouyinStickerScraper:
    def __init__(self, on_progress: Callable[[str], None] | None = None):
        self.on_progress = on_progress or (lambda msg: logger.info(msg))
        self.sticker_urls: list[str] = []
        self.sticker_paths: list[Path] = []
        self.last_panel_detected = False
        self._network_url_by_key: dict[str, str] = {}
        self._network_preview_by_key: dict[str, str] = {}
        self._net_lock = threading.Lock()
        self._sessions: dict[str, dict[str, str]] = {}
        self._network_enabled: set[str] = set()
        self._pending_bodies: dict[tuple[str | None, str], str] = {}
        self._cdp: _CDPClient | None = None
        self._event_pool: ThreadPoolExecutor | None = None
        self._edge_proc: subprocess.Popen | None = None

    def _emit(self, msg: str) -> None:
        self.on_progress(msg)

    def _find_alive_port(self) -> int | None:
        candidates: list[int] = []
        if config.CDP_PORT_FILE.exists():
            try:
                candidates.append(int(config.CDP_PORT_FILE.read_text(encoding="utf-8").strip()))
            except Exception:
                pass
        if 9222 not in candidates:
            candidates.append(9222)
        for port in candidates:
            if _cdp_http_get(port, "/json/version"):
                return port
        return None

    def open_edge(self) -> bool:
        """连接已有 CDP 调试端口，或使用动态空闲端口与独立 Profile 启动 Edge"""
        port = self._find_alive_port()
        info = None
        if port is not None:
            self._emit(f"检测到已开启的 Edge 调试端口 ({port})，正在连接...")
            info = _cdp_http_get(port, "/json/version")
        else:
            edge_exe = next(
                (p for p in (
                    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                ) if Path(p).exists()),
                None,
            )
            if not edge_exe:
                self._emit("未找到 Edge 浏览器")
                return False

            config.EDGE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            port = _pick_free_port()
            config.CDP_PORT_FILE.write_text(str(port), encoding="utf-8")
            self._emit(f"正在启动独立 Edge 调试实例（端口 {port}，不影响日常浏览器）...")
            self._edge_proc = subprocess.Popen(
                [
                    edge_exe,
                    f"--remote-debugging-port={port}",
                    "--remote-allow-origins=*",
                    f"--user-data-dir={config.EDGE_PROFILE_DIR}",
                    "--disable-background-mode", "--disable-sync", "--disable-extensions",
                    "--disable-default-apps", "--disable-background-networking",
                    "--disable-component-extensions-with-background-pages",
                    "--disable-features=msImplicitSignIn,msAccountConsistency,msEdgeAccountConsistency,msEdgeFRE,msEdgeOnRamp",
                    "--no-first-run", "--no-default-browser-check", "--no-service-autorun",
                    config.DOUYIN_URL,
                ],
                creationflags=subprocess.DETACHED_PROCESS,
            )
            for tick in range(30):
                time.sleep(0.5)
                info = _cdp_http_get(port, "/json/version")
                if info:
                    break
                rc = self._edge_proc.poll()
                # Windows 上 Edge 启动器常以退出码 0 移交给真实浏览器进程，不能据此判定失败
                if rc is not None and rc != 0 and tick >= 5:
                    self._emit(f"Edge 异常退出 (code={rc})")
                    return False
            if not info:
                if self._edge_proc.poll() == 0:
                    self._emit("Edge 窗口已打开但调试端口未就绪，可能是已有残留的独立 Edge 窗口占用了 edge_profile；请先关闭由本程序打开的所有 Edge 窗口后重试")
                else:
                    self._emit(f"Edge 调试端口 ({port}) 启动超时")
                return False

        ws_url = (info or {}).get("webSocketDebuggerUrl")
        if not ws_url:
            self._emit("未获取到 Edge WebSocket 调试地址")
            return False

        self._event_pool = ThreadPoolExecutor(max_workers=2)
        self._cdp = _CDPClient(ws_url, on_event=self._on_cdp_event)
        self._cdp.send("Target.setDiscoverTargets", {"discover": True})
        self._cdp.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True})

        self._attach_existing_pages()
        with self._net_lock:
            has_session = bool(self._sessions)
        if not has_session:
            created = self._cdp.send("Target.createTarget", {"url": config.DOUYIN_URL})
            tid = created.get("targetId")
            if tid:
                self._attach_target(tid, config.DOUYIN_URL)

        self._emit("已连接到 Edge（直连 CDP + 网络拦截器已就绪）")
        return True

    def _attach_target(self, target_id: str, url: str = "") -> None:
        if not self._cdp or not target_id:
            return
        with self._net_lock:
            if any(m.get("targetId") == target_id for m in self._sessions.values()):
                return
        res = self._cdp.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        sid = res.get("sessionId")
        if sid:
            with self._net_lock:
                self._sessions.setdefault(sid, {"targetId": target_id, "url": url})
            self._enable_network(sid)

    def _attach_existing_pages(self) -> None:
        if not self._cdp:
            return
        targets = (self._cdp.send("Target.getTargets").get("targetInfos") or [])
        for t in targets:
            if t.get("type") == "page":
                self._attach_target(t.get("targetId", ""), t.get("url", ""))

    def _on_cdp_event(self, method: str, params: dict, session_id: str | None) -> None:
        pool = self._event_pool
        if method == "Target.attachedToTarget":
            info = params.get("targetInfo") or {}
            if info.get("type") == "page":
                sid = params["sessionId"]
                with self._net_lock:
                    self._sessions[sid] = {"targetId": info.get("targetId", ""), "url": info.get("url", "")}
                if pool:
                    pool.submit(self._enable_network, sid)
        elif method == "Target.targetInfoChanged":
            info = params.get("targetInfo") or {}
            tid = info.get("targetId")
            with self._net_lock:
                for meta in self._sessions.values():
                    if meta.get("targetId") == tid:
                        meta["url"] = info.get("url", "")
        elif method == "Target.detachedFromTarget":
            sid = params.get("sessionId")
            with self._net_lock:
                self._sessions.pop(sid, None)
                self._network_enabled.discard(sid)
                for k in [k for k in self._pending_bodies if k[0] == sid]:
                    self._pending_bodies.pop(k, None)
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            url = resp.get("url", "")
            mime = (resp.get("mimeType") or "").lower()
            if resp.get("status") == 200 and any(k in url.lower() for k in _EMOTICON_API_KWS) and ("json" in mime or "text" in mime):
                with self._net_lock:
                    self._pending_bodies[(session_id, params.get("requestId", ""))] = url
        elif method == "Network.loadingFinished":
            key = (session_id, params.get("requestId", ""))
            with self._net_lock:
                url = self._pending_bodies.pop(key, None)
            if url and pool:
                pool.submit(self._fetch_response_body, session_id, key[1])
        elif method == "Network.loadingFailed":
            with self._net_lock:
                self._pending_bodies.pop((session_id, params.get("requestId", "")), None)

    def _enable_network(self, session_id: str) -> None:
        cdp = self._cdp
        if not cdp:
            return
        with self._net_lock:
            if session_id in self._network_enabled:
                return
            self._network_enabled.add(session_id)
        try:
            cdp.send("Network.enable", session_id=session_id, timeout=10.0)
        except Exception:
            with self._net_lock:
                self._network_enabled.discard(session_id)

    def _fetch_response_body(self, session_id: str | None, request_id: str) -> None:
        cdp = self._cdp
        if not cdp:
            return
        try:
            res = cdp.send("Network.getResponseBody", {"requestId": request_id}, session_id=session_id, timeout=10.0)
            body = res.get("body", "")
            if res.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", errors="ignore")
            data = json.loads(body)
            found: list[str] = []
            self._collect_urls_from_json(data, found)
            added = 0
            for raw in found:
                if self._record_network_url(raw):
                    added += 1
            if added:
                logger.info(f"网络缓存新增 {added} 个表情原图索引（累计 {len(self._network_url_by_key)}）")
        except Exception:
            pass

    def _record_network_url(self, raw_url: str) -> bool:
        """记录真实拦截到的签名 URL，原图与预览图分离择优，绝不改写签名参数"""
        if not self._is_strict_emoticon_url(raw_url):
            return False
        key = self._sticker_dedup_key(raw_url)
        added = False
        with self._net_lock:
            cur_hd = self._network_url_by_key.get(key)
            if cur_hd is None:
                self._network_url_by_key[key] = raw_url
                added = True
            elif self._is_better_sticker_url(raw_url, cur_hd):
                self._network_url_by_key[key] = raw_url
            cur_prev = self._network_preview_by_key.get(key)
            if cur_prev is None or self._is_better_preview_url(raw_url, cur_prev):
                self._network_preview_by_key[key] = raw_url
        return added

    @classmethod
    def _collect_urls_from_json(cls, node: Any, out: list[str]) -> None:
        if isinstance(node, str) and node.startswith("http"):
            out.append(node)
        elif isinstance(node, dict):
            for v in node.values():
                cls._collect_urls_from_json(v, out)
        elif isinstance(node, list):
            for item in node:
                cls._collect_urls_from_json(item, out)

    def _evaluate(self, session_id: str, expression: str, timeout: float = 15.0) -> Any:
        if not self._cdp:
            raise RuntimeError("未连接浏览器")
        res = self._cdp.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            session_id=session_id,
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(res["exceptionDetails"].get("text", "JS 执行异常"))
        return (res.get("result") or {}).get("value")

    def _get_active_session(self) -> tuple[str | None, str]:
        with self._net_lock:
            items = [(sid, meta.get("url", "")) for sid, meta in self._sessions.items()]
        douyin = [(sid, url) for sid, url in items if "douyin.com" in url]
        if not douyin:
            for sid, _ in items:
                try:
                    live_url = str(self._evaluate(sid, "location.href", timeout=2.0) or "")
                    if "douyin.com" in live_url:
                        douyin.append((sid, live_url))
                except Exception:
                    continue
        for sid, url in douyin:
            try:
                if self._evaluate(sid, "document.visibilityState === 'visible'", timeout=3.0):
                    return sid, url
            except Exception:
                continue
        if douyin:
            return douyin[-1]
        return items[-1] if items else (None, "")

    def _is_logged_in(self, session_id: str) -> bool:
        try:
            url = str(self._evaluate(session_id, "location.href", timeout=3.0) or "")
            if "login" in url or "passport" in url:
                return False
            return bool(self._evaluate(session_id, """(() => {
                for (const el of document.querySelectorAll('[class*="login"],[class*="Login"],[class*="qrcode"],[class*="QRCode"]')) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 100 && r.height > 100) return false;
                }
                const av = document.querySelector('[class*="avatar"],[class*="Avatar"],[class*="user-info"]');
                if (!av) return false;
                const r = av.getBoundingClientRect();
                return r.width > 10 && r.height > 10;
            })()""", timeout=5.0))
        except Exception:
            return False

    def _extract_sticker_urls(self, session_id: str) -> tuple[list[str] | None, dict]:
        try:
            result = self._evaluate(session_id, _EXTRACT_JS, timeout=10.0)
            if not result:
                return None, {}
            urls: list[str] = []
            seen: set[str] = set()
            for item in result.get("urls", []):
                src, w, h = item["src"], item.get("w", 0), item.get("h", 0)
                if w > 1000 or h > 1000 or (w > 0 and (w < 30 or h < 30)) or not self._is_sticker_url(src):
                    continue
                key = self._sticker_dedup_key(src)
                if key not in seen:
                    seen.add(key)
                    urls.append(src)
            self._emit(f"检测方法: {result.get('method')}, 列数: {result.get('cols')}, 候选: {len(result.get('urls', []))}, 过滤后: {len(urls)}")
            return urls, {"method": result.get("method"), "cols": result.get("cols")}
        except Exception as e:
            self._emit(f"提取表情包出错: {type(e).__name__}: {e}")
            return None, {"error": str(e)}

    def scrape_from_chat_panel(self, max_count: int = 0, cancel_event: threading.Event | None = None) -> list[str]:
        """抓取流程：检查登录 → 二维网格门禁校验面板打开 → 原图升级与数量上限"""
        self.sticker_urls, self.sticker_paths, self.last_panel_detected = [], [], False
        sid, url = self._get_active_session()
        if not sid:
            self._emit("未连接浏览器")
            return []
        if "douyin.com" not in url and self._cdp:
            self._emit("正在打开抖音...")
            self._cdp.send("Page.navigate", {"url": config.DOUYIN_URL}, session_id=sid)
            if _sleep_cancelable(3.0, cancel_event):
                return []

        self._emit("检查登录状态...")
        if not self._is_logged_in(sid):
            self._emit("请在浏览器中扫码登录抖音，登录后会自动继续...")
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    self._emit("抓取已停止")
                    return []
                if self._is_logged_in(sid):
                    self._emit("登录成功!")
                    _sleep_cancelable(2.0, cancel_event)
                    break
                if _sleep_cancelable(2.0, cancel_event):
                    return []
            else:
                self._emit("登录超时，请重新点击「开始抓取」")
                return []

        if cancel_event and cancel_event.is_set():
            return []
        dom_urls, _ = self._extract_sticker_urls(sid)
        if cancel_event and cancel_event.is_set():
            return []
        if not dom_urls:
            self._emit("未检测到打开的表情面板！请点进「消息」→ 打开对话 → 表情按钮 → 收藏页并滑到底后重试")
            return []

        self.last_panel_detected = True
        merged: list[str] = []
        seen: set[str] = set()
        upgraded = 0
        with self._net_lock:
            net_map = dict(self._network_url_by_key)
        for u in dom_urls:
            key = self._sticker_dedup_key(u)
            if key in seen:
                continue
            seen.add(key)
            net_u = net_map.get(key)
            if net_u and self._is_better_sticker_url(net_u, u):
                u = net_u
                upgraded += 1
            merged.append(u)
            if max_count > 0 and len(merged) >= max_count:
                break

        self.sticker_urls = merged
        limit_msg = f"（上限 {max_count}）" if max_count > 0 else ""
        upgrade_msg = f"，高清升级 {upgraded} 个" if upgraded else ""
        self._emit(f"共发现 {len(merged)} 个不重复表情包{limit_msg}{upgrade_msg}")
        return self.sticker_urls

    def dump_page_structure(self) -> dict:
        sid, _ = self._get_active_session()
        if not sid:
            self._emit("未连接浏览器")
            return {}
        try:
            result = self._evaluate(sid, _DUMP_JS, timeout=10.0) or {}
            dump_path = config.APP_DIR / "page_dump.json"
            config.atomic_write(dump_path, json.dumps(result, ensure_ascii=False, indent=2))
            self._emit(f"诊断完成（表情图 {result.get('emoticonCount', 0)} 个），已保存: {dump_path}")
            return result
        except Exception as e:
            self._emit(f"诊断出错: {type(e).__name__}: {e}")
            return {}

    def _http_get_with_retry(
        self,
        client: httpx.Client,
        url: str,
        cancel_event: threading.Event | None = None,
        retries: int = 3,
    ) -> httpx.Response | None:
        delays = (0.3, 0.8)
        last_err = ""
        for attempt in range(retries):
            if cancel_event and cancel_event.is_set():
                return None
            try:
                resp = client.get(url)
                if resp.status_code == 200 and resp.content:
                    return resp
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    _sleep_cancelable(delays[min(attempt, len(delays) - 1)], cancel_event)
                    continue
                self._emit(f"下载失败 [{resp.status_code}]: {url[:60]}")
                return None
            except httpx.HTTPError as e:
                last_err = f"{type(e).__name__}: {e}"
                if attempt < retries - 1:
                    _sleep_cancelable(delays[min(attempt, len(delays) - 1)], cancel_event)
                    continue
        self._emit(f"下载出错 ({retries}次重试失败): {last_err}")
        return None

    def _run_download_pool(
        self,
        items: list,
        worker: Callable[[httpx.Client, Any], None],
        cancel_event: threading.Event | None = None,
        on_progress_pct: Callable[[int, int], None] | None = None,
    ) -> None:
        total = len(items)
        if not total:
            return
        completed = 0
        lock = threading.Lock()
        timeout = httpx.Timeout(12.0, connect=5.0)
        limits = httpx.Limits(max_connections=24, max_keepalive_connections=24)
        with httpx.Client(headers=config.HEADERS, follow_redirects=True, timeout=timeout, limits=limits) as client:
            with ThreadPoolExecutor(max_workers=config.DOWNLOAD_CONCURRENCY) as pool:
                futures = [pool.submit(worker, client, item) for item in items]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception as e:
                        logger.debug(f"并发任务异常: {type(e).__name__}: {e}")
                    with lock:
                        completed += 1
                        cur = completed
                    if on_progress_pct:
                        on_progress_pct(cur, total)
                    if cancel_event and cancel_event.is_set():
                        for f in futures:
                            f.cancel()

    def fetch_previews(
        self,
        urls: list[str],
        cancel_event: threading.Event | None = None,
        on_progress_pct: Callable[[int, int], None] | None = None,
    ) -> dict[str, Path]:
        """并发准备 64x64 预览缩略图（优先用本地缓存或拦截到的轻量预览 URL）"""
        if not urls:
            return {}
        config.PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        config.THUMBS_DIR.mkdir(parents=True, exist_ok=True)
        thumb_idx = _index_dir(config.THUMBS_DIR)
        sticker_idx = _index_dir(config.STICKER_DIR)
        preview_idx = _index_dir(config.PREVIEW_DIR)
        with self._net_lock:
            prev_map = dict(self._network_preview_by_key)

        self._emit(f"正在加载 {len(urls)} 个候选表情预览...")
        previews: dict[str, Path] = {}
        lock = threading.Lock()

        def _worker(client: httpx.Client, url: str) -> None:
            if cancel_event and cancel_event.is_set():
                return
            h = self._url_hash(url)
            thumb = thumb_idx.get(h)
            if thumb is None:
                local = sticker_idx.get(h) or preview_idx.get(h)
                if local is not None:
                    thumb = _save_thumb(local, h)
                else:
                    cand = prev_map.get(self._sticker_dedup_key(url)) or url
                    resp = self._http_get_with_retry(client, cand, cancel_event)
                    chosen = cand
                    if resp is None and cand != url:
                        resp = self._http_get_with_retry(client, url, cancel_event)
                        chosen = url
                    if resp is None or _validate_image_bytes(resp.content) is None:
                        return
                    if chosen == url:
                        ext = _detect_image_ext(resp.content, url, dict(resp.headers))
                        config.atomic_write(config.PREVIEW_DIR / f"{h}{ext}", resp.content)
                    thumb = _save_thumb(resp.content, h)
            if thumb is not None:
                with lock:
                    previews[url] = thumb

        self._run_download_pool(urls, _worker, cancel_event, on_progress_pct)
        self._emit(f"预览加载{'已停止' if (cancel_event and cancel_event.is_set()) else '完成'}：{len(previews)}/{len(urls)}")
        return previews

    def download_stickers(
        self,
        urls: list[str] | None = None,
        cancel_event: threading.Event | None = None,
        on_progress_pct: Callable[[int, int], None] | None = None,
    ) -> list[Path]:
        """并发下载原图（O(1) 索引复用、迁移预览避免双倍占盘、内容 MD5 去重、尺寸校验）"""
        target_urls = list(urls) if urls is not None else list(self.sticker_urls)
        self.sticker_paths = []
        if not target_urls:
            return []

        config.STICKER_DIR.mkdir(parents=True, exist_ok=True)
        sticker_idx = _index_dir(config.STICKER_DIR)
        preview_idx = _index_dir(config.PREVIEW_DIR)
        self._emit(f"开始下载 {len(target_urls)} 个表情包（并发 {config.DOWNLOAD_CONCURRENCY}）...")

        results: dict[int, Path] = {}
        seen_md5: set[str] = set()
        lock = threading.Lock()
        counts = {"skipped": 0, "rejected": 0, "dup": 0}

        def _worker(client: httpx.Client, item: tuple[int, str]) -> None:
            idx, url = item
            if cancel_event and cancel_event.is_set():
                return
            h = self._url_hash(url)
            existing = sticker_idx.get(h)
            if existing is not None:
                try:
                    c_md5 = hashlib.md5(existing.read_bytes()).hexdigest()
                    with lock:
                        if c_md5 in seen_md5:
                            counts["dup"] += 1
                            return
                        seen_md5.add(c_md5)
                        results[idx] = existing
                        counts["skipped"] += 1
                    return
                except OSError:
                    pass

            data: bytes | None = None
            preview_src = preview_idx.get(h)
            if preview_src is not None:
                try:
                    data = preview_src.read_bytes()
                except OSError:
                    data = None
            if data is None:
                resp = self._http_get_with_retry(client, url, cancel_event)
                if resp is None:
                    return
                data = resp.content

            if _validate_image_bytes(data) is None:
                with lock:
                    counts["rejected"] += 1
                if preview_src is not None:
                    preview_src.unlink(missing_ok=True)
                return

            c_md5 = hashlib.md5(data).hexdigest()
            with lock:
                if c_md5 in seen_md5:
                    counts["dup"] += 1
                    is_dup = True
                else:
                    seen_md5.add(c_md5)
                    is_dup = False
            if is_dup:
                if preview_src is not None:
                    preview_src.unlink(missing_ok=True)
                return

            dest = config.STICKER_DIR / f"{h}{_detect_image_ext(data, url)}"
            if preview_src is not None and preview_src.exists() and not dest.exists():
                try:
                    shutil.move(str(preview_src), str(dest))
                except OSError:
                    config.atomic_write(dest, data)
            else:
                config.atomic_write(dest, data)
            with lock:
                results[idx] = dest

        self._run_download_pool(list(enumerate(target_urls)), _worker, cancel_event, on_progress_pct)
        self.sticker_paths = [results[i] for i in sorted(results)]
        if self.sticker_paths:
            config.record_history("scraped", [p.stem for p in self.sticker_paths])
        extra = "".join([
            f"，过滤大图 {counts['rejected']} 个" if counts["rejected"] else "",
            f"，去重同图 {counts['dup']} 个" if counts["dup"] else "",
        ])
        state = "已停止" if (cancel_event and cancel_event.is_set()) else "完成"
        self._emit(f"下载{state}，共 {len(self.sticker_paths)} 个不重复表情包（本地复用 {counts['skipped']} 个{extra}）")
        return self.sticker_paths

    def close(self) -> None:
        if self._cdp:
            self._cdp.close()
            self._cdp = None
        if self._event_pool:
            self._event_pool.shutdown(wait=False, cancel_futures=True)
            self._event_pool = None
        with self._net_lock:
            self._sessions.clear()
            self._network_enabled.clear()
            self._pending_bodies.clear()

    @staticmethod
    def _is_better_sticker_url(candidate: str, current: str) -> bool:
        def _score(u: str) -> tuple[int, int]:
            ul = u.lower()
            return (int("resize" not in ul and "thumb" not in ul), int("ori" in ul or "animate" in ul or ".gif" in ul))
        return _score(candidate) > _score(current)

    @staticmethod
    def _is_better_preview_url(candidate: str, current: str) -> bool:
        def _score(u: str) -> tuple[int, int]:
            ul = u.lower()
            return (int("resize" in ul or "thumb" in ul), int(".webp" in ul and ".gif" not in ul and "animate" not in ul))
        return _score(candidate) > _score(current)

    @classmethod
    def _is_strict_emoticon_url(cls, url: str) -> bool:
        if not url or not url.startswith("http"):
            return False
        ul = url.lower()
        return any(k in ul for k in ("emoticon", "im-emoticon", "emoticon-sign", "sticker")) and cls._is_sticker_url(url)

    @staticmethod
    def _is_sticker_url(url: str) -> bool:
        if not url or not url.startswith("http"):
            return False
        ul = url.lower()
        if "im-emoticon" in ul or "emoticon-sign" in ul or "/emoticon" in ul:
            return True
        if not any(e in ul for e in (".gif", ".png", ".webp", ".jpg", ".jpeg", "awebp", "webp-resize", "webp-resi")):
            return False
        return not any(k in ul for k in _EXCLUDE_URL_KWS)

    @staticmethod
    def _sticker_dedup_key(url: str) -> str:
        parsed = urlparse(url)
        path = (parsed.path or "").split("~", 1)[0].lower().rstrip("/")
        for ext in (".awebp", ".webp", ".jpeg", ".jpg", ".png", ".gif"):
            if path.endswith(ext):
                path = path[: -len(ext)]
                break
        return path or f"{parsed.netloc.lower()}{parsed.path.lower()}"

    @classmethod
    def _url_hash(cls, url: str) -> str:
        return hashlib.md5(cls._sticker_dedup_key(url).encode()).hexdigest()[:12]
