"""
抖音表情包 → 微信我的表情
主程序入口（GUI 模式）
"""
import asyncio
import logging
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from PIL import Image, ImageTk

import config

logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(config.PROJECT_DIR / "app.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# httpx 逐条请求日志会淹没运行日志并拖慢 I/O
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

THUMB_SIZE = 64
GRID_COLS = 10
SELECTED_BG = "#37b24d"
UNSELECTED_BG = "#ffffff"

GUIDE_START = "第 1 步：点「1. 打开浏览器」，在弹出的 Edge 里扫码登录抖音（登录态会记住，下次免登录）"
GUIDE_EDGE = (
    "第 2 步（在弹出的 Edge 窗口里做）：\n"
    "1. 点进「消息」，打开任意一个对话\n"
    "2. 点输入框旁的表情按钮\n"
    "3. 切到「收藏 / 红心」表情页\n"
    "4. 手动往下一直滑到底，再滑回顶部，把表情全部加载出来\n"
    "做完回到本窗口点「2. 开始抓取」"
)
GUIDE_SENDING = "正在发送到电脑版微信，请勿操作鼠标和键盘。\n想中断就点「停止」或按 ESC。"


class StickerTransferApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("抖音表情包 → 微信我的表情")
        self.root.geometry("920x780")
        self.root.minsize(900, 700)
        self.root.resizable(True, True)

        self.candidates: list[dict] = []
        self._scrape_count: int | None = None
        self._thumb_refs: list[ImageTk.PhotoImage] = []
        self._cells: list[tuple[tk.Frame, tk.Label, tk.Label]] = []
        self.is_running = False
        self.scraper = None
        self._cancel_event = threading.Event()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._show_welcome()

    def _show_welcome(self):
        """在日志区展示简洁引导、历史统计和本地已有表情统计"""
        self._log("欢迎使用「抖音表情包 → 微信我的表情」（电脑版微信直发，无需连接手机）")
        self._log("快速上手：1) 点「打开浏览器」扫码登录抖音 → 2) 点进「消息」打开任意一个对话 → 点表情按钮 → 切到收藏表情页并手动滑到底 → 点「开始抓取」→ 3) 在下方勾选想要的表情 → 4) 打开电脑微信聊天窗口点「发送到电脑微信」")
        hist = config.load_history()
        if hist["scraped"] or hist["sent"]:
            self._log(
                f"历史记录：已下载 {len(hist['scraped'])} 个，已发送 {len(hist['sent'])} 个"
                "（会在缩略图下方标「已下载 / 已发送」，仍然可以重复选择）"
            )
        if config.STICKER_DIR.exists():
            existing = [
                p for p in config.STICKER_DIR.iterdir()
                if p.is_file() and not p.name.startswith("wx_")
            ]
            if existing:
                self._log(f"检测到本地 downloaded_stickers/ 已有 {len(existing)} 个原始表情，可直接点「手动选择本地表情包」进行转换或发送。")

    def _open_dir(self, path: Path):
        """安全打开本地目录"""
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))
        except Exception as e:
            self._log(f"无法打开目录 {path}: {e}")

    def _ensure_loop(self):
        """确保后台事件循环在运行"""
        if self._loop and self._loop.is_running():
            return
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._loop.run_forever, daemon=True
        )
        self._loop_thread.start()

    def _run_async(self, coro, timeout: float | None = None):
        """从工作线程提交协程到后台事件循环"""
        self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def _build_ui(self):
        tk.Label(
            self.root,
            text="抖音喜欢表情包 → 电脑版微信我的表情",
            font=("Microsoft YaHei", 14, "bold"),
        ).pack(pady=8)

        tk.Label(
            self.root,
            text="步骤：打开浏览器 → 点进消息打开一个对话 → 表情按钮 → 收藏表情页并手动滑到底 → 开始抓取 → 勾选 → 发送到电脑微信",
            font=("Microsoft YaHei", 9),
            fg="gray",
        ).pack(pady=(0, 5))

        guide_frame = tk.LabelFrame(self.root, text="下一步", font=("Microsoft YaHei", 10))
        guide_frame.pack(fill=tk.X, padx=20, pady=(0, 6))
        self.guide_var = tk.StringVar(value=GUIDE_START)
        tk.Label(
            guide_frame,
            textvariable=self.guide_var,
            font=("Microsoft YaHei", 10),
            justify=tk.LEFT,
            anchor="w",
            bg="#fff8e1",
            padx=8,
            pady=6,
        ).pack(fill=tk.X)

        btn_frame = tk.Frame(self.root)
        btn_frame.pack(pady=5, fill=tk.X, padx=20)

        self.btn_open = tk.Button(
            btn_frame,
            text="1. 打开浏览器",
            font=("Microsoft YaHei", 11),
            width=14,
            height=2,
            command=self._start_open_browser,
        )
        self.btn_open.pack(side=tk.LEFT, padx=3)

        self.btn_scrape = tk.Button(
            btn_frame,
            text="2. 开始抓取",
            font=("Microsoft YaHei", 11),
            width=14,
            height=2,
            command=self._start_scrape,
            state=tk.DISABLED,
        )
        self.btn_scrape.pack(side=tk.LEFT, padx=3)

        self.btn_convert = tk.Button(
            btn_frame,
            text="仅转换选中",
            font=("Microsoft YaHei", 11),
            width=12,
            height=2,
            command=self._start_convert_only,
            state=tk.DISABLED,
        )
        self.btn_convert.pack(side=tk.LEFT, padx=3)

        self.btn_send = tk.Button(
            btn_frame,
            text="3. 发送到电脑微信",
            font=("Microsoft YaHei", 11),
            width=16,
            height=2,
            command=self._start_send_wechat,
            state=tk.DISABLED,
        )
        self.btn_send.pack(side=tk.LEFT, padx=3)

        self.btn_stop = tk.Button(
            btn_frame,
            text="停止",
            font=("Microsoft YaHei", 11, "bold"),
            fg="red",
            width=8,
            height=2,
            command=self._request_stop,
            state=tk.DISABLED,
        )
        self.btn_stop.pack(side=tk.LEFT, padx=3)

        # 选项栏：画质预设、抓取上限、强制重转
        opt_frame = tk.Frame(self.root)
        opt_frame.pack(pady=4, fill=tk.X, padx=20)

        tk.Label(opt_frame, text="压缩预设:", font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
        self.preset_var = tk.StringVar(value=config.PRESET_HD["label"])
        self.preset_combo = ttk.Combobox(
            opt_frame,
            textvariable=self.preset_var,
            values=[config.PRESET_HD["label"], config.PRESET_COMPAT["label"]],
            state="readonly",
            width=22,
        )
        self.preset_combo.pack(side=tk.LEFT, padx=(4, 10))

        tk.Label(opt_frame, text="抓取上限(0=全部):", font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
        self.limit_var = tk.StringVar(value=str(config.DEFAULT_SCRAPE_LIMIT))
        self.limit_spin = tk.Spinbox(
            opt_frame,
            from_=0,
            to=999,
            width=5,
            textvariable=self.limit_var,
            font=("Microsoft YaHei", 9),
        )
        self.limit_spin.pack(side=tk.LEFT, padx=(4, 10))

        self.force_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            opt_frame,
            text="强制重新转换",
            variable=self.force_var,
            font=("Microsoft YaHei", 9),
        ).pack(side=tk.LEFT, padx=4)

        debug_frame = tk.Frame(self.root)
        debug_frame.pack(pady=2, fill=tk.X, padx=20)
        self.btn_debug = tk.Button(
            debug_frame,
            text="页面诊断",
            font=("Microsoft YaHei", 9),
            width=12,
            command=self._start_debug,
            state=tk.DISABLED,
        )
        self.btn_debug.pack(side=tk.LEFT)
        tk.Label(
            debug_frame,
            text="(抓取前请先在表情面板里手动滑到底把表情全部加载出来；如识别失败可点此 dump 页面结构；发送期间可按 ESC 中断)",
            font=("Microsoft YaHei", 8),
            fg="gray",
        ).pack(side=tk.LEFT, padx=5)

        ttk.Separator(self.root, orient="horizontal").pack(fill=tk.X, padx=20, pady=5)

        self._build_selection_ui()

        status_frame = tk.Frame(self.root)
        status_frame.pack(fill=tk.X, padx=20)
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(status_frame, text="状态:", font=("Microsoft YaHei", 10)).pack(side=tk.LEFT)
        tk.Label(status_frame, textvariable=self.status_var, font=("Microsoft YaHei", 10)).pack(
            side=tk.LEFT, padx=5
        )
        self.count_var = tk.StringVar(value="0 个表情包")
        tk.Label(
            status_frame,
            textvariable=self.count_var,
            font=("Microsoft YaHei", 10, "bold"),
            fg="blue",
        ).pack(side=tk.RIGHT)

        self.progress = ttk.Progressbar(self.root, mode="indeterminate")
        self.progress.pack(fill=tk.X, padx=20, pady=5)

        log_frame = tk.LabelFrame(self.root, text="运行日志", font=("Microsoft YaHei", 10))
        log_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=5)
        self.log_text = scrolledtext.ScrolledText(
            log_frame, height=10, font=("Consolas", 9), state=tk.DISABLED
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        bottom = tk.Frame(self.root)
        bottom.pack(fill=tk.X, padx=20, pady=6)
        tk.Button(
            bottom,
            text="手动选择本地表情包",
            font=("Microsoft YaHei", 10),
            command=self._select_local,
        ).pack(side=tk.LEFT)
        tk.Button(
            bottom,
            text="打开下载目录",
            font=("Microsoft YaHei", 10),
            command=lambda: self._open_dir(config.STICKER_DIR),
        ).pack(side=tk.LEFT, padx=8)
        tk.Button(
            bottom,
            text="打开转换目录",
            font=("Microsoft YaHei", 10),
            command=lambda: self._open_dir(config.CONVERTED_DIR),
        ).pack(side=tk.LEFT, padx=2)
        tk.Button(
            bottom,
            text="断开浏览器",
            font=("Microsoft YaHei", 10),
            command=self._close_browser,
        ).pack(side=tk.LEFT, padx=6)
        tk.Button(
            bottom,
            text="清空下载与历史",
            font=("Microsoft YaHei", 10),
            command=self._clear_downloads,
        ).pack(side=tk.LEFT, padx=4)
        tk.Button(
            bottom,
            text="清空日志",
            font=("Microsoft YaHei", 10),
            command=self._clear_log,
        ).pack(side=tk.RIGHT)

    def _build_selection_ui(self):
        """候选表情勾选区：缩略图网格，点击切换选中"""
        sel_frame = tk.LabelFrame(
            self.root,
            text="选择要发送的表情包（点击选中/取消，绿色=已选；标「已下载 / 已发送」的以前处理过，可重复选）",
            font=("Microsoft YaHei", 10),
        )
        sel_frame.pack(fill=tk.BOTH, padx=20, pady=5)

        bar = tk.Frame(sel_frame)
        bar.pack(fill=tk.X, padx=5, pady=(3, 0))
        tk.Button(
            bar, text="全选", font=("Microsoft YaHei", 9), width=8,
            command=lambda: self._set_all_selection(True),
        ).pack(side=tk.LEFT)
        tk.Button(
            bar, text="取消全选", font=("Microsoft YaHei", 9), width=9,
            command=lambda: self._set_all_selection(False),
        ).pack(side=tk.LEFT, padx=4)
        tk.Button(
            bar, text="反选", font=("Microsoft YaHei", 9), width=8,
            command=self._invert_selection,
        ).pack(side=tk.LEFT)
        self.sel_count_var = tk.StringVar(value="尚未加载候选表情")
        tk.Label(
            bar,
            textvariable=self.sel_count_var,
            font=("Microsoft YaHei", 9, "bold"),
            fg="blue",
        ).pack(side=tk.RIGHT, padx=5)

        body = tk.Frame(sel_frame)
        body.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        self.sel_canvas = tk.Canvas(body, height=250, bg="white", highlightthickness=0)
        vsb = ttk.Scrollbar(body, orient=tk.VERTICAL, command=self.sel_canvas.yview)
        self.sel_canvas.configure(yscrollcommand=vsb.set)
        self.sel_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.sel_inner = tk.Frame(self.sel_canvas, bg="white")
        self._sel_window = self.sel_canvas.create_window(
            (0, 0), window=self.sel_inner, anchor="nw"
        )
        self.sel_inner.bind(
            "<Configure>",
            lambda _e: self.sel_canvas.configure(scrollregion=self.sel_canvas.bbox("all")),
        )
        self.sel_canvas.bind(
            "<Configure>",
            lambda e: self.sel_canvas.itemconfigure(self._sel_window, width=e.width),
        )
        self.sel_canvas.bind("<MouseWheel>", self._on_sel_wheel)
        self.sel_inner.bind("<MouseWheel>", self._on_sel_wheel)

    def _on_sel_wheel(self, event):
        self.sel_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _make_thumb(self, path: Path) -> ImageTk.PhotoImage | None:
        try:
            with Image.open(path) as im:
                frame = im.convert("RGBA")
            frame.thumbnail((THUMB_SIZE, THUMB_SIZE))
            base = Image.new("RGBA", frame.size, (255, 255, 255, 255))
            base.alpha_composite(frame)
            return ImageTk.PhotoImage(base.convert("RGB"))
        except Exception as e:
            logger.info(f"预览图生成失败 {path}: {e}")
            return None

    def _populate_selection_grid(self):
        for child in self.sel_inner.winfo_children():
            child.destroy()
        self._thumb_refs.clear()
        self._cells.clear()

        for idx, cand in enumerate(self.candidates):
            bg = SELECTED_BG if cand["selected"] else UNSELECTED_BG
            cell = tk.Frame(self.sel_inner, bg=bg, padx=4, pady=4, cursor="hand2")
            cell.grid(row=idx // GRID_COLS, column=idx % GRID_COLS, padx=2, pady=2)

            photo = self._make_thumb(cand["preview"])
            if photo is not None:
                self._thumb_refs.append(photo)
                lbl = tk.Label(cell, image=photo, bg=bg, cursor="hand2")
            else:
                lbl = tk.Label(cell, text="?", width=8, height=4, bg=bg, cursor="hand2")
            lbl.pack()

            tag_text = {"sent": "已发送", "scraped": "已下载"}.get(cand.get("status", ""), "")
            tag = tk.Label(
                cell,
                text=tag_text,
                font=("Microsoft YaHei", 7),
                bg=bg,
                fg="#555555",
                cursor="hand2",
            )
            tag.pack()

            self._cells.append((cell, lbl, tag))
            for widget in (cell, lbl, tag):
                widget.bind("<Button-1>", lambda _e, i=idx: self._toggle_candidate(i))
                widget.bind("<MouseWheel>", self._on_sel_wheel)

        self._update_selection_count()
        self.sel_canvas.yview_moveto(0)

    def _refresh_cell(self, idx: int):
        if idx >= len(self._cells):
            return
        cell, lbl, tag = self._cells[idx]
        bg = SELECTED_BG if self.candidates[idx]["selected"] else UNSELECTED_BG
        cell.config(bg=bg)
        lbl.config(bg=bg)
        tag.config(bg=bg)

    def _toggle_candidate(self, idx: int):
        self.candidates[idx]["selected"] = not self.candidates[idx]["selected"]
        self._refresh_cell(idx)
        self._update_selection_count()

    def _set_all_selection(self, value: bool):
        for idx, cand in enumerate(self.candidates):
            cand["selected"] = value
            self._refresh_cell(idx)
        self._update_selection_count()

    def _invert_selection(self):
        for idx, cand in enumerate(self.candidates):
            cand["selected"] = not cand["selected"]
            self._refresh_cell(idx)
        self._update_selection_count()

    def _selected_candidates(self) -> list[dict]:
        return [c for c in self.candidates if c["selected"]]

    def _set_guide(self, text: str):
        self.guide_var.set(text)

    def _refresh_guide(self):
        if self.is_running:
            return
        total = len(self.candidates)
        selected = sum(1 for c in self.candidates if c["selected"])
        if not total:
            self._set_guide(GUIDE_EDGE if self.scraper else GUIDE_START)
            return
        if selected:
            self._set_guide(
                f"已选 {selected} 个表情。\n"
                "第 4 步：先在电脑版微信里打开目标对话（推荐「文件传输助手」），再点「3. 发送到电脑微信」"
            )
            return
        if self._scrape_count is None:
            self._set_guide(
                f"已加载 {total} 个本地表情，点选要处理的，然后点「仅转换选中」或「3. 发送到电脑微信」"
            )
            return
        self._set_guide(
            f"本次抓到 {self._scrape_count} 个表情。如果比你在面板里看到的少，说明面板没滑到底：\n"
            "回 Edge 把面板再上下滑一遍，然后重新点「2. 开始抓取」。\n\n"
            "第 3 步：在下面的网格里点选要发的表情（点击选中，绿色 = 已选）"
        )

    def _update_selection_count(self):
        total = len(self.candidates)
        selected = sum(1 for c in self.candidates if c["selected"])
        self.sel_count_var.set(f"已选 {selected} / 共 {total} 个" if total else "尚未加载候选表情")
        self.count_var.set(f"已选 {selected}/{total} 个表情包")
        self._refresh_guide()

    def _get_selected_preset(self) -> dict:
        if self.preset_var.get() == config.PRESET_COMPAT["label"]:
            return config.PRESET_COMPAT
        return config.PRESET_HD

    def _get_scrape_limit(self) -> int:
        try:
            val = int(self.limit_var.get().strip() or "0")
            return max(0, val)
        except ValueError:
            self.limit_var.set("0")
            return 0

    def _log(self, msg: str):
        self.log_text.config(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)
        logger.info(msg)

    def _clear_log(self):
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _set_progress_pct(self, cur: int, total: int):
        self.progress.stop()
        self.progress.config(mode="determinate", maximum=max(1, total), value=cur)

    def _set_running(self, running: bool, determinate: bool = False):
        self.is_running = running
        self.btn_open.config(state=tk.NORMAL if (not running and not self.scraper) else tk.DISABLED)
        self.btn_scrape.config(state=tk.NORMAL if (not running and self.scraper) else tk.DISABLED)
        has_candidates = bool(self.candidates)
        self.btn_convert.config(state=tk.NORMAL if (not running and has_candidates) else tk.DISABLED)
        self.btn_send.config(state=tk.NORMAL if (not running and has_candidates) else tk.DISABLED)
        self.btn_debug.config(state=tk.NORMAL if (not running and self.scraper) else tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL if running else tk.DISABLED)
        if running:
            if determinate:
                self.progress.stop()
                self.progress.config(mode="determinate", maximum=100, value=0)
            else:
                self.progress.config(mode="indeterminate")
                self.progress.start(10)
        else:
            self.progress.stop()

    def _request_stop(self):
        """请求停止当前运行中的抓取、下载、转换或发送"""
        if not self.is_running:
            return
        self._cancel_event.set()
        if self.scraper:
            self.scraper.cancel()
        self.status_var.set("正在停止...")
        self._log("已请求停止当前任务，请稍候...")

    # ========== 1. 打开浏览器 ==========
    def _start_open_browser(self):
        if self.is_running:
            return
        self._set_running(True, determinate=False)
        self.status_var.set("正在连接 Edge 浏览器...")

        def run():
            try:
                from douyin_scraper import DouyinStickerScraper

                self.scraper = DouyinStickerScraper(
                    on_progress=lambda msg: self.root.after(0, self._log, msg),
                )
                ok = self._run_async(self.scraper.open_edge())
                if not ok:
                    self.scraper = None
                    self.root.after(0, self.status_var.set, "连接失败")
                else:
                    self.root.after(0, self.status_var.set, "已连接 Edge，等待操作")
                    self.root.after(0, self._set_guide, GUIDE_EDGE)
            except Exception as e:
                self.scraper = None
                self.root.after(0, self._log, f"错误: {e}")
                self.root.after(0, self.status_var.set, "连接失败")
            finally:
                self.root.after(0, self._set_running, False)

        threading.Thread(target=run, daemon=True).start()

    # ========== 2. 开始抓取（只收集候选 + 预览，不下载全部） ==========
    def _start_scrape(self):
        if self.is_running or not self.scraper:
            return
        self._cancel_event.clear()
        self.scraper.reset_cancel()
        max_count = self._get_scrape_limit()

        self._set_running(True, determinate=False)
        self.status_var.set("正在抓取表情包...")

        def run():
            try:
                self._run_async(self.scraper.scrape_from_chat_panel(max_count=max_count))
                if self._cancel_event.is_set():
                    self.root.after(0, self.status_var.set, "抓取已停止")
                    return

                if not self.scraper.last_panel_detected:
                    self.root.after(0, self.status_var.set, "未检测到表情面板，请先打开表情面板")
                    self.root.after(0, self._set_guide, GUIDE_EDGE)
                    self.root.after(
                        0,
                        lambda: messagebox.showwarning(
                            "未检测到表情面板",
                            "请先在浏览器中：\n"
                            "1. 点进「消息」，打开任意一个对话\n"
                            "2. 点输入框旁的表情按钮\n"
                            "3. 切换到「收藏 / 红心」表情页\n"
                            "4. 在面板里上下滑动，把表情全部加载出来\n\n"
                            "看到表情包后再点击「开始抓取」。",
                        ),
                    )
                    return

                urls = list(self.scraper.sticker_urls)
                if not urls:
                    self.root.after(0, self.status_var.set, "当前面板未发现可抓取的表情包")
                    return

                self.root.after(0, self.status_var.set, "正在加载表情预览...")
                previews = self._run_async(
                    self.scraper.fetch_previews(
                        urls,
                        on_progress_pct=lambda c, t: self.root.after(0, self._set_progress_pct, c, t),
                    )
                )

                from douyin_scraper import DouyinStickerScraper

                hist = config.load_history()
                sent_hashes = set(hist.get("sent", []))
                scraped_hashes = set(hist.get("scraped", []))
                candidates = []
                for u in urls:
                    preview = previews.get(u)
                    if preview is None:
                        continue
                    url_hash = DouyinStickerScraper._url_hash(u)
                    if url_hash in sent_hashes:
                        status = "sent"
                    elif url_hash in scraped_hashes:
                        status = "scraped"
                    else:
                        status = ""
                    candidates.append(
                        {"url": u, "path": None, "preview": preview, "selected": False, "status": status}
                    )
                self.candidates = candidates
                self._scrape_count = len(candidates)
                self.root.after(0, self._populate_selection_grid)

                if self._cancel_event.is_set():
                    self.root.after(0, self.status_var.set, f"已停止（已加载 {len(candidates)} 个候选）")
                else:
                    self.root.after(
                        0,
                        self._log,
                        f"已加载 {len(candidates)} 个候选表情，请在上方勾选后转换或发送",
                    )
                    self.root.after(0, self.status_var.set, "请勾选想要的表情包")
            except Exception as e:
                self.root.after(0, self._log, f"错误: {e}")
                self.root.after(0, self.status_var.set, "抓取失败")
            finally:
                self.root.after(0, self._set_running, False)

        threading.Thread(target=run, daemon=True).start()

    def _resolve_selected_paths(self, selected: list[dict]) -> list[Path]:
        """下载选中的远程表情并与选中的本地文件合并（需在工作线程中调用）"""
        local = [c["path"] for c in selected if c["path"] is not None]
        urls = [c["url"] for c in selected if c["url"]]
        if not urls:
            return local
        if not self.scraper:
            raise RuntimeError("浏览器连接已断开，无法下载选中的表情；请重新「打开浏览器」后再试")
        self._run_async(
            self.scraper.download_stickers(
                urls=urls,
                on_progress_pct=lambda c, t: self.root.after(0, self._set_progress_pct, c, t),
            )
        )
        return [*local, *self.scraper.sticker_paths]

    # ========== 仅转换选中 ==========
    def _start_convert_only(self):
        if self.is_running:
            return
        selected = self._selected_candidates()
        if not selected:
            messagebox.showinfo("提示", "请先在表情包网格中勾选要转换的表情。")
            return
        self._cancel_event.clear()
        preset = self._get_selected_preset()
        force = self.force_var.get()
        self._set_running(True, determinate=True)
        self.status_var.set("正在下载并转换选中的表情包...")

        def run():
            try:
                from sticker_converter import batch_convert

                paths = self._resolve_selected_paths(selected)
                if self._cancel_event.is_set():
                    self.root.after(0, self.status_var.set, "转换已停止")
                    return
                if not paths:
                    self.root.after(0, self._log, "选中的表情没有可转换的文件")
                    self.root.after(0, self.status_var.set, "转换取消")
                    return

                self.root.after(0, self._log, f"使用预设: {preset['label']}")
                converted, stats = batch_convert(
                    paths,
                    output_dir=config.CONVERTED_DIR,
                    max_size=preset["max_size"],
                    max_dim=preset["max_dim"],
                    force=force,
                    cancel_event=self._cancel_event,
                    on_progress=lambda msg: self.root.after(0, self._log, msg),
                    on_progress_pct=lambda c, t: self.root.after(0, self._set_progress_pct, c, t),
                )
                if stats.get("cancelled"):
                    self.root.after(0, self.status_var.set, f"转换已停止 ({len(converted)}/{stats['total']})")
                else:
                    self.root.after(
                        0,
                        self.status_var.set,
                        f"转换完成: {len(converted)}/{stats['total']} (输出目录: converted_stickers)",
                    )
            except Exception as e:
                self.root.after(0, self._log, f"错误: {e}")
                self.root.after(0, self.status_var.set, "转换失败")
            finally:
                self.root.after(0, self._set_running, False)

        threading.Thread(target=run, daemon=True).start()

    # ========== 3. 转换并发送选中项到电脑版微信 ==========
    def _start_send_wechat(self):
        if self.is_running:
            return
        selected = self._selected_candidates()
        if not selected:
            messagebox.showinfo("提示", "请先在表情包网格中勾选要发送的表情。")
            return
        if not messagebox.askokcancel(
            "确认发送",
            f"即将把 {len(selected)} 个表情发送到电脑版微信【当前打开的聊天窗口】。\n\n"
            "发送前请确认：\n"
            "1. 电脑版微信已打开，并且停在目标对话（推荐「文件传输助手」）\n"
            "2. 开始发送后请勿操作鼠标和键盘\n\n"
            "现在开始吗？",
        ):
            return
        self._cancel_event.clear()
        preset = self._get_selected_preset()
        force = self.force_var.get()
        self._set_running(True, determinate=True)
        self.status_var.set("正在下载并转换选中的表情包...")
        self._set_guide("正在下载并转换选中的表情，随后发送到电脑版微信…")

        def run():
            try:
                import wechat_sender
                from sticker_converter import batch_convert

                paths = self._resolve_selected_paths(selected)
                if self._cancel_event.is_set():
                    self.root.after(0, self.status_var.set, "发送已停止")
                    return
                if not paths:
                    self.root.after(0, self._log, "选中的表情没有可发送的文件")
                    self.root.after(0, self.status_var.set, "发送取消")
                    return

                self.root.after(0, self._log, f"正在转换表情包格式（{preset['label']}）...")
                converted, stats = batch_convert(
                    paths,
                    output_dir=config.CONVERTED_DIR,
                    max_size=preset["max_size"],
                    max_dim=preset["max_dim"],
                    force=force,
                    cancel_event=self._cancel_event,
                    on_progress=lambda msg: self.root.after(0, self._log, msg),
                    on_progress_pct=lambda c, t: self.root.after(0, self._set_progress_pct, c, t),
                )
                if self._cancel_event.is_set() or stats.get("cancelled"):
                    self.root.after(0, self.status_var.set, "发送已停止")
                    return
                if not converted:
                    self.root.after(0, self._log, "没有可发送的转换文件")
                    self.root.after(0, self.status_var.set, "发送取消")
                    return

                self.root.after(0, self.status_var.set, "正在发送到电脑微信（按 ESC 或点停止可中断）...")
                self.root.after(0, self._set_guide, GUIDE_SENDING)
                self.root.after(0, self._set_progress_pct, 0, len(converted))
                count = wechat_sender.send_stickers_to_wechat(
                    converted,
                    cancel_event=self._cancel_event,
                    on_progress=lambda msg: self.root.after(0, self._log, msg),
                    on_progress_pct=lambda c, t: self.root.after(0, self._set_progress_pct, c, t),
                    on_countdown=lambda n: self.root.after(
                        0, self.status_var.set, f"{n} 秒后开始发送，请勿操作鼠标和键盘"
                    ),
                    on_sent=lambda p: config.record_history("sent", [p.stem.removeprefix("wx_")]),
                )
                if self._cancel_event.is_set():
                    self.root.after(0, self.status_var.set, f"发送已停止（已发 {count} 个）")
                    self.root.after(0, self._set_guide, f"发送已停止，已发出 {count} 个。")
                else:
                    self.root.after(0, self.status_var.set, f"发送完成（共 {count} 个）")
                    self.root.after(
                        0,
                        self._set_guide,
                        f"发送完成，共 {count} 个。\n去微信聊天窗口里右键每张表情 →「添加到表情」。",
                    )
            except Exception as e:
                self.root.after(0, self._log, f"错误: {e}")
                self.root.after(0, self.status_var.set, "发送失败")
            finally:
                self.root.after(0, self._set_running, False)

        threading.Thread(target=run, daemon=True).start()

    # ========== 调试 ==========
    def _start_debug(self):
        if self.is_running or not self.scraper:
            return
        self._set_running(True, determinate=False)
        self.status_var.set("正在诊断页面...")

        def run():
            try:
                self._run_async(self.scraper.dump_page_structure())
                self.root.after(0, self.status_var.set, "诊断完成，结果保存在 page_dump.json")
            except Exception as e:
                self.root.after(0, self._log, f"诊断错误: {e}")
                self.root.after(0, self.status_var.set, "诊断失败")
            finally:
                self.root.after(0, self._set_running, False)

        threading.Thread(target=run, daemon=True).start()

    def _clear_downloads(self):
        """清空下载目录、预览缓存、转换目录和抓取/发送历史"""
        if self.is_running:
            messagebox.showinfo("提示", "请先点击「停止」再清空目录。")
            return
        if not messagebox.askyesno(
            "确认清空",
            "将删除 downloaded_stickers/、preview_cache/、converted_stickers/ 中的图片，"
            "并重置已抓取/已发送历史记录。\n确定继续吗？",
        ):
            return

        removed = 0
        locked: list[str] = []
        for folder in (config.STICKER_DIR, config.PREVIEW_DIR, config.CONVERTED_DIR):
            if not folder.exists():
                continue
            for item in folder.iterdir():
                if item.is_file():
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        locked.append(item.name)

        config.HISTORY_FILE.unlink(missing_ok=True)
        self.candidates = []
        self._scrape_count = None
        self._populate_selection_grid()
        self._set_running(self.is_running)
        self._log(f"已清理 {removed} 个文件并重置历史记录")
        if locked:
            self._log(f"有 {len(locked)} 个文件正被系统预览占用（如资源管理器 COM Surrogate），请关闭文件夹预览窗格后重试")

    def _select_local(self):
        if self.is_running:
            return
        files = filedialog.askopenfilenames(
            title="选择表情包图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.gif *.webp"), ("所有", "*.*")],
            initialdir=str(config.STICKER_DIR),
        )
        if not files:
            return
        self.candidates = [
            {"url": None, "path": Path(f), "preview": Path(f), "selected": True, "status": ""}
            for f in files
        ]
        self._scrape_count = None
        self._populate_selection_grid()
        self._set_running(self.is_running)
        self._log(f"已选择 {len(self.candidates)} 个本地文件（默认全选，可点击取消）")

    def _close_browser(self):
        if not self.scraper:
            return
        scraper = self.scraper
        self.scraper = None
        self._set_running(self.is_running)

        def cleanup():
            try:
                self._run_async(scraper.aclose(), timeout=5)
            except Exception:
                scraper.close()
            self.root.after(0, self._log, "已断开浏览器连接")

        threading.Thread(target=cleanup, daemon=True).start()

    def _on_close(self):
        """窗口关闭时优雅清理 Playwright 与事件循环，避免异步任务未销毁警告"""
        if self.scraper and self._loop and self._loop.is_running():
            try:
                self._run_async(self.scraper.aclose(), timeout=5)
            except Exception:
                self.scraper.close()
            self.scraper = None

        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread and self._loop_thread.is_alive():
            self._loop_thread.join(timeout=2)

        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    StickerTransferApp().run()
