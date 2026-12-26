"""
核心模块自动化单元测试（纯同步、零网络/零回环 socket，覆盖全部 P0/P1 修复与不变量）
"""
import ctypes
import io
import json
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from PIL import Image, ImageDraw

import config
import douyin_scraper
import sticker_converter
import wechat_sender
from douyin_scraper import DouyinStickerScraper, _CDPClient
from sticker_converter import batch_convert, convert_for_wechat


def _make_image_bytes(size: tuple[int, int], fmt: str, animated: bool = False, frames: int = 1) -> bytes:
    buf = io.BytesIO()
    if not animated:
        im = Image.new("RGBA", size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.ellipse((4, 4, size[0] - 4, size[1] - 4), fill=(255, 80, 120, 255))
        if fmt == "JPEG":
            im = im.convert("RGB")
        im.save(buf, format=fmt)
        return buf.getvalue()

    seq = []
    for i in range(frames):
        im = Image.new("RGBA", size, (240, 240, 240, 255))
        draw = ImageDraw.Draw(im)
        x = int((size[0] - 30) * (i / max(1, frames - 1)))
        draw.rectangle((x, 20, x + 28, size[1] - 20), fill=((i * 37) % 255, 100, 200, 255))
        seq.append(im)
    seq[0].save(
        buf,
        format=fmt,
        save_all=True,
        append_images=seq[1:],
        duration=40 if fmt == "GIF" else 0,
        loop=0,
    )
    return buf.getvalue()


def _ws_server_frame(opcode: int, payload: bytes, fin: int = 1) -> bytes:
    header = bytearray([(0x80 if fin else 0x00) | opcode])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


class _FakeWebSocket:
    """内存双向 socket，模拟 RFC 6455 服务端帧与客户端 Masked 帧解析"""

    def __init__(self, initial_rx: bytes = b""):
        self._rx = bytearray(initial_rx)
        self._rx_cv = threading.Condition()
        self.tx = bytearray()
        self.tx_frames: list[tuple[int, bytes]] = []
        self._tx_parse_buf = bytearray()
        self._closed = False
        self._handshake_done = False
        self.on_client_frame = None

    def push_rx(self, data: bytes) -> None:
        with self._rx_cv:
            self._rx.extend(data)
            self._rx_cv.notify_all()

    def recv(self, n: int) -> bytes:
        with self._rx_cv:
            while not self._rx and not self._closed:
                self._rx_cv.wait(timeout=1.0)
            if not self._rx:
                return b""
            out = bytes(self._rx[:n])
            del self._rx[:n]
            return out

    def sendall(self, data: bytes) -> None:
        self.tx.extend(data)
        self._tx_parse_buf.extend(data)
        if not self._handshake_done:
            if b"\r\n\r\n" not in self._tx_parse_buf:
                return
            end = self._tx_parse_buf.index(b"\r\n\r\n") + 4
            del self._tx_parse_buf[:end]
            self._handshake_done = True

        while len(self._tx_parse_buf) >= 2:
            b0, b1 = self._tx_parse_buf[0], self._tx_parse_buf[1]
            opcode, masked, length = b0 & 0x0F, b1 >> 7, b1 & 0x7F
            pos = 2
            if length == 126:
                if len(self._tx_parse_buf) < 4:
                    break
                length = struct.unpack("!H", self._tx_parse_buf[2:4])[0]
                pos = 4
            elif length == 127:
                if len(self._tx_parse_buf) < 10:
                    break
                length = struct.unpack("!Q", self._tx_parse_buf[2:10])[0]
                pos = 10
            mask = bytes(self._tx_parse_buf[pos : pos + 4]) if masked else b""
            pos += 4 if masked else 0
            if len(self._tx_parse_buf) < pos + length:
                break
            payload = bytes(self._tx_parse_buf[pos : pos + length])
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            del self._tx_parse_buf[: pos + length]
            self.tx_frames.append((opcode, payload))
            if self.on_client_frame:
                self.on_client_frame(opcode, payload)

    def shutdown(self, _how: int) -> None:
        self.close()

    def close(self) -> None:
        with self._rx_cv:
            self._closed = True
            self._rx_cv.notify_all()

    def settimeout(self, _t) -> None:
        pass


class TestHistoryConfig(unittest.TestCase):
    def test_history_load_record_and_atomic_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist_file = Path(tmp) / "sticker_history.json"
            with patch.object(config, "HISTORY_FILE", hist_file):
                self.assertEqual(config.load_history(), {"scraped": [], "sent": []})
                config.record_history("scraped", ["aaa", "bbb", "aaa"])
                config.record_history("sent", ["aaa"])
                data = config.load_history()
                self.assertEqual(data["scraped"], ["aaa", "bbb"])
                self.assertEqual(data["sent"], ["aaa"])

            # 模拟 Windows 杀毒/索引器短暂 PermissionError 后重试成功
            target = Path(tmp) / "retry.json"
            orig_replace = Path.replace
            calls = {"n": 0}

            def flaky_replace(self_p, dst):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("file locked")
                return orig_replace(self_p, dst)

            with patch.object(Path, "replace", flaky_replace), patch.object(config.time, "sleep"):
                config.atomic_write(target, '{"ok": true}')
            self.assertEqual(calls["n"], 3)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')

            bin_target = Path(tmp) / "bin.dat"
            config.atomic_write(bin_target, b"\x01\x02\x03")
            self.assertEqual(bin_target.read_bytes(), b"\x01\x02\x03")


class TestCDPClient(unittest.TestCase):
    def test_handshake_trailing_bytes_fragmentation_ping_and_rpc(self):
        events: list[tuple[str, dict, str | None]] = []
        event_msg = json.dumps({"method": "Network.test", "params": {"n": 1}, "sessionId": "s1"}).encode("utf-8")
        handshake_and_trailing = (
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n"
            + _ws_server_frame(0x1, event_msg)
        )
        sock = _FakeWebSocket(handshake_and_trailing)

        def on_client(opcode: int, payload: bytes):
            if opcode != 0x1:
                return
            req = json.loads(payload.decode("utf-8"))
            if req.get("method") == "Echo.large":
                # 16 位扩展长度 + 分片续传帧 + Ping 心跳
                big_json = json.dumps({"id": req["id"], "result": {"data": "x" * 300}}).encode("utf-8")
                mid = len(big_json) // 2
                sock.push_rx(_ws_server_frame(0x9, b"ping"))
                sock.push_rx(_ws_server_frame(0x1, big_json[:mid], fin=0))
                sock.push_rx(_ws_server_frame(0x0, big_json[mid:], fin=1))

        sock.on_client_frame = on_client
        client = _CDPClient("ws://127.0.0.1:9222/devtools/browser/test", on_event=lambda m, p, s: events.append((m, p, s)), sock=sock)
        try:
            res = client.send("Echo.large", timeout=3.0)
            self.assertEqual(len(res["data"]), 300)
            self.assertIn(("Network.test", {"n": 1}, "s1"), events)
            self.assertTrue(any(op == 0xA and pl == b"ping" for op, pl in sock.tx_frames))
        finally:
            client.close()


class TestScraper(unittest.TestCase):
    def test_cdp_eval_scripts_are_invoked_iifes(self):
        for name, js in (("_EXTRACT_JS", douyin_scraper._EXTRACT_JS), ("_DUMP_JS", douyin_scraper._DUMP_JS)):
            stripped = js.strip()
            self.assertTrue(stripped.startswith("(() =>"), f"{name} must start with '(() =>'")
            self.assertTrue(stripped.endswith("})()"), f"{name} must end with '}})()'")

        captured_exprs: list[str] = []
        scraper = DouyinStickerScraper(on_progress=lambda _: None)

        def fake_eval(_sid: str, expr: str, timeout: float = 15.0):
            captured_exprs.append(expr)
            return "https://www.douyin.com/" if expr == "location.href" else True

        with patch.object(scraper, "_evaluate", side_effect=fake_eval):
            self.assertTrue(scraper._is_logged_in("s1"))
        self.assertEqual(len(captured_exprs), 2)
        dom_expr = captured_exprs[1].strip()
        self.assertTrue(dom_expr.startswith("(() =>"))
        self.assertTrue(dom_expr.endswith("})()"))

    def test_strict_url_filtering(self):
        self.assertFalse(DouyinStickerScraper._is_strict_emoticon_url("https://p3-pc-sign.douyinpic.com/tos-cn-i-0813/video_cover.webp"))
        self.assertFalse(DouyinStickerScraper._is_strict_emoticon_url("https://p3-aweme-im-img.byteimg.com/tos-cn-i-7lppr0tkux/018fca01~tplv-circle-head-img-web.webp"))
        self.assertFalse(DouyinStickerScraper._is_sticker_url("https://p3-pc-weboff.byteimg.com/tos-cn-i-9r5gewecjs/emblem.png"))
        self.assertTrue(DouyinStickerScraper._is_strict_emoticon_url("https://p3-aweme-im-img.byteimg.com/tos-cn-i-7lppr0tkux/emoticon_123.webp"))
        self.assertTrue(DouyinStickerScraper._is_strict_emoticon_url("https://p9-im-emoticon.byteimg.com/tos-cn-i-123/sticker.awebp"))

    def test_open_edge_tolerates_windows_launcher_exit_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "edge_profile"
            port_file = profile_dir / "cdp_port.txt"
            proc = MagicMock()
            proc.poll.return_value = 0

            cdp_calls: list[tuple[str, dict | None, str | None]] = []

            class _StubCDP:
                def __init__(self, _ws_url: str, on_event=None):
                    self.on_event = on_event

                def send(self, method: str, params=None, session_id=None, timeout=15.0):
                    cdp_calls.append((method, params, session_id))
                    if method == "Target.getTargets":
                        return {"targetInfos": [{"targetId": "t1", "type": "page", "url": "https://www.douyin.com/"}]}
                    if method == "Target.attachToTarget":
                        return {"sessionId": "sid-1"}
                    return {}

                def close(self):
                    pass

            scraper = DouyinStickerScraper(on_progress=lambda _: None)
            with (
                patch.object(config, "EDGE_PROFILE_DIR", profile_dir),
                patch.object(config, "CDP_PORT_FILE", port_file),
                patch("douyin_scraper._pick_free_port", return_value=23456),
                patch("douyin_scraper.subprocess.Popen", return_value=proc) as mock_popen,
                patch("douyin_scraper.time.sleep"),
                patch("douyin_scraper._cdp_http_get", side_effect=[None, None, {"webSocketDebuggerUrl": "ws://127.0.0.1:23456/b"}]),
                patch("douyin_scraper._CDPClient", _StubCDP),
                patch.object(scraper, "_find_alive_port", return_value=None),
            ):
                ok = scraper.open_edge()

            self.assertTrue(ok)
            self.assertIn("--remote-allow-origins=*", mock_popen.call_args.args[0])
            self.assertIn(("Target.attachToTarget", {"targetId": "t1", "flatten": True}, None), cdp_calls)
            self.assertIn(("Network.enable", None, "sid-1"), cdp_calls)
            scraper.close()

    def test_open_edge_fails_on_nonzero_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "edge_profile"
            port_file = profile_dir / "cdp_port.txt"
            proc = MagicMock()
            proc.poll.return_value = 1
            logs: list[str] = []
            scraper = DouyinStickerScraper(on_progress=logs.append)
            with (
                patch.object(config, "EDGE_PROFILE_DIR", profile_dir),
                patch.object(config, "CDP_PORT_FILE", port_file),
                patch("douyin_scraper._pick_free_port", return_value=23457),
                patch("douyin_scraper.subprocess.Popen", return_value=proc),
                patch("douyin_scraper.time.sleep"),
                patch("douyin_scraper._cdp_http_get", return_value=None) as mock_get,
                patch.object(scraper, "_find_alive_port", return_value=None),
            ):
                ok = scraper.open_edge()

            self.assertFalse(ok)
            self.assertEqual(mock_get.call_count, 6)
            self.assertTrue(any("code=1" in m for m in logs))

    def test_cdp_http_get_disables_proxy(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/x"}
        with patch("douyin_scraper.httpx.get", return_value=resp) as mock_get:
            info = douyin_scraper._cdp_http_get(9222, "/json/version")
        self.assertIsNotNone(info)
        self.assertIs(mock_get.call_args.kwargs.get("trust_env"), False)

    def test_strict_panel_gate_uses_real_network_map(self):
        scraper = DouyinStickerScraper(on_progress=lambda _: None)
        u_cached = "https://p9-im-emoticon.byteimg.com/tos-cn-i-123/emoticon_cached.webp"
        scraper._record_network_url(u_cached)
        with (
            patch.object(scraper, "_get_active_session", return_value=("s1", "https://www.douyin.com/")),
            patch.object(scraper, "_is_logged_in", return_value=True),
            patch.object(scraper, "_extract_sticker_urls", return_value=(None, {})),
        ):
            urls = scraper.scrape_from_chat_panel()
        self.assertEqual(urls, [])
        self.assertFalse(scraper.last_panel_detected)

    def test_dual_quality_urls_and_no_mutation(self):
        prev_u = "https://p3-im-emoticon.byteimg.com/tos-cn-i-abc/id1~tplv-resize:100:100.webp?x-signature=AAA"
        hd_u = "https://p9-im-emoticon.byteimg.com/tos-cn-i-abc/id1~tplv-ori.gif?x-signature=BBB"
        scraper = DouyinStickerScraper(on_progress=lambda _: None)
        scraper._record_network_url(prev_u)
        scraper._record_network_url(hd_u)
        key = DouyinStickerScraper._sticker_dedup_key(prev_u)
        self.assertEqual(scraper._network_url_by_key[key], hd_u)
        self.assertEqual(scraper._network_preview_by_key[key], prev_u)

        # 无关官方包不会混入面板结果，且命中面板的表情自动升级为真实签名高清 URL
        scraper._record_network_url("https://p9-im-emoticon.byteimg.com/tos-cn-i-other/pack_1.webp")
        with (
            patch.object(scraper, "_get_active_session", return_value=("s1", "https://www.douyin.com/")),
            patch.object(scraper, "_is_logged_in", return_value=True),
            patch.object(scraper, "_extract_sticker_urls", return_value=([prev_u], {"method": "grid_cdn"})),
        ):
            urls = scraper.scrape_from_chat_panel()
        self.assertEqual(urls, [hd_u])

    def test_retry_and_non_empty_error_log(self):
        logs: list[str] = []
        scraper = DouyinStickerScraper(on_progress=logs.append)
        ok_resp = MagicMock(status_code=200, content=b"ok", headers={})
        client = MagicMock()
        client.get.side_effect = [httpx.ReadTimeout(""), ok_resp]
        with patch("douyin_scraper._sleep_cancelable", return_value=False):
            got = scraper._http_get_with_retry(client, "https://example.com/a.webp")
        self.assertIs(got, ok_resp)
        self.assertEqual(client.get.call_count, 2)

        client.get.side_effect = httpx.ReadTimeout("")
        with patch("douyin_scraper._sleep_cancelable", return_value=False):
            got2 = scraper._http_get_with_retry(client, "https://example.com/b.webp", retries=2)
        self.assertIsNone(got2)
        self.assertTrue(any("ReadTimeout" in msg for msg in logs))

    def test_previews_download_move_md5_dedup_and_unified_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_dir, p_dir, t_dir = root / "stickers", root / "previews", root / "thumbs"
            hist = root / "history.json"
            ok_webp = _make_image_bytes((180, 180), "WEBP")
            big_webp = _make_image_bytes((1600, 1600), "WEBP")
            u1 = "https://p9-im-emoticon.byteimg.com/tos-cn-i-a/one.webp"
            u2 = "https://p9-im-emoticon.byteimg.com/tos-cn-i-b/two.webp"
            u_big = "https://p9-im-emoticon.byteimg.com/tos-cn-i-c/big.webp"

            def fake_get(url: str):
                r = MagicMock(status_code=200, headers={"content-type": "image/webp"})
                r.content = big_webp if "big" in url else ok_webp
                return r

            mock_client = MagicMock()
            mock_client.__enter__.return_value = mock_client
            mock_client.__exit__.return_value = None
            mock_client.get.side_effect = fake_get

            scraper = DouyinStickerScraper(on_progress=lambda _: None)
            with (
                patch.object(config, "STICKER_DIR", s_dir),
                patch.object(config, "PREVIEW_DIR", p_dir),
                patch.object(config, "THUMBS_DIR", t_dir),
                patch.object(config, "HISTORY_FILE", hist),
                patch("douyin_scraper.httpx.Client", return_value=mock_client),
            ):
                previews = scraper.fetch_previews([u1, u_big])
                self.assertIn(u1, previews)
                self.assertNotIn(u_big, previews)
                with Image.open(previews[u1]) as thumb_im:
                    self.assertEqual(thumb_im.size, (64, 64))
                self.assertEqual(len(list(p_dir.glob("*.webp"))), 1)

                # 先用已取消事件调用一次抓取（模拟停止按钮），再清空事件后下载仍应正常工作
                ev = threading.Event()
                ev.set()
                self.assertEqual(scraper.download_stickers([u1], cancel_event=ev), [])
                ev.clear()

                paths = scraper.download_stickers([u1, u2], cancel_event=ev)
                self.assertEqual(len(paths), 1)
                self.assertTrue(paths[0].exists())
                # 预览文件被 move 到 STICKER_DIR，不留双倍大文件
                self.assertEqual(len(list(p_dir.glob("*.webp"))), 0)
                self.assertEqual(config.load_history()["scraped"], [paths[0].stem])


class TestStickerConverter(unittest.TestCase):
    def test_static_disguised_animated_passthrough_cache_and_wx_stem(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir, out_dir = Path(tmp) / "src", Path(tmp) / "out"
            src_dir.mkdir()

            static_png = src_dir / "static_alpha.png"
            static_png.write_bytes(_make_image_bytes((200, 200), "PNG"))
            fake_gif = src_dir / "disguised.gif"
            fake_gif.write_bytes(_make_image_bytes((160, 160), "WEBP"))
            anim_webp = src_dir / "anim40.webp"
            anim_webp.write_bytes(_make_image_bytes((240, 240), "WEBP", animated=True, frames=40))
            good_gif = src_dir / "wx_already.gif"
            good_gif.write_bytes(_make_image_bytes((120, 120), "GIF", animated=True, frames=5))

            p1, m1 = convert_for_wechat(static_png, out_dir, force=True)
            self.assertIsNotNone(p1)
            self.assertFalse(m1["animated"])
            with Image.open(p1) as im1:
                self.assertEqual(im1.format, "GIF")
                self.assertIn("transparency", im1.info)

            # 静态缓存命中必须准确返回 animated=False
            p1c, m1c = convert_for_wechat(static_png, out_dir, force=False)
            self.assertEqual(p1c, p1)
            self.assertTrue(m1c["cached"])
            self.assertFalse(m1c["animated"])

            p2, _ = convert_for_wechat(fake_gif, out_dir, force=True)
            self.assertEqual(p2.suffix, ".gif")

            p3, m3 = convert_for_wechat(
                anim_webp, out_dir,
                max_size=config.PRESET_COMPAT["max_size"],
                max_dim=config.PRESET_COMPAT["max_dim"],
                force=True,
            )
            self.assertTrue(m3["animated"])
            self.assertLessEqual(p3.stat().st_size, config.PRESET_COMPAT["max_size"])
            with Image.open(p3) as im3:
                self.assertGreaterEqual(getattr(im3, "n_frames", 1), 15)

            # 合规 GIF 零编码直通 + wx_ 前缀不叠加
            with patch.object(sticker_converter, "_save_gif_bytes", side_effect=AssertionError("should passthrough")):
                p4, m4 = convert_for_wechat(good_gif, out_dir, force=True)
            self.assertEqual(p4.name, "wx_already.gif")
            self.assertTrue(m4["animated"])

            # 取消时不产生目标文件或 .tmp 残余
            cancel_out = Path(tmp) / "cancel_out"
            ev = threading.Event()
            ev.set()
            res, stats = batch_convert([static_png, anim_webp], cancel_out, force=True, cancel_event=ev, on_progress=lambda _: None)
            self.assertTrue(stats["cancelled"])
            self.assertEqual(res, [])
            self.assertEqual(list(cancel_out.glob("*")), [])


class TestWeChatSender(unittest.TestCase):
    def test_input_struct_size_and_hdrop_bytes(self):
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(wechat_sender.INPUT), expected)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "中文表情.gif"
            p.write_bytes(b"GIF89a")
            raw = wechat_sender._build_hdrop_bytes(p)
            self.assertEqual(struct.unpack("<IiiII", raw[:20]), (20, 0, 0, 0, 1))
            self.assertEqual(raw[20:-4].decode("utf-16-le"), str(p.resolve()))

    def test_find_wechat_window_checks_process_name(self):
        windows = {
            1: (True, "微信网页版 - Edge", "Chrome_WidgetWin_1", "msedge.exe"),
            2: (True, "微信表情目录", "CabinetWClass", "explorer.exe"),
            3: (True, "微信", "Qt51514QWindowIcon", "weixin.exe"),
        }

        def fake_enum(cb, _lp):
            for hwnd in windows:
                if not cb(hwnd, 0):
                    break
            return True

        with (
            patch.object(wechat_sender.user32, "EnumWindows", side_effect=fake_enum),
            patch.object(wechat_sender.user32, "IsWindowVisible", side_effect=lambda h: windows[h][0]),
            patch("wechat_sender._get_window_text", side_effect=lambda h: windows[h][1]),
            patch("wechat_sender._get_class_name", side_effect=lambda h: windows[h][2]),
            patch("wechat_sender._get_process_basename", side_effect=lambda h: windows[h][3]),
        ):
            self.assertEqual(wechat_sender.find_wechat_window(), 3)

    def test_focus_loss_aborts_without_pasting_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            f1 = Path(tmp) / "wx_h1.gif"
            f1.write_bytes(b"GIF89a")
            ev = threading.Event()
            msgs: list[str] = []

            with (
                patch("wechat_sender.find_wechat_window", return_value=123),
                patch("wechat_sender.focus_wechat_window", return_value=True),
                patch.object(wechat_sender.user32, "GetForegroundWindow", return_value=999),
                patch("wechat_sender.copy_file_to_clipboard"),
                patch("wechat_sender._press_ctrl_v") as mock_v,
                patch("wechat_sender._press_enter") as mock_enter,
                patch("wechat_sender._sleep_interruptible", return_value=False),
            ):
                count = wechat_sender.send_stickers_to_wechat([f1], send_delay=0.0, cancel_event=ev, on_progress=msgs.append)
            self.assertEqual(count, 0)
            self.assertEqual(mock_v.call_count, 0)
            self.assertEqual(mock_enter.call_count, 0)
            self.assertTrue(any("失去焦点" in m for m in msgs))

            ev.set()
            with (
                patch("wechat_sender.find_wechat_window", return_value=123),
                patch("wechat_sender.focus_wechat_window", return_value=True),
                patch("wechat_sender.copy_file_to_clipboard") as mock_clip,
            ):
                self.assertEqual(wechat_sender.send_stickers_to_wechat([f1], cancel_event=ev, on_progress=lambda _: None), 0)
            self.assertEqual(mock_clip.call_count, 0)


if __name__ == "__main__":
    unittest.main()
