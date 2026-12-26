"""
抖音表情包 → 微信我的表情
主程序入口（GUI 模式，零 asyncio / 虚拟化 Canvas 缩略图网格 / 统一取消事件）
"""
import logging
import math
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from PIL import Image, ImageTk

import config

logger = logging.getLogger(__name__)

THUMB_SIZE = 64
CELL_W = 84
CELL_H = 92
SELECTED_BG = "#37b24d"
UNSELECTED_BG = "#ffffff"

GUIDE_START = "第 1 步：点「1. 打开浏览器」，在弹出的 Edge 里扫码登录抖音（登录态会记住，下次免登录）"
GUIDE_EDGE = (
    "第 2 步（在弹出的 Edge 窗口里做）：\n"
    "1. 点进「消息」，打开任意对话 → 2. 点表情按钮 → 3. 切到「收藏 / 红心」页\n"
    "4. 手动滑到底再滑回顶部，把表情全部加载出来，然后回到本窗口点「2. 开始抓取」"
)
GUIDE_SENDING = "正在发送到电脑版微信，请勿操作鼠标和键盘。\n想中断就点「停止」或按 ESC。"


def _setup_logging() -> None:
    logging.basicConfig(
        level=config.LOG_LEVEL,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(config.APP_DIR / "app.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


class StickerTransferApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("抖音表情包 → 微信我的表情")
        self.root.geometry("920x780")
        self.root.minsize(900, 700)

        self.candidates: list[dict] = []
        self._scrape_count: int | None = None
        self._grid_cols = 10
        self._rendered: dict[int, tuple[int, int, int, ImageTk.PhotoImage | None]] = {}
        self.is_running = False
        self.scraper = None
        self._cancel_event = threading.Event()

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._show_welcome()

    # ========== UI 构建（数据驱动） ==========
    def _build_ui(self) -> None:
        tk.Label(self.root, text="抖音喜欢表情包 → 电脑版微信我的表情", font=("Microsoft YaHei", 14, "bold")).pack(pady=8)
        tk.Label(
            self.root,
            text="步骤：打开浏览器 → 消息对话 → 表情按钮 → 收藏页滑到底 → 开始抓取 → 勾选 → 发送到电脑微信",
            font=("Microsoft YaHei", 9),
            fg="gray",
        ).pack(pady=(0, 5))

        guide_frame = tk.LabelFrame(self.root, text="下一步", font=("Microsoft YaHei", 10))
        guide_frame.pack(fill=tk.X, padx=20, pady=(0, 6))
        self.guide_var = tk.StringVar(value=GUIDE_START)
        tk.Label(
            guide_frame, textvariable=self.guide_var, font=("Microsoft YaHei", 10),
            justify=tk.LEFT, anchor="w", bg="#fff8e1", padx=8, pady=6,
        ).pack(fill=tk.X)

        btn_frame = tk.Frame(self.root)
        btn_frame.pack(pady=5, fill=tk.X, padx=20)
        for attr, text, width, cmd, state, extra in (
            ("btn_open", "1. 打开浏览器", 14, self._start_open_browser, tk.NORMAL, {}),
            ("btn_scrape", "2. 开始抓取", 14, self._start_scrape, tk.DISABLED, {}),
            ("btn_convert", "仅转换选中", 12, self._start_convert_only, tk.DISABLED, {}),
            ("btn_send", "3. 发送到电脑微信", 16, self._start_send_wechat, tk.DISABLED, {}),
            ("btn_stop", "停止", 8, self._request_stop, tk.DISABLED, {"fg": "red", "font": ("Microsoft YaHei", 11, "bold")}),
        ):
            opts = {"font": ("Microsoft YaHei", 11), "width": width, "height": 2, "command": cmd, "state": state, **extra}
            btn = tk.Button(btn_frame, text=text, **opts)
            btn.pack(side=tk.LEFT, padx=3)
            setattr(self, attr, btn)

        opt_frame = tk.Frame(self.root)
        opt_frame.pack(pady=4, fill=tk.X, padx=20)
        tk.Label(opt_frame, text="压缩预设:", font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
        self.preset_var = tk.StringVar(value=config.PRESET_HD["label"])
        ttk.Combobox(
            opt_frame, textvariable=self.preset_var,
            values=[config.PRESET_HD["label"], config.PRESET_COMPAT["label"]],
            state="readonly", width=22,
        ).pack(side=tk.LEFT, padx=(4, 10))
        tk.Label(opt_frame, text="抓取上限(0=全部):", font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
        self.limit_var = tk.StringVar(value=str(config.DEFAULT_SCRAPE_LIMIT))
        tk.Spinbox(opt_frame, from_=0, to=999, width=5, textvariable=self.limit_var, font=("Microsoft YaHei", 9)).pack(side=tk.LEFT, padx=(4, 10))
        self.force_var = tk.BooleanVar(value=False)
        tk.Checkbutton(opt_frame, text="强制重新转换", variable=self.force_var, font=("Microsoft YaHei", 9)).pack(side=tk.LEFT, padx=4)

        debug_frame = tk.Frame(self.root)
        debug_frame.pack(pady=2, fill=tk.X, padx=20)
        self.btn_debug = tk.Button(debug_frame, text="页面诊断", font=("Microsoft YaHei", 9), width=12, command=self._start_debug, state=tk.DISABLED)
        self.btn_debug.pack(side=tk.LEFT)
        tk.Label(debug_frame, text="(抓取前请先滑到底加载全部表情；识别失败可点此导出 page_dump.json；发送中按 ESC 可中断)", font=("Microsoft YaHei", 8), fg="gray").pack(side=tk.LEFT, padx=5)

        ttk.Separator(self.root, orient="horizontal").pack(fill=tk.X, padx=20, pady=5)
        self._build_selection_ui()

        status_frame = tk.Frame(self.root)
        status_frame.pack(fill=tk.X, padx=20)
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(status_frame, text="状态:", font=("Microsoft YaHei", 10)).pack(side=tk.LEFT)
        tk.Label(status_frame, textvariable=self.status_var, font=("Microsoft YaHei", 10)).pack(side=tk.LEFT, padx=5)
        self.count_var = tk.StringVar(value="0 个表情包")
        tk.Label(status_frame, textvariable=self.count_var, font=("Microsoft YaHei", 10, "bold"), fg="blue").pack(side=tk.RIGHT)

        self.progress = ttk.Progressbar(self.root, mode="indeterminate")
        self.progress.pack(fill=tk.X, padx=20, pady=5)

        log_frame = tk.LabelFrame(self.root, text="运行日志", font=("Microsoft YaHei", 10))
        log_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=5)
        self.log_text = scrolledtext.ScrolledText(log_frame, height=10, font=("Consolas", 9), state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)

        bottom = tk.Frame(self.root)
        bottom.pack(fill=tk.X, padx=20, pady=6)
        for text, cmd, side, padx in (
            ("手动选择本地表情包", self._select_local, tk.LEFT, 0),
            ("打开下载目录", lambda: self._open_dir(config.STICKER_DIR), tk.LEFT, 8),
            ("打开转换目录", lambda: self._open_dir(config.CONVERTED_DIR), tk.LEFT, 2),
            ("断开浏览器", self._close_browser, tk.LEFT, 6),
            ("清空下载与历史", self._clear_downloads, tk.LEFT, 4),
            ("清空日志", self._clear_log, tk.RIGHT, 0),
        ):
            tk.Button(bottom, text=text, font=("Microsoft YaHei", 10), command=cmd).pack(side=side, padx=padx)

    def _build_selection_ui(self) -> None:
        sel_frame = tk.LabelFrame(
            self.root,
            text="选择要发送的表情包（点击切换，绿色=已选；标「已下载 / 已发送」的可重复选）",
            font=("Microsoft YaHei", 10),
        )
        sel_frame.pack(fill=tk.BOTH, padx=20, pady=5)

        bar = tk.Frame(sel_frame)
        bar.pack(fill=tk.X, padx=5, pady=(3, 0))
        for text, width, cmd in (
            ("全选", 8, lambda: self._bulk_select(True)),
            ("取消全选", 9, lambda: self._bulk_select(False)),
            ("反选", 8, self._invert_selection),
        ):
            tk.Button(bar, text=text, font=("Microsoft YaHei", 9), width=width, command=cmd).pack(side=tk.LEFT, padx=2)
        self.sel_count_var = tk.StringVar(value="尚未加载候选表情")
        tk.Label(bar, textvariable=self.sel_count_var, font=("Microsoft YaHei", 9, "bold"), fg="blue").pack(side=tk.RIGHT, padx=5)

        body = tk.Frame(sel_frame)
        body.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)
        self.sel_canvas = tk.Canvas(body, height=250, bg="white", highlightthickness=0, cursor="hand2")
        self._vsb = ttk.Scrollbar(body, orient=tk.VERTICAL, command=self._on_scrollbar)
        self.sel_canvas.configure(yscrollcommand=self._on_yscroll)
        self.sel_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.sel_canvas.bind("<Configure>", self._on_canvas_configure)
        self.sel_canvas.bind("<Button-1>", self._on_canvas_click)
        self.sel_canvas.bind("<MouseWheel>", self._on_sel_wheel)

    # ========== 虚拟化 Canvas 网格渲染 ==========
    def _on_yscroll(self, *args) -> None:
        self._vsb.set(*args)
        self._render_visible_rows()

    def _on_scrollbar(self, *args) -> None:
        self.sel_canvas.yview(*args)
        self._render_visible_rows()

    def _on_sel_wheel(self, event) -> None:
        if not self.candidates:
            return
        self.sel_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
        self._render_visible_rows()

    def _on_canvas_configure(self, event) -> None:
        new_cols = max(1, (event.width - 8) // CELL_W)
        if new_cols != self._grid_cols:
            self._grid_cols = new_cols
            self._clear_canvas_items()
            self._update_scrollregion()
        else:
            self._render_visible_rows()

    def _clear_canvas_items(self) -> None:
        self.sel_canvas.delete("all")
        self._rendered.clear()

    def _update_scrollregion(self) -> None:
        rows = math.ceil(len(self.candidates) / self._grid_cols) if self.candidates else 0
        self.sel_canvas.configure(scrollregion=(0, 0, self._grid_cols * CELL_W, rows * CELL_H))
        self._render_visible_rows()

    def _load_photo(self, path: Path) -> ImageTk.PhotoImage | None:
        try:
            with Image.open(path) as im:
                if max(im.size) > THUMB_SIZE or im.mode != "RGB":
                    rgba = im.convert("RGBA")
                    rgba.thumbnail((THUMB_SIZE, THUMB_SIZE))
                    base = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    base.alpha_composite(rgba)
                    img = base.convert("RGB")
                else:
                    img = im.copy()
            return ImageTk.PhotoImage(img)
        except Exception as e:
            logger.debug(f"预览图加载失败 {path}: {type(e).__name__}: {e}")
            return None

    def _render_visible_rows(self) -> None:
        total = len(self.candidates)
        if not total:
            return
        cols = self._grid_cols
        y0 = self.sel_canvas.canvasy(0)
        view_h = max(250, self.sel_canvas.winfo_height())
        first_row = max(0, int(y0 // CELL_H) - 2)
        last_row = int((y0 + view_h) // CELL_H) + 2
        first_idx = first_row * cols
        last_idx = min(total, (last_row + 1) * cols)
        visible = set(range(first_idx, last_idx))

        for idx in [i for i in self._rendered if i not in visible]:
            rect_id, img_id, text_id, _ = self._rendered.pop(idx)
            self.sel_canvas.delete(rect_id, img_id, text_id)

        for idx in range(first_idx, last_idx):
            if idx in self._rendered:
                continue
            cand = self.candidates[idx]
            x = (idx % cols) * CELL_W + 4
            y = (idx // cols) * CELL_H + 4
            bg = SELECTED_BG if cand["selected"] else UNSELECTED_BG
            rect_id = self.sel_canvas.create_rectangle(x, y, x + CELL_W - 8, y + CELL_H - 8, fill=bg, outline="#eaeaea")
            photo = self._load_photo(cand["preview"])
            cx = x + (CELL_W - 8) // 2
            if photo is not None:
                img_id = self.sel_canvas.create_image(cx, y + 36, image=photo)
            else:
                img_id = self.sel_canvas.create_text(cx, y + 36, text="?", fill="#777777")
            tag = {"sent": "已发送", "scraped": "已下载"}.get(cand.get("status", ""), "")
            text_id = self.sel_canvas.create_text(cx, y + 74, text=tag, font=("Microsoft YaHei", 7), fill="#222222")
            self._rendered[idx] = (rect_id, img_id, text_id, photo)

    def _on_canvas_click(self, event) -> None:
        if not self.candidates:
            return
        cx = int(self.sel_canvas.canvasx(event.x))
        cy = int(self.sel_canvas.canvasy(event.y))
        col, row = cx // CELL_W, cy // CELL_H
        if col < 0 or col >= self._grid_cols or row < 0:
            return
        idx = row * self._grid_cols + col
        if 0 <= idx < len(self.candidates):
            self.candidates[idx]["selected"] = not self.candidates[idx]["selected"]
            self._refresh_rendered_bg(idx)
            self._update_selection_count()

    def _refresh_rendered_bg(self, idx: int) -> None:
        item = self._rendered.get(idx)
        if item:
            self.sel_canvas.itemconfigure(item[0], fill=SELECTED_BG if self.candidates[idx]["selected"] else UNSELECTED_BG)

    def _set_candidates(self, candidates: list[dict], scrape_count: int | None) -> None:
        self.candidates = candidates
        self._scrape_count = scrape_count
        self._clear_canvas_items()
        self.sel_canvas.yview_moveto(0)
        self._update_scrollregion()
        self._update_selection_count()

    def _bulk_select(self, value: bool) -> None:
        for idx, cand in enumerate(self.candidates):
            cand["selected"] = value
            self._refresh_rendered_bg(idx)
        self._update_selection_count()

    def _invert_selection(self) -> None:
        for idx, cand in enumerate(self.candidates):
            cand["selected"] = not cand["selected"]
            self._refresh_rendered_bg(idx)
        self._update_selection_count()

    def _selected_candidates(self) -> list[dict]:
        return [c for c in self.candidates if c["selected"]]

    # ========== 引导、日志与状态 ==========
    def _show_welcome(self) -> None:
        self._log("欢迎使用「抖音表情包 → 微信我的表情」（电脑版微信直发，无需手机 / Playwright）")
        hist = config.load_history()
        if hist["scraped"] or hist["sent"]:
            self._log(f"历史记录：已下载 {len(hist['scraped'])} 个，已发送 {len(hist['sent'])} 个（缩略图下方已标记，可重复选择）")
        existing = [p for p in config.STICKER_DIR.iterdir() if p.is_file()] if config.STICKER_DIR.exists() else []
        if existing:
            self._log(f"检测到本地 downloaded_stickers/ 已有 {len(existing)} 个原始表情，可直接「手动选择本地表情包」。")

    def _open_dir(self, path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))
        except Exception as e:
            self._log(f"无法打开目录 {path}: {e}")

    def _refresh_guide(self) -> None:
        if self.is_running:
            return
        total = len(self.candidates)
        selected = sum(1 for c in self.candidates if c["selected"])
        if not total:
            self.guide_var.set(GUIDE_EDGE if self.scraper else GUIDE_START)
        elif selected:
            self.guide_var.set(f"已选 {selected} 个表情。\n第 4 步：在电脑版微信打开目标对话（推荐「文件传输助手」），再点「3. 发送到电脑微信」")
        elif self._scrape_count is None:
            self.guide_var.set(f"已加载 {total} 个本地表情，勾选后点「仅转换选中」或「3. 发送到电脑微信」")
        else:
            self.guide_var.set(f"本次抓到 {self._scrape_count} 个表情；如数量偏少说明面板未滑到底，回 Edge 滑完重抓。\n第 3 步：点击下方缩略图勾选要发的表情（绿色=已选）")

    def _update_selection_count(self) -> None:
        total = len(self.candidates)
        selected = sum(1 for c in self.candidates if c["selected"])
        self.sel_count_var.set(f"已选 {selected} / 共 {total} 个" if total else "尚未加载候选表情")
        self.count_var.set(f"已选 {selected}/{total} 个表情包")
        self._refresh_guide()

    def _get_selected_preset(self) -> dict:
        return config.PRESET_COMPAT if self.preset_var.get() == config.PRESET_COMPAT["label"] else config.PRESET_HD

    def _get_scrape_limit(self) -> int:
        try:
            return max(0, int(self.limit_var.get().strip() or "0"))
        except ValueError:
            self.limit_var.set("0")
            return 0

    def _log(self, msg: str) -> None:
        self.log_text.config(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)
        logger.info(msg)

    def _clear_log(self) -> None:
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _set_progress_pct(self, cur: int, total: int) -> None:
        self.progress.stop()
        self.progress.config(mode="determinate", maximum=max(1, total), value=cur)

    def _set_running(self, running: bool, determinate: bool = False) -> None:
        self.is_running = running
        has_scraper = self.scraper is not None
        has_cands = bool(self.candidates)
        self.btn_open.config(state=tk.NORMAL if (not running and not has_scraper) else tk.DISABLED)
        self.btn_scrape.config(state=tk.NORMAL if (not running and has_scraper) else tk.DISABLED)
        self.btn_debug.config(state=tk.NORMAL if (not running and has_scraper) else tk.DISABLED)
        self.btn_convert.config(state=tk.NORMAL if (not running and has_cands) else tk.DISABLED)
        self.btn_send.config(state=tk.NORMAL if (not running and has_cands) else tk.DISABLED)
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

    def _request_stop(self) -> None:
        if not self.is_running:
            return
        self._cancel_event.set()
        self.status_var.set("正在停止...")
        self._log("已请求停止当前任务，请稍候...")

    # ========== 统一后台任务框架（所有 UI/状态写入均回到主线程） ==========
    def _run_bg_task(
        self,
        status: str,
        work,
        determinate: bool = False,
        on_success=None,
        on_error_status: str = "操作失败",
    ) -> None:
        if self.is_running:
            return
        self._cancel_event.clear()
        self._set_running(True, determinate=determinate)
        self.status_var.set(status)

        def _runner():
            err: Exception | None = None
            res = None
            try:
                res = work()
            except Exception as e:
                err = e

            def _finish():
                guide_before = self.guide_var.get()
                try:
                    if err is not None:
                        self._log(f"错误: {err}")
                        self.status_var.set(on_error_status)
                    elif on_success is not None:
                        on_success(res)
                finally:
                    self._set_running(False)
                    if self.guide_var.get() == guide_before:
                        self._refresh_guide()

            self.root.after(0, _finish)

        threading.Thread(target=_runner, daemon=True).start()

    def _post_log(self, msg: str) -> None:
        self.root.after(0, self._log, msg)

    def _post_pct(self, cur: int, total: int) -> None:
        self.root.after(0, self._set_progress_pct, cur, total)

    def _post_status(self, text: str) -> None:
        self.root.after(0, self.status_var.set, text)

    def _history_status_map(self) -> tuple[set[str], set[str]]:
        hist = config.load_history()
        return set(hist["sent"]), set(hist["scraped"])

    @staticmethod
    def _badge_for_hash(h: str, sent: set[str], scraped: set[str]) -> str:
        if h in sent:
            return "sent"
        if h in scraped:
            return "scraped"
        return ""

    # ========== 业务动作 ==========
    def _start_open_browser(self) -> None:
        def _work():
            from douyin_scraper import DouyinStickerScraper
            scraper = DouyinStickerScraper(on_progress=self._post_log)
            return scraper if scraper.open_edge() else None

        def _done(scraper):
            self.scraper = scraper
            self.status_var.set("已连接 Edge，等待操作" if scraper else "连接失败")

        self._run_bg_task("正在连接 Edge 浏览器...", _work, on_success=_done, on_error_status="连接失败")

    def _start_scrape(self) -> None:
        scraper = self.scraper
        if not scraper:
            return
        max_count = self._get_scrape_limit()

        def _work():
            from douyin_scraper import DouyinStickerScraper
            urls = scraper.scrape_from_chat_panel(max_count=max_count, cancel_event=self._cancel_event)
            if self._cancel_event.is_set() or not scraper.last_panel_detected or not urls:
                return ("aborted", scraper.last_panel_detected, [])
            self._post_status("正在加载表情预览...")
            previews = scraper.fetch_previews(urls, cancel_event=self._cancel_event, on_progress_pct=self._post_pct)
            sent, scraped = self._history_status_map()
            candidates = [
                {
                    "url": u, "path": None, "preview": previews[u], "selected": False,
                    "status": self._badge_for_hash(DouyinStickerScraper._url_hash(u), sent, scraped),
                }
                for u in urls if u in previews
            ]
            return ("ok", True, candidates)

        def _done(result):
            state, detected, candidates = result
            if self._cancel_event.is_set():
                if candidates:
                    self._set_candidates(candidates, len(candidates))
                    self.status_var.set(f"已停止（已加载 {len(candidates)} 个候选）")
                else:
                    self.status_var.set("抓取已停止")
                return
            if not detected:
                self.status_var.set("未检测到表情面板，请先打开表情面板")
                messagebox.showwarning(
                    "未检测到表情面板",
                    "请先在 Edge 中：\n1. 点进「消息」打开任意对话\n2. 点表情按钮 → 切到「收藏 / 红心」页\n3. 手动滑到底加载全部表情\n再点击「2. 开始抓取」。",
                )
                return
            if state != "ok" or not candidates:
                self.status_var.set("当前面板未发现可抓取的表情包")
                return
            self._set_candidates(candidates, len(candidates))
            self._log(f"已加载 {len(candidates)} 个候选表情，请在上方勾选后转换或发送")
            self.status_var.set("请勾选想要的表情包")

        self._run_bg_task("正在抓取表情包...", _work, on_success=_done, on_error_status="抓取失败")

    def _download_and_convert(self, selected: list[dict], preset: dict, force: bool) -> tuple[list[Path], dict]:
        from sticker_converter import batch_convert
        local = [c["path"] for c in selected if c["path"] is not None]
        urls = [c["url"] for c in selected if c["url"]]
        if urls:
            if not self.scraper:
                raise RuntimeError("浏览器连接已断开，请重新「打开浏览器」后再试")
            downloaded = self.scraper.download_stickers(urls=urls, cancel_event=self._cancel_event, on_progress_pct=self._post_pct)
            paths = [*local, *downloaded]
        else:
            paths = local
        if self._cancel_event.is_set() or not paths:
            return [], {"total": len(paths), "cancelled": self._cancel_event.is_set()}
        self._post_log(f"正在转换表情包格式（{preset['label']}）...")
        return batch_convert(
            paths, output_dir=config.CONVERTED_DIR, max_size=preset["max_size"], max_dim=preset["max_dim"],
            force=force, cancel_event=self._cancel_event, on_progress=self._post_log, on_progress_pct=self._post_pct,
        )

    def _start_convert_only(self) -> None:
        selected = self._selected_candidates()
        if not selected:
            messagebox.showinfo("提示", "请先在表情包网格中勾选要转换的表情。")
            return
        preset, force = self._get_selected_preset(), self.force_var.get()

        def _done(result):
            converted, stats = result
            if stats.get("cancelled"):
                self.status_var.set(f"转换已停止 ({len(converted)}/{stats.get('total', 0)})")
            elif not converted:
                self._log("选中的表情没有可转换的文件")
                self.status_var.set("转换取消")
            else:
                self.status_var.set(f"转换完成: {len(converted)}/{stats['total']} (输出目录: converted_stickers)")

        self._run_bg_task(
            "正在下载并转换选中的表情包...",
            lambda: self._download_and_convert(selected, preset, force),
            determinate=True, on_success=_done, on_error_status="转换失败",
        )

    def _start_send_wechat(self) -> None:
        selected = self._selected_candidates()
        if not selected:
            messagebox.showinfo("提示", "请先在表情包网格中勾选要发送的表情。")
            return
        if not messagebox.askokcancel(
            "确认发送",
            f"即将把 {len(selected)} 个表情发送到电脑版微信【当前打开的聊天窗口】。\n\n"
            "请确认微信已停在目标对话（推荐「文件传输助手」），发送期间勿操作鼠标和键盘。",
        ):
            return
        preset, force = self._get_selected_preset(), self.force_var.get()
        self.guide_var.set("正在下载并转换选中的表情，随后发送到电脑版微信…")

        def _work():
            import wechat_sender
            converted, stats = self._download_and_convert(selected, preset, force)
            if self._cancel_event.is_set() or stats.get("cancelled") or not converted:
                return (0, len(converted), bool(self._cancel_event.is_set() or stats.get("cancelled")))
            self._post_status("正在发送到电脑微信（按 ESC 或点停止可中断）...")
            self.root.after(0, self.guide_var.set, GUIDE_SENDING)
            self._post_pct(0, len(converted))

            sent_buf: list[str] = []

            def _flush_sent():
                if sent_buf:
                    config.record_history("sent", list(sent_buf))
                    sent_buf.clear()

            def _on_sent(p: Path):
                sent_buf.append(p.stem.removeprefix("wx_"))
                if len(sent_buf) >= 10:
                    _flush_sent()

            try:
                count = wechat_sender.send_stickers_to_wechat(
                    converted,
                    cancel_event=self._cancel_event,
                    on_progress=self._post_log,
                    on_progress_pct=self._post_pct,
                    on_countdown=lambda n: self._post_status(f"{n} 秒后开始发送，请勿操作鼠标和键盘"),
                    on_sent=_on_sent,
                )
            finally:
                _flush_sent()
            return (count, len(converted), self._cancel_event.is_set())

        def _done(result):
            count, total, cancelled = result
            if total == 0:
                self.status_var.set("发送已停止" if cancelled else "发送取消")
            elif cancelled or count < total:
                self.status_var.set(f"发送已中止（已发 {count}/{total} 个）")
                self.guide_var.set(f"发送已中止，已发出 {count}/{total} 个。")
            else:
                self.status_var.set(f"发送完成（共 {count} 个）")
                self.guide_var.set(f"发送完成，共 {count} 个。\n去微信聊天窗口右键表情 →「添加到表情」。")

        self._run_bg_task("正在下载并转换选中的表情包...", _work, determinate=True, on_success=_done, on_error_status="发送失败")

    def _start_debug(self) -> None:
        scraper = self.scraper
        if not scraper:
            return
        self._run_bg_task(
            "正在诊断页面...",
            scraper.dump_page_structure,
            on_success=lambda _r: self.status_var.set("诊断完成，结果保存在 page_dump.json"),
            on_error_status="诊断失败",
        )

    def _select_local(self) -> None:
        if self.is_running:
            return
        files = filedialog.askopenfilenames(
            title="选择表情包图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.gif *.webp"), ("所有", "*.*")],
            initialdir=str(config.STICKER_DIR),
        )
        if not files:
            return

        def _work():
            from douyin_scraper import _save_thumb
            config.THUMBS_DIR.mkdir(parents=True, exist_ok=True)
            sent, scraped = self._history_status_map()
            cands = []
            for i, f in enumerate(files, 1):
                p = Path(f)
                stem = p.stem.removeprefix("wx_")
                thumb = config.THUMBS_DIR / f"{stem}.png"
                if not thumb.exists():
                    thumb = _save_thumb(p, stem) or p
                cands.append({
                    "url": None, "path": p, "preview": thumb, "selected": True,
                    "status": self._badge_for_hash(stem, sent, scraped),
                })
                self._post_pct(i, len(files))
            return cands

        def _done(cands):
            self._set_candidates(cands, None)
            self._log(f"已选择 {len(cands)} 个本地文件（默认全选，可点击取消）")
            self.status_var.set(f"已加载 {len(cands)} 个本地表情")

        self._run_bg_task("正在生成本地表情预览...", _work, determinate=True, on_success=_done, on_error_status="加载失败")

    def _clear_downloads(self) -> None:
        if self.is_running:
            messagebox.showinfo("提示", "请先点击「停止」再清空目录。")
            return
        if not messagebox.askyesno(
            "确认清空",
            "将删除 downloaded_stickers/、preview_cache/、converted_stickers/ 中的图片并重置历史记录。确定吗？",
        ):
            return
        removed = 0
        locked = 0
        for folder in (config.STICKER_DIR, config.PREVIEW_DIR, config.THUMBS_DIR, config.CONVERTED_DIR):
            if not folder.exists():
                continue
            for item in folder.iterdir():
                if item.is_file():
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        locked += 1
        config.HISTORY_FILE.unlink(missing_ok=True)
        self._set_candidates([], None)
        self._set_running(False)
        self._log(f"已清理 {removed} 个文件并重置历史记录" + (f"（{locked} 个文件被占用跳过）" if locked else ""))

    def _close_browser(self) -> None:
        if not self.scraper:
            return
        scraper, self.scraper = self.scraper, None
        self._set_running(self.is_running)
        self._refresh_guide()
        threading.Thread(target=lambda: (scraper.close(), self._post_log("已断开浏览器连接")), daemon=True).start()

    def _on_close(self) -> None:
        if self.scraper:
            self.scraper.close()
            self.scraper = None
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    _setup_logging()
    StickerTransferApp().run()
