"""
表情包格式转换与压缩模块
- 魔数探针 + seek(1) 快速校验缓存，合规 GIF 零编码直通
- FASTOCTREE 缩略马赛克全局调色板 + 单次量化 + 预测抽帧直跳
- 全部探测编码在内存完成，达标后原子落盘，取消绝不残留坏文件
"""
import io
import logging
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from PIL import Image, ImageSequence

import config

logger = logging.getLogger(__name__)

DEFAULT_MAX_SIZE = config.PRESET_HD["max_size"]
DEFAULT_MAX_DIM = config.PRESET_HD["max_dim"]
MAX_INITIAL_FRAMES = 80


def _atomic_copy(src: Path, dst: Path) -> None:
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    shutil.copy2(src, tmp)
    try:
        tmp.replace(dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _probe_gif_cached(path: Path) -> tuple[bool, bool]:
    """快速校验 GIF 文件头与动画属性，返回 (是否有效, 是否动图)"""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False, False
        with path.open("rb") as f:
            if f.read(6) not in (b"GIF87a", b"GIF89a"):
                return False, False
        with Image.open(path) as im:
            if im.size[0] <= 0 or im.size[1] <= 0:
                return False, False
            try:
                im.seek(1)
                return True, True
            except EOFError:
                return True, False
    except Exception:
        return False, False


def _has_alpha(frames: list[Image.Image]) -> bool:
    if not frames:
        return False
    step = max(1, len(frames) // 10)
    for f in frames[::step]:
        if f.mode in ("RGBA", "LA", "PA") and f.getchannel("A").getextrema()[0] < 250:
            return True
    return False


def _resample_indices(n: int, target: int) -> list[int]:
    if target >= n or target <= 0:
        return list(range(n))
    return sorted({int(i * (n - 1) / max(1, target - 1)) for i in range(target)})


def _resample_durations(orig_durations: list[int], indices: list[int]) -> list[int]:
    n = len(orig_durations)
    return [
        max(20, sum(orig_durations[idx : (indices[k + 1] if k + 1 < len(indices) else n)]))
        for k, idx in enumerate(indices)
    ]


def _build_global_palette(rgb_frames: list[Image.Image], colors: int) -> Image.Image:
    """从最多 8 帧 96x96 缩略马赛克用 FASTOCTREE 快速构建全局共享调色板"""
    sample_count = min(8, len(rgb_frames))
    step = max(1, len(rgb_frames) // sample_count)
    samples = [f.resize((96, 96), Image.Resampling.BILINEAR) for f in rgb_frames[::step][:sample_count]]
    mosaic = Image.new("RGB", (96 * len(samples), 96))
    for i, s in enumerate(samples):
        mosaic.paste(s, (i * 96, 0))
    return mosaic.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)


def _quantize_frames(
    frames: list[Image.Image],
    colors: int,
    has_alpha: bool,
    dither: Image.Dither,
) -> tuple[list[Image.Image], int | None]:
    """一次量化全部帧；含透明通道时白底合成边缘并预留 1 个透明索引"""
    if not has_alpha:
        rgb = [f.convert("RGB") for f in frames]
        pal = _build_global_palette(rgb, colors)
        return [f.quantize(palette=pal, dither=dither) for f in rgb], None

    trans_idx = max(2, min(255, colors - 1))
    rgb, alphas = [], []
    for f in frames:
        alpha = f.getchannel("A")
        bg = Image.new("RGB", f.size, (255, 255, 255))
        bg.paste(f, mask=alpha)
        rgb.append(bg)
        alphas.append(alpha)

    pal = _build_global_palette(rgb, trans_idx)
    raw_pal = list(pal.getpalette() or [])
    raw_pal.extend([0] * max(0, 768 - len(raw_pal)))
    raw_pal[trans_idx * 3 : trans_idx * 3 + 3] = [255, 255, 255]

    out = []
    for r, alpha in zip(rgb, alphas):
        q = r.quantize(palette=pal, dither=dither)
        q.putpalette(raw_pal)
        q.paste(trans_idx, mask=alpha.point(lambda a: 255 if a < 128 else 0))
        out.append(q)
    return out, trans_idx


def _save_gif_bytes(
    p_frames: list[Image.Image],
    durations: list[int],
    trans_idx: int | None,
) -> bytes:
    buf = io.BytesIO()
    opts: dict = {"format": "GIF", "optimize": True}
    if trans_idx is not None:
        opts["transparency"] = trans_idx
    if len(p_frames) == 1:
        p_frames[0].save(buf, **opts)
    else:
        p_frames[0].save(
            buf,
            save_all=True,
            append_images=p_frames[1:],
            duration=durations,
            loop=0,
            disposal=2 if trans_idx is not None else 1,
            **opts,
        )
    return buf.getvalue()


def _resize_frames(frames: list[Image.Image], max_dim: int, method=Image.Resampling.BILINEAR) -> list[Image.Image]:
    w, h = frames[0].size
    if max(w, h) <= max_dim:
        return frames
    ratio = max_dim / max(w, h)
    new_size = (max(1, round(w * ratio)), max(1, round(h * ratio)))
    return [f.resize(new_size, method) for f in frames]


def _convert_static(img: Image.Image, out_path: Path, max_size: int, max_dim: int) -> int:
    rgba = img.convert("RGBA")
    static_dim = min(max(max_dim, 320), 400)
    rgba = _resize_frames([rgba], static_dim, Image.Resampling.LANCZOS)[0]
    has_alpha = _has_alpha([rgba])

    for colors, dither in ((256, Image.Dither.FLOYDSTEINBERG), (128, Image.Dither.NONE)):
        pf, ti = _quantize_frames([rgba], colors, has_alpha, dither)
        data = _save_gif_bytes(pf, [100], ti)
        if len(data) <= max_size:
            config.atomic_write(out_path, data)
            return len(data)

    cur = rgba
    while len(data) > max_size and min(cur.size) > 120:
        cur = cur.resize((max(64, int(cur.width * 0.85)), max(64, int(cur.height * 0.85))), Image.Resampling.LANCZOS)
        pf, ti = _quantize_frames([cur], 128, has_alpha, Image.Dither.NONE)
        data = _save_gif_bytes(pf, [100], ti)

    config.atomic_write(out_path, data)
    return len(data)


def _jump_resample_save(
    p_frames: list[Image.Image],
    durations: list[int],
    trans_idx: int | None,
    cur_size: int,
    max_size: int,
    min_keep: int,
    max_tries: int = 4,
) -> bytes:
    """复用已量化帧，按体积比预测目标帧数，避免重复量化与盲目线性试探"""
    n = len(p_frames)
    cur_n = n
    data = b""
    for _ in range(max_tries):
        if cur_n <= min_keep:
            break
        target = max(min_keep, int(cur_n * (max_size / max(1, cur_size)) * 0.93))
        if target >= cur_n:
            target = max(min_keep, cur_n - 1)
        idxs = _resample_indices(n, target)
        data = _save_gif_bytes([p_frames[i] for i in idxs], _resample_durations(durations, idxs), trans_idx)
        if len(data) <= max_size:
            return data
        cur_n, cur_size = len(idxs), len(data)
    return data


def _convert_animated(img: Image.Image, out_path: Path, max_size: int, max_dim: int) -> tuple[bool, int]:
    frames: list[Image.Image] = []
    durations: list[int] = []
    for frame in ImageSequence.Iterator(img):
        frames.append(frame.convert("RGBA"))
        raw_dur = frame.info.get("duration", img.info.get("duration", 0))
        durations.append(max(int(raw_dur), 20) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else 80)

    if not frames:
        raise ValueError("未提取到任何有效帧")
    if len(frames) == 1:
        return False, _convert_static(frames[0], out_path, max_size, max_dim)

    if len(frames) > MAX_INITIAL_FRAMES:
        idxs = _resample_indices(len(frames), MAX_INITIAL_FRAMES)
        frames = [frames[i] for i in idxs]
        durations = _resample_durations(durations, idxs)

    has_alpha = _has_alpha(frames)
    w0, h0 = frames[0].size
    orig_max = max(w0, h0)
    n = len(frames)
    scale = min(1.0, max_dim / orig_max)
    est_bytes = n * (w0 * scale) * (h0 * scale) * 0.25

    if n <= 15 and est_bytes < max_size * 0.7:
        stages = [
            (max_dim, 256, Image.Dither.FLOYDSTEINBERG),
            (max_dim, 128, Image.Dither.NONE),
            (min(max_dim, 260), 128, Image.Dither.NONE),
        ]
    elif est_bytes < max_size * 1.4:
        stages = [(max_dim, 128, Image.Dither.NONE), (min(max_dim, 260), 128, Image.Dither.NONE)]
    else:
        stages = [(min(max_dim, 240), 96, Image.Dither.NONE)]

    # 追加降维兜底档位（去重确保同一 (dim, colors, dither) 只编码一次）
    for fb in ((min(max_dim, 240), 96, Image.Dither.NONE), (min(max_dim, 200), 64, Image.Dither.NONE), (min(max_dim, 160), 32, Image.Dither.NONE)):
        if fb not in stages:
            stages.append(fb)

    resized_cache: dict[int, list[Image.Image]] = {}
    tried: set[tuple[int, int, Image.Dither]] = set()
    best_data = b""

    for dim, colors, dither in stages:
        eff_dim = min(orig_max, dim)
        key = (eff_dim, colors, dither)
        if key in tried:
            continue
        tried.add(key)

        if eff_dim not in resized_cache:
            resized_cache[eff_dim] = _resize_frames(frames, eff_dim)
        pf, ti = _quantize_frames(resized_cache[eff_dim], colors, has_alpha, dither)
        data = _save_gif_bytes(pf, durations, ti)
        best_data = data
        if len(data) <= max_size:
            config.atomic_write(out_path, data)
            return True, len(data)

        if dim <= 240 or (len(data) > max_size * 1.4 and colors <= 96):
            min_keep = min(n, 4 if colors <= 32 else 8)
            jumped = _jump_resample_save(pf, durations, ti, len(data), max_size, min_keep)
            if jumped:
                best_data = jumped
                if len(jumped) <= max_size:
                    config.atomic_write(out_path, jumped)
                    return True, len(jumped)

    config.atomic_write(out_path, best_data)
    return True, len(best_data)


def convert_for_wechat(
    path: Path,
    output_dir: Path | None = None,
    max_size: int = DEFAULT_MAX_SIZE,
    max_dim: int = DEFAULT_MAX_DIM,
    force: bool = False,
) -> tuple[Path | None, dict]:
    """将单个表情包转换为微信兼容 GIF，返回 (输出路径或 None, 元信息)"""
    out_dir = output_dir or config.CONVERTED_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_stem = path.stem.removeprefix("wx_")
    out_path = out_dir / f"wx_{clean_stem}.gif"

    if not force and out_path.exists() and 0 < out_path.stat().st_size <= max_size:
        valid, is_anim = _probe_gif_cached(out_path)
        if valid:
            return out_path, {
                "cached": True,
                "animated": is_anim,
                "size": out_path.stat().st_size,
                "oversized": False,
            }

    try:
        src_size = path.stat().st_size
        with Image.open(path) as img:
            n_frames = getattr(img, "n_frames", 1)
            # 合规 GIF 零编码直通
            if (
                img.format == "GIF"
                and 0 < src_size <= max_size
                and max(img.size) <= max_dim
                and n_frames <= MAX_INITIAL_FRAMES
            ):
                if path.resolve() != out_path.resolve():
                    _atomic_copy(path, out_path)
                return out_path, {
                    "cached": False,
                    "animated": n_frames > 1,
                    "size": out_path.stat().st_size,
                    "oversized": False,
                }

            if n_frames > 1:
                is_anim, size = _convert_animated(img, out_path, max_size, max_dim)
            else:
                size = _convert_static(img, out_path, max_size, max_dim)
                is_anim = False

        valid, _ = _probe_gif_cached(out_path)
        if not valid:
            logger.error(f"输出校验失败: {path.name}")
            return None, {"error": "output validation failed"}
        return out_path, {
            "cached": False,
            "animated": is_anim,
            "size": size,
            "oversized": size > max_size,
        }
    except Exception as e:
        logger.error(f"转换失败 {path.name}: {e}")
        return None, {"error": f"{type(e).__name__}: {e}"}


def batch_convert(
    paths: list[Path],
    output_dir: Path | None = None,
    max_size: int = DEFAULT_MAX_SIZE,
    max_dim: int = DEFAULT_MAX_DIM,
    force: bool = False,
    max_workers: int | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_progress_pct: Callable[[int, int], None] | None = None,
) -> tuple[list[Path], dict]:
    """并发批量转换表情包，返回 (成功路径列表, 统计信息)"""
    emit = on_progress or (lambda msg: logger.info(msg))
    out_dir = output_dir or config.CONVERTED_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    workers = max_workers or min(8, os.cpu_count() or 4)

    valid_paths = [p for p in paths if p.exists() and p.stat().st_size > 0]
    total = len(valid_paths)
    results: dict[int, Path] = {}
    stats = {
        "total": total, "success": 0, "failed": 0, "oversized": 0,
        "static_count": 0, "animated_count": 0, "cancelled": False,
    }
    if total == 0:
        return [], stats

    def _task(p: Path):
        if cancel_event and cancel_event.is_set():
            return None, {"cancelled": True}
        return convert_for_wechat(p, out_dir, max_size, max_dim, force)

    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_task, p): idx for idx, p in enumerate(valid_paths)}
        for fut in as_completed(futures):
            if cancel_event and cancel_event.is_set():
                stats["cancelled"] = True
                for f in futures:
                    f.cancel()
                break
            idx = futures[fut]
            completed += 1
            try:
                out_path, meta = fut.result()
            except Exception as e:
                out_path, meta = None, {"error": f"{type(e).__name__}: {e}"}
            if meta.get("cancelled"):
                stats["cancelled"] = True
                break
            if out_path is not None:
                results[idx] = out_path
                stats["success"] += 1
                stats["animated_count" if meta.get("animated") else "static_count"] += 1
                if meta.get("oversized"):
                    stats["oversized"] += 1
                tag = "缓存" if meta.get("cached") else "转换"
                emit(f"[{completed}/{total}] {tag}: {out_path.name} ({meta.get('size', 0) // 1024}KB)")
            else:
                stats["failed"] += 1
                emit(f"[{completed}/{total}] 失败: {valid_paths[idx].name} ({meta.get('error', '未知错误')})")
            if on_progress_pct:
                on_progress_pct(completed, total)

    ordered = [results[i] for i in sorted(results)]
    if stats["cancelled"]:
        emit(f"转换已停止（已完成 {stats['success']}/{total}）")
    else:
        emit(
            f"转换完成: 成功 {stats['success']}/{total} "
            f"(动图 {stats['animated_count']}, 静图 {stats['static_count']}, "
            f"失败 {stats['failed']}, 超限 {stats['oversized']})"
        )
    return ordered, stats
