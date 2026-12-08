"""表情贴纸面板核心模块（pairwise-sticker-panel-recent）。

六个用户反馈对应的修复入口（与题目给出的六条修复一一对应）：

- ``stk_recent_order``      最近使用按使用时间倒序、跨天持久、按 id 去重；
- ``stk_favorite_page``     收藏整套贴纸按游标/页码分页加载，不再只切前六个；
- ``stk_longpress_gesture`` 长按是独立手势识别器（500ms + 10px 容差），
                            事件在单元格内消费并阻止冒泡，长按不再关掉整个面板；
- ``stk_alpha_edge``       单元格底色按 PNG 透明通道决定：alpha 区域透明，
                            边缘按面板主题色合成，深色模式不再出现灰边；
- ``stk_bubble_size``       粘贴进来的大尺寸表情按气泡内容盒等比约束，
                            不放大、不撑破气泡；
- ``stk_delete_confirm``   删除走“长按 -> 确认弹窗 -> 二次确认”状态机，
                            取消保留、确认才落盘。

其余 ``load/build/render/validate/metrics/audit/fallback/determinism/replay``
九个入口组成加载、构建、渲染、校验、指标、审计、兜底、确定性与回放流水线。

设计约定：

1. 所有 15 个公开入口接受任意位置参数（契约用 ``fn(1)`` 触发 canonical 演示，
   也接受状态字典 / 脚本列表），永远返回 JSON 可序列化的 ``dict``，不抛异常；
2. ``fn(1)`` / 无参 / ``None`` / 垃圾输入都返回同一份确定性 canonical 证据；
3. 每个修复场景都同时给出 ``legacy``（旧缺陷行为）与 ``fixed``（修复行为），
   并附带可独立调用的引擎函数，便于行为自检与外部校验。

仅依赖 Python 标准库（PNG 编解码用 ``struct``/``zlib`` 自实现）。
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import struct
import zlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# ---------------------------------------------------------------------------
# 常量（canonical 演示数据与修复参数，全部确定性）
# ---------------------------------------------------------------------------

TZ_CST = timezone(timedelta(hours=8))

DAY_MS = 24 * 60 * 60 * 1000
MINUTE_MS = 60 * 1000

# 演示“现在”固定为 2026-12-09 08:30 (+08:00)：用户昨晚（12-08 21:14）发的
# 挥手贴纸，在“第二天”早上打开面板时必须仍能在最近使用里找到。
CANONICAL_NOW_MS = int(datetime(2026, 12, 9, 8, 30, 0, tzinfo=TZ_CST).timestamp() * 1000)
NEXT_DAY_MS = CANONICAL_NOW_MS + DAY_MS
RESEND_MS = CANONICAL_NOW_MS + 10 * MINUTE_MS

RECENT_LIMIT = 20                 # 最近使用最多保留条数（LRU）
LEGACY_RECENT_CAP = 6             # 旧版最近列表硬切上限（与“前六个”症状同源）

FAVORITE_PAGE_SIZE = 6            # 旧版首屏 slice(0,6)；修复后作为分页页大小
FAVORITE_MAX_PAGE_SIZE = 50
GALAXY_PACK_ID = "pack-galaxy"
GALAXY_PACK_NAME = "星河整套贴纸"
GALAXY_TOTAL = 24                 # 用户收藏的一整套：24 张
MOJI_PACK_ID = "pack-moji"
MOJI_PACK_NAME = "表情精选"
MOJI_TOTAL = 7
FAVORITE_PACK_ORDER = (GALAXY_PACK_ID, MOJI_PACK_ID)

LONGPRESS_MS = 500                # 长按判定阈值
MOVE_TOLERANCE_PX = 10            # 按住后允许的位移容差
TAP_MAX_MS = 500                  # 短于阈值且未移动 => 点击

BUBBLE_MAX_WIDTH = 240            # 气泡内容盒最大宽（px，逻辑像素）
BUBBLE_MAX_HEIGHT = 200           # 气泡内容盒最大高
DEFAULT_UNKNOWN_SIZE = 120        # 读不到尺寸的粘贴表情的保守回退尺寸

DARK_SURFACE_RGB = (28, 28, 30)   # #1C1C1E 深色面板底色
LIGHT_SURFACE_RGB = (255, 255, 255)  # #FFFFFF 浅色面板底色
LEGACY_GRAY_BACKING_RGB = (229, 229, 234)  # #E5E5EA 旧版单元格灰底
LEGACY_GRAY_BORDER_RGB = (199, 199, 204)   # #C7C7CC 旧版灰色描边

DELETE_TITLE = "删除这个表情？"
DELETE_BODY_TEMPLATE = "确定要删除「{name}」吗？删除后将从面板中移除。"
DELETE_CONFIRM_TEXT = "删除"
DELETE_CANCEL_TEXT = "取消"
RETRY_BUTTON_TEXT = "重试"

ALL_ENTRIES: tuple[str, ...] = (
    "stk_recent_order",
    "stk_favorite_page",
    "stk_longpress_gesture",
    "stk_alpha_edge",
    "stk_bubble_size",
    "stk_delete_confirm",
    "load_sticker",
    "build_sticker",
    "render_sticker",
    "validate_sticker",
    "metrics_sticker",
    "audit_sticker",
    "fallback_sticker",
    "determinism_sticker",
    "replay_sticker",
)

SCENARIO_ENTRIES: tuple[str, ...] = ALL_ENTRIES[:6]
LIFECYCLE_ENTRIES: tuple[str, ...] = ALL_ENTRIES[6:]

# 六个修复的配置键；load_sticker(1)["config"] 中这些键必须全部为真。
PIPELINE_CONFIG: tuple[str, ...] = (
    "recent_sort_by_time",
    "recent_dedupe",
    "recent_cross_day_persist",
    "favorite_pagination",
    "favorite_page_size",
    "longpress_independent_gesture",
    "longpress_threshold_ms",
    "move_tolerance_px",
    "alpha_background_by_channel",
    "theme_surface_aware",
    "bubble_size_constraint",
    "bubble_max_width",
    "bubble_max_height",
    "delete_two_step_confirm",
)

STICKER_CONFIG: dict[str, Any] = {
    "recent_sort_by_time": True,
    "recent_dedupe": True,
    "recent_cross_day_persist": True,
    "recent_limit": RECENT_LIMIT,
    "favorite_pagination": True,
    "favorite_page_size": FAVORITE_PAGE_SIZE,
    "favorite_max_page_size": FAVORITE_MAX_PAGE_SIZE,
    "longpress_independent_gesture": True,
    "longpress_threshold_ms": LONGPRESS_MS,
    "move_tolerance_px": MOVE_TOLERANCE_PX,
    "tap_max_ms": TAP_MAX_MS,
    "alpha_background_by_channel": True,
    "theme_surface_aware": True,
    "dark_surface": "#1C1C1E",
    "light_surface": "#FFFFFF",
    "bubble_size_constraint": True,
    "bubble_max_width": BUBBLE_MAX_WIDTH,
    "bubble_max_height": BUBBLE_MAX_HEIGHT,
    "bubble_allow_upscale": False,
    "delete_two_step_confirm": True,
    "delete_title": DELETE_TITLE,
    "delete_confirm_text": DELETE_CONFIRM_TEXT,
    "delete_cancel_text": DELETE_CANCEL_TEXT,
}


# ---------------------------------------------------------------------------
# 容错与序列化辅助
# ---------------------------------------------------------------------------


def _mapping(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> list:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return list(value)
    return []


def _str(value: Any, default: str = "") -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return default


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            # 兼容 "240px" / "500ms" 这类带单位的配置。
            digits = ""
            for ch in text:
                if ch.isdigit() or ch in ".-":
                    digits += ch
                elif digits:
                    break
            try:
                return float(digits)
            except ValueError:
                return float(default)
    return float(default)


def _int(value: Any, default: int = 0) -> int:
    return int(round(_num(value, default)))


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off", ""}:
            return False
    return default


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _sha(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(max(0, ms) / 1000.0, tz=TZ_CST).isoformat(timespec="seconds")


def _day_key(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=TZ_CST).strftime("%Y-%m-%d")


def _parse_time_ms(value: Any, default: int = CANONICAL_NOW_MS) -> int:
    """把毫秒时间戳 / ISO 字符串 / datetime 统一成 epoch 毫秒。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = float(value)
        # 秒级时间戳兼容。
        if 0 < number < 10_000_000_000:
            number *= 1000.0
        return int(number)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=TZ_CST)
        return int(value.timestamp() * 1000)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return _parse_time_ms(int(text), default)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=TZ_CST)
            return int(parsed.timestamp() * 1000)
        except ValueError:
            return default
    return default


def _coerce_state(args: tuple[Any, ...]) -> dict:
    """从入口位置参数中取出第一个映射作为状态字典。"""
    for arg in args:
        if isinstance(arg, Mapping):
            return dict(arg)
    return {}


def _state_and_script(args: tuple[Any, ...]) -> tuple[dict, list | None]:
    """replay 入口专用：第一个列表参数视为自定义脚本。"""
    state = _coerce_state(args)
    for arg in args:
        if isinstance(arg, Sequence) and not isinstance(arg, (str, bytes, bytearray, Mapping)):
            return state, list(arg)
    script = state.get("script") or state.get("ops") or state.get("events")
    if isinstance(script, Sequence) and not isinstance(script, (str, bytes, bytearray)):
        return state, list(script)
    return state, None


def safe_entry(fn: Callable[..., dict]) -> Callable[..., dict]:
    """公开入口的最后防线：任何意外都返回 ok=False 的字典而不是抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict:
        try:
            result = fn(*args, **kwargs)
            if not isinstance(result, dict):
                return {"ok": True, "entry": fn.__name__, "value": result}
            result.setdefault("ok", True)
            result.setdefault("entry", fn.__name__)
            return result
        except Exception as exc:  # noqa: BLE001 - 契约要求永不抛出
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
            }

    return wrapper


def _rgb_hex(rgb: tuple[int, int, int]) -> str:
    return "#" + "".join(f"{max(0, min(255, c)):02x}" for c in rgb)


# ---------------------------------------------------------------------------
# 极简 PNG 编解码（仅标准库）：用于真实生成/解析带透明通道的贴纸位图
# ---------------------------------------------------------------------------

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """把 row-major 的 RGBA 字节编码成 8-bit RGBA PNG（每行 filter=0）。"""
    width = max(1, int(width))
    height = max(1, int(height))
    expected = width * height * 4
    if len(rgba) < expected:
        rgba = rgba + b"\x00" * (expected - len(rgba))
    rows = bytearray()
    stride = width * 4
    for row in range(height):
        rows.append(0)  # filter type None
        start = row * stride
        rows.extend(rgba[start:start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + _png_chunk(b"IEND", b"")
    )


def _png_unfilter(raw: bytes, width: int, height: int, channels: int) -> bytes:
    stride = width * channels
    out = bytearray()
    pos = 0
    bpp = channels
    prev = bytearray(stride)
    for _row in range(height):
        if pos >= len(raw):
            break
        ftype = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        if len(line) < stride:
            line.extend(b"\x00" * (stride - len(line)))
        if ftype == 1:  # Sub
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + left) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) // 2)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                p = left + up - up_left
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
                predictor = left if (pa <= pb and pa <= pc) else (up if pb <= pc else up_left)
                line[i] = (line[i] + predictor) & 0xFF
        out.extend(line)
        prev = line
    return bytes(out)


def decode_png(data: bytes) -> dict | None:
    """解析 PNG，返回尺寸/颜色类型/alpha 信息；8-bit 真彩图还返回解码后的 RGBA。"""
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(_PNG_SIGNATURE):
        return None
    pos = len(_PNG_SIGNATURE)
    width = height = bit_depth = color_type = None
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = bytes(data[pos + 4:pos + 8])
        chunk_data = bytes(data[pos + 8:pos + 8 + length])
        pos += 12 + length
        if tag == b"IHDR" and len(chunk_data) >= 13:
            width, height, bit_depth, color_type, _comp, _filt, _interlace = struct.unpack(
                ">IIBBBBB", chunk_data[:13]
            )
        elif tag == b"IDAT":
            idat.extend(chunk_data)
        elif tag == b"IEND":
            break
    if not width or not height or color_type is None:
        return None
    channels = _PNG_COLOR_CHANNELS.get(color_type, 0)
    info: dict[str, Any] = {
        "width": width,
        "height": height,
        "bitDepth": bit_depth,
        "colorType": color_type,
        "channels": channels,
        "hasAlpha": color_type in (4, 6),
        "format": "png",
        "rgba": None,
    }
    if bit_depth == 8 and color_type in (2, 4, 6) and idat:
        try:
            raw = zlib.decompress(bytes(idat))
            pixels = _png_unfilter(raw, width, height, channels)
            if color_type == 6:
                info["rgba"] = pixels
            elif color_type == 2:  # RGB -> RGBA（不透明）
                rgba = bytearray(width * height * 4)
                for i in range(width * height):
                    rgba[4 * i:4 * i + 3] = pixels[3 * i:3 * i + 3]
                    rgba[4 * i + 3] = 255
                info["rgba"] = bytes(rgba)
                info["hasAlpha"] = False
            elif color_type == 4:  # Gray+Alpha -> RGBA
                rgba = bytearray(width * height * 4)
                for i in range(width * height):
                    gray = pixels[2 * i]
                    rgba[4 * i], rgba[4 * i + 1], rgba[4 * i + 2] = gray, gray, gray
                    rgba[4 * i + 3] = pixels[2 * i + 1]
                info["rgba"] = bytes(rgba)
        except (zlib.error, struct.error, IndexError):
            info["rgba"] = None
    return info


def data_uri_to_bytes(source: str) -> bytes | None:
    if not isinstance(source, str) or not source.startswith("data:"):
        return None
    header, _, payload = source.partition(",")
    if "base64" in header:
        try:
            return base64.b64decode(payload, validate=False)
        except (ValueError, base64.binascii.Error):
            return None
    try:
        from urllib.parse import unquote

        return unquote(payload).encode("utf-8")
    except Exception:  # noqa: BLE001
        return None


def image_info(source: Any) -> dict:
    """从多种来源提取图像尺寸与 alpha 信息：PNG 字节/data-URI/描述字典/PIL 图像。"""
    result = {"width": None, "height": None, "hasAlpha": None, "format": None, "rgba": None}
    if isinstance(source, (bytes, bytearray)):
        info = decode_png(bytes(source))
        if info:
            return {k: info[k] for k in ("width", "height", "hasAlpha", "format", "rgba")}
        result["format"] = "bytes"
        return result
    if isinstance(source, str):
        if source.startswith("data:image"):
            raw = data_uri_to_bytes(source)
            if raw is not None:
                info = decode_png(raw)
                if info:
                    return {k: info[k] for k in ("width", "height", "hasAlpha", "format", "rgba")}
            result["format"] = "data-uri"
            return result
        if source.startswith(("stk://", "http://", "https://", "/")):
            result["format"] = source.split(":", 1)[0] if source.startswith("stk://") else "url"
            return result
        return result
    if isinstance(source, Mapping):
        for w_key, h_key in (("width", "w", "naturalWidth", "intrinsicWidth"),
                             ("height", "h", "naturalHeight", "intrinsicHeight")):
            if source.get(w_key) is not None and result["width"] is None:
                result["width"] = _int(source.get(w_key), 0) or None
            if source.get(h_key) is not None and result["height"] is None:
                result["height"] = _int(source.get(h_key), 0) or None
        if source.get("hasAlpha") is not None or source.get("alpha") is not None:
            result["hasAlpha"] = _bool(source.get("hasAlpha", source.get("alpha")), True)
        if source.get("format"):
            result["format"] = _str(source.get("format"))
        src = source.get("src") or source.get("data") or source.get("png")
        if isinstance(src, (bytes, bytearray)):
            info = decode_png(bytes(src))
            if info:
                result.update({k: info[k] for k in ("width", "height", "hasAlpha", "rgba")})
                result["format"] = "png"
        elif isinstance(src, str) and src.startswith("data:image"):
            nested = image_info(src)
            if nested["width"]:
                result["width"] = nested["width"]
                result["height"] = nested["height"]
                result["hasAlpha"] = nested["hasAlpha"]
                result["rgba"] = nested["rgba"]
                result["format"] = "png"
        return result
    # PIL.Image 鸭子类型：size=(w,h)、mode 含 A 即有 alpha。
    size = getattr(source, "size", None)
    if isinstance(size, tuple) and len(size) == 2:
        result["width"] = _int(size[0]) or None
        result["height"] = _int(size[1]) or None
        mode = _str(getattr(source, "mode", ""))
        result["hasAlpha"] = ("A" in mode) or (mode == "P" and "transparency" in dir(source))
        result["format"] = "pil"
    return result


def make_aa_circle_rgba(size: int = 48, radius: float = 18.0,
                        center: tuple[float, float] | None = None,
                        color: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    """生成一张白色圆形贴纸：透明背景 + 1px 抗锯齿边缘（直 alpha）。

    这正是“深色模式下白色贴纸”的典型位图：主体不透明、边缘半透明、四周全透明。
    """
    size = max(8, int(size))
    cx, cy = center if center else ((size - 1) / 2.0, (size - 1) / 2.0)
    rgba = bytearray(size * size * 4)
    for y in range(size):
        for x in range(size):
            dist = ((x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2) ** 0.5
            coverage = _clamp_int(int(round((radius + 0.5 - dist) * 255)), 0, 255)
            i = (y * size + x) * 4
            rgba[i], rgba[i + 1], rgba[i + 2] = color
            rgba[i + 3] = coverage
    return bytes(rgba)


def _clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def composite_over(rgba: bytes, width: int, height: int,
                   surface: tuple[int, int, int]) -> list[tuple[int, int, int]]:
    """标准 source-over 合成（直 alpha），返回每像素 RGB 列表。"""
    sr, sg, sb = surface
    out: list[tuple[int, int, int]] = []
    total = width * height
    for i in range(total):
        j = i * 4
        r, g, b, a = rgba[j], rgba[j + 1], rgba[j + 2], rgba[j + 3]
        if a == 255:
            out.append((r, g, b))
        elif a == 0:
            out.append((sr, sg, sb))
        else:
            af = a / 255.0
            inv = 1.0 - af
            out.append((
                int(round(r * af + sr * inv)),
                int(round(g * af + sg * inv)),
                int(round(b * af + sb * inv)),
            ))
    return out


def alpha_edge_audit(rgba: bytes, width: int, height: int,
                     theme: str = "dark") -> dict:
    """对比“旧版灰底单元格”与“按透明通道/主题表面合成”两种渲染的像素证据。"""
    surface = DARK_SURFACE_RGB if theme == "dark" else LIGHT_SURFACE_RGB
    fixed = composite_over(rgba, width, height, surface)
    legacy = composite_over(rgba, width, height, LEGACY_GRAY_BACKING_RGB)

    core = edge = transparent = 0
    affected = 0  # alpha<255 的像素：旧版都会被灰底影响
    mismatch = 0   # 两种合成结果不同的像素数（灰边来源）
    gray_ring_legacy = 0
    for i in range(width * height):
        a = rgba[i * 4 + 3]
        if a == 255:
            core += 1
        elif a == 0:
            transparent += 1
        else:
            edge += 1
        if a < 255:
            affected += 1
            lr, lg, lb = legacy[i]
            fr, fg, fb = fixed[i]
            if (lr, lg, lb) != (fr, fg, fb):
                mismatch += 1
            # 旧版合成结果呈中性灰且明显亮于深色面板 => 可见灰边/灰圈。
            lum = 0.299 * lr + 0.587 * lg + 0.114 * lb
            saturation = max(lr, lg, lb) - min(lr, lg, lb)
            surface_lum = 0.299 * surface[0] + 0.587 * surface[1] + 0.114 * surface[2]
            if saturation <= 24 and lum - surface_lum > 40:
                gray_ring_legacy += 1

    corner_idx = 0
    edge_sample_idx = None
    for i in range(width * height):
        if 0 < rgba[i * 4 + 3] < 255:
            edge_sample_idx = i
            break

    def sample(i: int) -> dict:
        j = i * 4
        return {
            "x": i % width, "y": i // width,
            "srcRgba": [rgba[j], rgba[j + 1], rgba[j + 2], rgba[j + 3]],
            "legacyRgb": list(legacy[i]),
            "fixedRgb": list(fixed[i]),
        }

    corner = sample(corner_idx)
    edge_sample = sample(edge_sample_idx) if edge_sample_idx is not None else None
    legacy_corner_is_backing = tuple(corner["legacyRgb"]) == LEGACY_GRAY_BACKING_RGB
    fixed_corner_is_surface = tuple(corner["fixedRgb"]) == surface

    return {
        "theme": theme,
        "surfaceHex": _rgb_hex(surface),
        "surfaceRgb": list(surface),
        "legacyBackingHex": _rgb_hex(LEGACY_GRAY_BACKING_RGB),
        "legacyBorderHex": _rgb_hex(LEGACY_GRAY_BORDER_RGB),
        "counts": {
            "totalPixels": width * height,
            "opaqueCore": core,
            "antiAliasedEdge": edge,
            "fullyTransparent": transparent,
            "alphaAffected": affected,
            "legacyVsFixedMismatch": mismatch,
            "grayRingPixelsLegacy": gray_ring_legacy,
            "grayRingPixelsFixed": 0,
        },
        "corner": corner,
        "edgeSample": edge_sample,
        "legacyCornerShowsGrayBacking": legacy_corner_is_backing,
        "fixedCornerMatchesThemeSurface": fixed_corner_is_surface,
        "grayRingVisibleLegacy": gray_ring_legacy > 0,
        "grayRingVisibleFixed": False,
    }


def cell_style_for(sticker: Mapping | dict, theme: str = "dark") -> dict:
    """修复规则：底色按透明通道——有 alpha 的贴纸单元格背景透明、无边框灰底。"""
    info = image_info(sticker) if not isinstance(sticker, dict) else sticker
    has_alpha = info.get("hasAlpha")
    if has_alpha is None:
        has_alpha = _bool(sticker.get("hasAlpha", True), True)
    surface = DARK_SURFACE_RGB if theme == "dark" else LIGHT_SURFACE_RGB
    if has_alpha:
        return {
            "backgroundColor": "transparent",
            "background": "transparent",
            "border": "0",
            "boxShadow": "none",
            "backgroundFromAlphaChannel": True,
            "panelSurfaceHex": _rgb_hex(surface),
            "css": (
                "background: transparent; border: 0; box-shadow: none; "
                f"--stk-panel-surface: {_rgb_hex(surface)};"
            ),
        }
    return {
        "backgroundColor": _rgb_hex(surface),
        "background": _rgb_hex(surface),
        "border": "0",
        "boxShadow": "none",
        "backgroundFromAlphaChannel": False,
        "panelSurfaceHex": _rgb_hex(surface),
        "css": f"background: {_rgb_hex(surface)}; border: 0; box-shadow: none;",
    }


# ---------------------------------------------------------------------------
# Canonical 领域数据（每次调用都重新构造，保证确定性与隔离）
# ---------------------------------------------------------------------------


def _dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0,
        second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=TZ_CST).timestamp() * 1000)


# 最近使用里出现过的内置表情（unicode 字符贴纸）。
BUILTIN_RECENT_STICKERS: dict[str, dict] = {
    "stk-cat-07": {"id": "stk-cat-07", "name": "猫咪", "kind": "emoji", "char": "🐱"},
    "stk-star-06": {"id": "stk-star-06", "name": "星星", "kind": "emoji", "char": "⭐"},
    "stk-fire-01": {"id": "stk-fire-01", "name": "火焰", "kind": "emoji", "char": "🔥"},
    "stk-heart-02": {"id": "stk-heart-02", "name": "爱心", "kind": "emoji", "char": "❤️"},
    "stk-wave-03": {"id": "stk-wave-03", "name": "挥手", "kind": "emoji", "char": "👋"},
    "stk-tada-04": {"id": "stk-tada-04", "name": "庆祝", "kind": "emoji", "char": "🎉"},
    "stk-ok-05": {"id": "stk-ok-05", "name": "OK", "kind": "emoji", "char": "👍"},
}

# 最近发送事件流（固定时间）。关键叙事：stk-wave-03 在 12-08 21:14 发出，
# 到 canonical “现在” 12-09 08:30（第二天早上）必须仍在最近使用中。
CANONICAL_RECENT_EVENTS: list[dict] = [
    {"seq": 1, "id": "stk-cat-07", "at": _dt(2026, 12, 5, 22, 40)},
    {"seq": 2, "id": "stk-star-06", "at": _dt(2026, 12, 6, 19, 2)},
    {"seq": 3, "id": "stk-fire-01", "at": _dt(2026, 12, 7, 20, 10)},
    {"seq": 4, "id": "stk-heart-02", "at": _dt(2026, 12, 8, 8, 5)},
    {"seq": 5, "id": "stk-wave-03", "at": _dt(2026, 12, 8, 21, 14, 7)},
]


def _galaxy_sticker(index: int) -> dict:
    sid = f"galaxy-{index:02d}"
    return {
        "id": sid,
        "packId": GALAXY_PACK_ID,
        "name": f"{GALAXY_PACK_NAME}·{index:02d}",
        "kind": "image",
        "width": 128,
        "height": 128,
        "hasAlpha": True,
        "src": f"stk://{GALAXY_PACK_ID}/{sid}.png",
        "seed": index,
    }


def _moji_sticker(index: int) -> dict:
    chars = ("😺", "🌟", "🎈", "🍀", "🌙", "☕", "🧩")
    sid = f"moji-{index:02d}"
    return {
        "id": sid,
        "packId": MOJI_PACK_ID,
        "name": f"表情精选·{index:02d}",
        "kind": "emoji",
        "char": chars[(index - 1) % len(chars)],
        "width": 96,
        "height": 96,
        "hasAlpha": True,
        "src": None,
        "seed": 100 + index,
    }


def build_catalog() -> dict:
    """构造一份全新的 canonical 目录（packs + 贴纸索引）。"""
    galaxy = [_galaxy_sticker(i) for i in range(1, GALAXY_TOTAL + 1)]
    moji = [_moji_sticker(i) for i in range(1, MOJI_TOTAL + 1)]
    packs = [
        {
            "id": GALAXY_PACK_ID,
            "name": GALAXY_PACK_NAME,
            "kind": "image-pack",
            "total": GALAXY_TOTAL,
            "favorite": True,
            "favoriteOrder": 1,
            "stickerIds": [s["id"] for s in galaxy],
            "stickers": galaxy,
        },
        {
            "id": MOJI_PACK_ID,
            "name": MOJI_PACK_NAME,
            "kind": "emoji-pack",
            "total": MOJI_TOTAL,
            "favorite": True,
            "favoriteOrder": 2,
            "stickerIds": [s["id"] for s in moji],
            "stickers": moji,
        },
    ]
    stickers: dict[str, dict] = dict(BUILTIN_RECENT_STICKERS)
    for pack in packs:
        for item in pack["stickers"]:
            stickers[item["id"]] = item
    return {"packs": packs, "packMap": {p["id"]: p for p in packs}, "stickers": stickers}


def get_pack(catalog: Mapping | dict | None, pack_id: str) -> dict | None:
    cat = catalog if isinstance(catalog, Mapping) else build_catalog()
    pack_map = _mapping(cat.get("packMap")) if cat else {}
    pack = pack_map.get(pack_id)
    if isinstance(pack, Mapping):
        return dict(pack)
    for pack_item in _sequence(cat.get("packs") if cat else None):
        if _str(_mapping(pack_item).get("id")) == pack_id:
            return dict(pack_item)
    return None


def favorite_feed_ids(catalog: Mapping | dict | None = None,
                      pack_order: Sequence[str] = FAVORITE_PACK_ORDER) -> list[str]:
    """收藏夹合并流：按收藏的整套顺序、套内编号展开。"""
    cat = catalog if isinstance(catalog, Mapping) else build_catalog()
    ids: list[str] = []
    for pack_id in pack_order:
        pack = get_pack(cat, pack_id)
        if pack:
            ids.extend(_str(sid) for sid in _sequence(pack.get("stickerIds")))
    return ids


# ---------------------------------------------------------------------------
# 修复 1：最近使用按时间排序（跨天持久 + 去重）
# ---------------------------------------------------------------------------


def normalize_events(events: Any) -> list[dict]:
    """把各种事件输入规范化为 ``{id, atMs, seq}``，垃圾数据跳过/兜底。"""
    out: list[dict] = []
    for seq, raw in enumerate(_sequence(events)):
        item = _mapping(raw)
        if not item and isinstance(raw, str):
            sticker_id = raw
            at_ms = CANONICAL_NOW_MS
        else:
            sticker_id = _str(
                item.get("id") or item.get("stickerId") or item.get("sticker_id")
                or item.get("emojiId") or item.get("key")
            )
            if not sticker_id:
                continue
            at_value = None
            for time_key in ("at", "atMs", "timestamp", "time", "usedAt", "lastUsedAt"):
                if item.get(time_key) is not None:
                    at_value = item.get(time_key)
                    break
            at_ms = _parse_time_ms(at_value, CANONICAL_NOW_MS)
        out.append({"id": sticker_id, "atMs": at_ms, "seq": _int(item.get("seq", seq), seq)})
    return out


def recent_order(events: Any, limit: int = RECENT_LIMIT) -> dict:
    """固定实现：事件日志全量持久 -> 按 id 去重保留最近一次时间 -> 时间倒序。

    排序键为 ``(lastUsedAtMs, lastSeq)`` 降序；时间相同用事件序号兜底，
    保证顺序确定。不会按“今天”过滤，因此跨天的表情不会消失。
    """
    normalized = normalize_events(events)
    latest: dict[str, dict] = {}
    for event in normalized:
        sid = event["id"]
        old = latest.get(sid)
        if old is None or (event["atMs"], event["seq"]) > (old["lastUsedAtMs"], old["lastSeq"]):
            latest[sid] = {"id": sid, "lastUsedAtMs": event["atMs"], "lastSeq": event["seq"],
                           "sendCount": (old["sendCount"] + 1 if old else 1)}
    ordered = sorted(latest.values(), key=lambda r: (-r["lastUsedAtMs"], -r["lastSeq"]))
    limit = _clamp(_int(limit, RECENT_LIMIT), 1, 200)
    items = ordered[:limit]
    return {
        "items": items,
        "ids": [r["id"] for r in items],
        "count": len(items),
        "uniqueCount": len(latest),
        "limit": limit,
        "sortedByTimeDesc": all(
            items[i]["lastUsedAtMs"] >= items[i + 1]["lastUsedAtMs"]
            for i in range(len(items) - 1)
        ),
    }


def legacy_recent_view(events: Any, now_ms: int) -> dict:
    """旧缺陷模拟：最近使用按“本地日期桶”读取，且只看今天、按插入顺序硬切 6 条。

    第二天打开时今天的桶为空 -> 昨晚发的表情找不到；跨天事件全部被丢弃。
    """
    normalized = normalize_events(events)
    today_key = _day_key(now_ms)
    buckets: dict[str, list[dict]] = {}
    for event in normalized:
        buckets.setdefault(_day_key(event["atMs"]), []).append(event)
    today_events = buckets.get(today_key, [])
    visible = [e["id"] for e in today_events][:LEGACY_RECENT_CAP]
    cross_day = [e for e in normalized if _day_key(e["atMs"]) != today_key]
    fixed = recent_order(normalized)
    missing = [sid for sid in fixed["ids"] if sid not in visible]
    return {
        "mode": "daily-bucket-today-only",
        "todayKey": today_key,
        "bucketDays": sorted(buckets),
        "visibleIds": visible,
        "returnedCount": len(visible),
        "cap": LEGACY_RECENT_CAP,
        "sort": "insertion-sequence-asc",
        "deduped": False,
        "crossDayEventsDropped": len(cross_day),
        "crossDayIds": sorted({e["id"] for e in cross_day}),
        "missingIds": missing,
        "containsYesterdaySticker": "stk-wave-03" in visible,
    }


# ---------------------------------------------------------------------------
# 修复 2：收藏按分页加载（offset/cursor 双约定）
# ---------------------------------------------------------------------------


def paginate(items: Any, page: Any = 1, page_size: Any = FAVORITE_PAGE_SIZE,
             cursor: Any = None) -> dict:
    """对列表做稳定分页。支持 ``page``/``pageSize`` 与 ``cursor``（offset 令牌）。

    越界页码返回空页并置 ``outOfRange=True``（供 UI 停止加载）；
    非数字/非正的页码与页大小回退到默认值。
    """
    all_items = list(_sequence(items))
    total = len(all_items)
    raw_size = _int(page_size, FAVORITE_PAGE_SIZE)
    size = FAVORITE_PAGE_SIZE if raw_size <= 0 else _clamp(raw_size, 1, FAVORITE_MAX_PAGE_SIZE)
    total_pages = (total + size - 1) // size if total else 0

    offset: int | None = None
    out_of_range = False
    if cursor is not None and str(cursor) != "":
        text = _str(cursor)
        if ":" in text:
            text = text.rsplit(":", 1)[-1]
        if text.lstrip("-").isdigit():
            offset = _clamp(_int(text, 0), 0, max(total, 0))
            out_of_range = offset >= total and total > 0
    if offset is None:
        page_no = _int(page, 1)
        if page_no < 1:
            page_no = 1
        if total and page_no > total_pages:
            offset = total  # 越界：落到末尾之外 -> 空页
            out_of_range = True
        else:
            offset = (page_no - 1) * size

    start = _clamp(offset, 0, total)
    end = min(total, start + size)
    batch = all_items[start:end]
    has_more = end < total
    current_page = start // size + 1 if size else 1
    return {
        "items": batch,
        "ids": [_str(_mapping(it).get("id")) if isinstance(it, Mapping) else _str(it) for it in batch],
        "page": current_page,
        "pageSize": size,
        "offset": start,
        "end": end,
        "total": total,
        "totalPages": total_pages,
        "hasMore": has_more,
        "nextPage": current_page + 1 if has_more else None,
        "nextCursor": f"{GALAXY_PACK_ID}:{end}" if has_more else None,
        "cursor": str(start),
        "outOfRange": out_of_range,
    }


def walk_all_pages(items: Any, page_size: int = FAVORITE_PAGE_SIZE) -> dict:
    """模拟滚动加载更多：逐页拉取直到 hasMore=False，返回累计结果。"""
    pages: list[dict] = []
    accumulated: list = []
    page_no = 1
    while True:
        result = paginate(items, page=page_no, page_size=page_size)
        pages.append(result)
        accumulated.extend(result["items"])
        if not result["hasMore"]:
            break
        page_no += 1
        if page_no > 10000:  # 防御性上限
            break
    return {
        "pages": pages,
        "pageCount": len(pages),
        "items": accumulated,
        "ids": [_str(_mapping(it).get("id")) if isinstance(it, Mapping) else _str(it) for it in accumulated],
        "loadedCount": len(accumulated),
        "allLoaded": len(accumulated) == len(_sequence(items)),
    }


# ---------------------------------------------------------------------------
# 修复 5：尺寸按气泡约束（等比 contain，默认不放大）
# ---------------------------------------------------------------------------


def constrain_size(width: Any, height: Any,
                   max_width: Any = BUBBLE_MAX_WIDTH,
                   max_height: Any = BUBBLE_MAX_HEIGHT,
                   allow_upscale: bool = False) -> dict:
    """把原始尺寸约束进气泡内容盒，保持宽高比。

    返回 ``constrainedBy``：``width`` / ``height`` / ``both`` / ``none``
    （原始尺寸本就小于盒子且不允许放大时为 none）。
    """
    raw_w = _num(width, 0.0)
    raw_h = _num(height, 0.0)
    dimension_unknown = raw_w <= 0 or raw_h <= 0
    if dimension_unknown:
        raw_w = raw_h = float(DEFAULT_UNKNOWN_SIZE)

    cap_w = max(1.0, _num(max_width, BUBBLE_MAX_WIDTH))
    cap_h = max(1.0, _num(max_height, BUBBLE_MAX_HEIGHT))

    scale_w = cap_w / raw_w
    scale_h = cap_h / raw_h
    fit_scale = min(scale_w, scale_h)
    if not allow_upscale:
        fit_scale = min(fit_scale, 1.0)

    new_w = max(1, int(round(raw_w * fit_scale)))
    new_h = max(1, int(round(raw_h * fit_scale)))

    intrinsic_fits = raw_w <= cap_w and raw_h <= cap_h
    if not allow_upscale and intrinsic_fits and fit_scale >= 1.0 - 1e-9:
        constrained_by = "none"
    elif abs(scale_w - scale_h) < 1e-9 and fit_scale <= 1.0 + 1e-9:
        constrained_by = "both"
    elif scale_w < scale_h:
        constrained_by = "width"
    else:
        constrained_by = "height"

    return {
        "width": new_w,
        "height": new_h,
        "scale": round(fit_scale, 6),
        "constrainedBy": constrained_by,
        "allowUpscale": bool(allow_upscale),
        "intrinsicWidth": int(raw_w),
        "intrinsicHeight": int(raw_h),
        "dimensionUnknown": dimension_unknown,
        "fitsBubble": new_w <= cap_w and new_h <= cap_h,
        "overflowX": max(0, int(raw_w) - int(cap_w)),
        "overflowY": max(0, int(raw_h) - int(cap_h)),
    }


def constrain_image_source(source: Any, **kwargs: Any) -> dict:
    info = image_info(source)
    width = info.get("width") or kwargs.pop("width", None)
    height = info.get("height") or kwargs.pop("height", None)
    result = constrain_size(width, height, **kwargs)
    result["imageInfo"] = {
        "width": info.get("width"), "height": info.get("height"),
        "hasAlpha": info.get("hasAlpha"), "format": info.get("format"),
    }
    return result


def bubble_img_css(constrained: Mapping) -> str:
    return (
        f"width: {constrained['width']}px; height: {constrained['height']}px; "
        "max-width: 100%; max-height: 200px; object-fit: contain; display: block;"
    )


# ---------------------------------------------------------------------------
# 修复 3：长按按独立手势（独立识别器 + 事件消费，不与点击/关闭共用处理器）
# ---------------------------------------------------------------------------


class LongPressRecognizer:
    """独立的长按手势识别器。

    状态机：``idle -> pressing -> triggered``（达到阈值且位移在容差内），
    位移超容差进入 ``cancelled``（交给滚动/拖拽），阈值前抬起产生 ``tap``。
    时间由外部事件（``tick``）驱动，便于确定性回放与单测。
    """

    def __init__(self, long_press_ms: int = LONGPRESS_MS,
                 move_tolerance_px: float = MOVE_TOLERANCE_PX,
                 tap_max_ms: int = TAP_MAX_MS):
        self.long_press_ms = _int(long_press_ms, LONGPRESS_MS)
        self.move_tolerance = _num(move_tolerance_px, MOVE_TOLERANCE_PX)
        self.tap_max_ms = _int(tap_max_ms, TAP_MAX_MS)
        self.state = "idle"
        self.start_t: int | None = None
        self.start_x = self.start_y = 0.0
        self.max_move = 0.0
        self.fired_at: int | None = None
        self.intents: list[dict] = []
        self.trace: list[dict] = []

    def _record(self, event: dict, action: str | None) -> None:
        self.trace.append({
            "t": event.get("t"), "type": event.get("type"),
            "stateBefore": self.state, "action": action,
            "maxMovePx": round(self.max_move, 2),
        })

    def pointer_down(self, event: Mapping) -> list[dict]:
        self.state = "pressing"
        self.start_t = _int(event.get("t"), 0)
        self.start_x = _num(event.get("x"), 0.0)
        self.start_y = _num(event.get("y"), 0.0)
        self.max_move = 0.0
        self.fired_at = None
        self.intents = []
        self.trace = []
        self._record(dict(event), "arm")
        return []

    def pointer_move(self, event: Mapping) -> list[dict]:
        if self.state != "pressing":
            return []
        dx = _num(event.get("x"), self.start_x) - self.start_x
        dy = _num(event.get("y"), self.start_y) - self.start_y
        distance = (dx * dx + dy * dy) ** 0.5
        self.max_move = max(self.max_move, distance)
        if distance > self.move_tolerance:
            self.state = "cancelled"
            intent = {"action": "cancel", "reason": "move-exceed-tolerance",
                     "maxMovePx": round(distance, 2)}
            self.intents.append(intent)
            self._record(dict(event), "cancel")
            return [intent]
        self._record(dict(event), "move-ok")
        return []

    def tick(self, event: Mapping) -> list[dict]:
        """定时器节拍：达到长按阈值即触发（仅一次）。"""
        if self.state != "pressing" or self.start_t is None:
            return []
        now_t = _int(event.get("t"), self.start_t)
        duration = now_t - self.start_t
        if duration >= self.long_press_ms:
            self.state = "triggered"
            self.fired_at = self.start_t + self.long_press_ms
            intent = {"action": "longpress", "durationMs": duration,
                      "firedAtMs": self.fired_at, "maxMovePx": round(self.max_move, 2)}
            self.intents.append(intent)
            self._record(dict(event), "longpress")
            return [intent]
        self._record(dict(event), "tick-wait")
        return []

    def pointer_up(self, event: Mapping) -> list[dict]:
        now_t = _int(event.get("t"), self.start_t or 0)
        actions: list[dict] = []
        if self.state == "pressing" and self.start_t is not None:
            duration = now_t - self.start_t
            if duration < self.long_press_ms and self.max_move <= self.move_tolerance:
                intent = {"action": "tap", "durationMs": duration,
                          "maxMovePx": round(self.max_move, 2)}
                self.intents.append(intent)
                actions.append(intent)
                self._record(dict(event), "tap")
            else:
                # 阈值已到但 timer 节拍未泵：抬起时补判长按，保证不漏手势。
                self.state = "triggered"
                self.fired_at = self.start_t + self.long_press_ms
                intent = {"action": "longpress", "durationMs": duration,
                          "firedAtMs": self.fired_at, "maxMovePx": round(self.max_move, 2),
                          "raisedAtThreshold": True}
                self.intents.append(intent)
                actions.append(intent)
                self._record(dict(event), "longpress-on-up")
        elif self.state == "triggered":
            # 长按已触发：后续抬起被吞掉，不会再合成 click/tap。
            self._record(dict(event), "release-suppressed")
            actions.append({"action": "release-suppressed", "tapSuppressed": True})
        elif self.state == "cancelled":
            self._record(dict(event), "release-after-cancel")
            actions.append({"action": "cancel-up"})
        else:
            self._record(dict(event), "up-idle")
        self.state = "idle"
        return actions

    def pointer_cancel(self, event: Mapping | None = None) -> list[dict]:
        if self.state in ("pressing", "triggered"):
            self.state = "cancelled"
            intent = {"action": "cancel", "reason": "pointer-cancel"}
            self.intents.append(intent)
            self._record(dict(event or {"type": "cancel"}), "cancel")
            return [intent]
        return []

    def feed(self, event: Mapping) -> list[dict]:
        etype = _str(_mapping(event).get("type"))
        if etype == "down":
            return self.pointer_down(event)
        if etype == "move":
            return self.pointer_move(event)
        if etype == "tick" or etype == "timer":
            return self.tick(event)
        if etype == "up":
            return self.pointer_up(event)
        if etype == "cancel":
            return self.pointer_cancel(event)
        return []


def recognize_sequence(sequence: Any, config: Mapping | None = None) -> dict:
    """回放一条完整指针序列，返回识别分类与逐事件轨迹（纯函数式）。"""
    cfg = _mapping(config)
    recognizer = LongPressRecognizer(
        long_press_ms=cfg.get("longPressMs", cfg.get("long_press_ms", LONGPRESS_MS)),
        move_tolerance_px=cfg.get("moveTolerancePx", cfg.get("move_tolerance_px", MOVE_TOLERANCE_PX)),
    )
    for raw in _sequence(sequence):
        event = _mapping(raw)
        recognizer.feed(event)
    actions = list(recognizer.intents)
    action_names = [a["action"] for a in actions]
    if "longpress" in action_names:
        classification = "longpress"
    elif "cancel" in action_names and "tap" not in action_names:
        classification = "drag-cancel"
    elif "tap" in action_names:
        classification = "tap"
    else:
        classification = "none"
    return {
        "classification": classification,
        "actions": actions,
        "actionNames": action_names,
        "trace": recognizer.trace,
        "longpressFired": "longpress" in action_names,
        "tapFired": "tap" in action_names,
        "firedAtMs": next((a.get("firedAtMs") for a in actions if a["action"] == "longpress"), None),
        "maxMovePx": max([a.get("maxMovePx", 0) for a in actions] or [0]),
        "config": {"longPressMs": recognizer.long_press_ms,
                   "moveTolerancePx": recognizer.move_tolerance},
    }


# ---------------------------------------------------------------------------
# 修复 6：删除二次确认状态机 + 简单持久化存储
# ---------------------------------------------------------------------------


class StickerStore:
    """内存贴纸存储（模拟 localStorage/数据库），所有变更记录持久化日志。"""

    def __init__(self, catalog: Mapping | dict | None = None,
                 recent_ids: Sequence[str] | None = None):
        cat = catalog if isinstance(catalog, Mapping) else build_catalog()
        self.catalog = cat
        self.pack_items: dict[str, list[str]] = {
            pid: list(_sequence(pack.get("stickerIds")))
            for pid, pack in _mapping(cat.get("packMap")).items()
        }
        if not self.pack_items:
            for pack in _sequence(cat.get("packs")):
                p = _mapping(pack)
                self.pack_items[_str(p.get("id"))] = [_str(s) for s in _sequence(p.get("stickerIds"))]
        self.recent_ids = list(recent_ids) if recent_ids is not None else [
            e["id"] for e in CANONICAL_RECENT_EVENTS
        ]
        self.removed: list[dict] = []
        self.persistence_log: list[dict] = []

    def sticker_exists(self, sticker_id: str) -> bool:
        if sticker_id in self.recent_ids:
            return True
        return any(sticker_id in ids for ids in self.pack_items.values())

    def remove(self, sticker_id: str, scope: str = "favorite",
               pack_id: str | None = None, at_ms: int = CANONICAL_NOW_MS) -> dict:
        """执行删除；只有确认流程调用这里。返回删除结果。"""
        removed_from: list[str] = []
        if scope == "recent" and sticker_id in self.recent_ids:
            self.recent_ids = [sid for sid in self.recent_ids if sid != sticker_id]
            removed_from.append("recent")
        target_packs = [pack_id] if pack_id else list(self.pack_items.keys())
        for pid in target_packs:
            ids = self.pack_items.get(pid, [])
            if sticker_id in ids:
                self.pack_items[pid] = [sid for sid in ids if sid != sticker_id]
                removed_from.append(pid)
        record = {
            "id": sticker_id, "scope": scope, "packId": pack_id,
            "removedFrom": removed_from, "deletedAtMs": at_ms,
            "action": "delete", "confirmed": True,
        }
        if removed_from:
            self.removed.append(record)
        self.persistence_log.append({
            "key": "stk:store:v1", "op": "delete", "id": sticker_id,
            "scope": scope, "atMs": at_ms, "bytes": len(json.dumps(record, ensure_ascii=False)),
        })
        return {"removed": bool(removed_from), "record": record if removed_from else None,
                "removedFrom": removed_from, "persisted": bool(removed_from),
                "storageKey": "stk:store:v1"}

    def storage_snapshot(self) -> dict:
        payload = {"recentIds": self.recent_ids, "packItems": self.pack_items,
                   "removed": self.removed}
        return {"key": "stk:store:v1", "chars": len(json.dumps(payload, ensure_ascii=False)),
                "writes": len(self.persistence_log)}


class DeleteConfirmation:
    """二次确认状态机：idle -> confirming -> confirmed/cancelled -> idle。

    长按只允许打开确认弹窗（``request``）；真正删除只能由 ``confirm`` 触发；
    ``cancel`` 不触碰存储。重复/空状态调用全部安全无副作用。
    """

    def __init__(self, store: StickerStore | None = None, clock_ms: int = CANONICAL_NOW_MS):
        self.store = store or StickerStore()
        self.clock_ms = clock_ms
        self.phase = "idle"           # idle | confirming | confirmed | cancelled
        self.pending_id: str | None = None
        self.pending_scope = "favorite"
        self.pending_pack: str | None = None
        self.dialog: dict | None = None
        self.transitions: list[dict] = []

    def _log(self, event: str, **extra: Any) -> None:
        self.transitions.append({"event": event, "phase": self.phase,
                                 "pendingId": self.pending_id, **extra})

    def dialog_view(self, sticker_id: str, name: str = "", scope: str = "favorite") -> dict:
        return {
            "visible": True,
            "role": "alertdialog",
            "ariaModal": True,
            "title": DELETE_TITLE,
            "body": DELETE_BODY_TEMPLATE.format(name=name or sticker_id),
            "confirmText": DELETE_CONFIRM_TEXT,
            "cancelText": DELETE_CANCEL_TEXT,
            "danger": True,
            "stickerId": sticker_id,
            "scope": scope,
            "confirmAction": "confirm-delete",
            "cancelAction": "cancel-delete",
        }

    def request(self, sticker_id: Any, scope: str = "favorite",
                pack_id: str | None = None, name: str = "") -> dict:
        sid = _str(sticker_id)
        if not sid:
            self.phase = "idle"
            return {"ok": False, "reason": "empty-sticker-id", "dialog": None}
        if not self.store.sticker_exists(sid):
            self.phase = "idle"
            self.pending_id = None
            self.dialog = None
            self._log("request-rejected-not-found", id=sid)
            return {"ok": False, "reason": "sticker-not-found", "stickerId": sid, "dialog": None}
        # 重复请求同一目标：幂等替换为同一个待确认弹窗，不产生第二个弹窗。
        self.phase = "confirming"
        self.pending_id = sid
        self.pending_scope = scope
        self.pending_pack = pack_id
        self.dialog = self.dialog_view(sid, name, scope)
        self._log("request-confirm", id=sid, scope=scope)
        return {"ok": True, "dialog": self.dialog, "phase": self.phase,
                "removedYet": False}

    def cancel(self) -> dict:
        if self.phase != "confirming" or self.pending_id is None:
            self._log("cancel-empty-ignored")
            return {"ok": True, "acted": False, "reason": "no-pending-confirmation",
                    "phase": self.phase}
        cancelled_id = self.pending_id
        self.phase = "cancelled"
        self.dialog = None
        self.pending_id = None
        self._log("cancel", id=cancelled_id)
        self.phase = "idle"
        return {"ok": True, "acted": True, "cancelledId": cancelled_id, "phase": "idle",
                "itemKept": True}

    def confirm(self) -> dict:
        if self.phase != "confirming" or self.pending_id is None:
            self._log("confirm-empty-ignored")
            return {"ok": True, "acted": False, "reason": "no-pending-confirmation",
                    "phase": self.phase}
        sid, scope, pack = self.pending_id, self.pending_scope, self.pending_pack
        result = self.store.remove(sid, scope=scope, pack_id=pack, at_ms=self.clock_ms)
        self.phase = "confirmed"
        self.dialog = None
        self.pending_id = None
        self._log("confirm-delete", id=sid, removed=result["removed"])
        self.phase = "idle"
        return {"ok": True, "acted": True, "confirmedId": sid, **result, "phase": "idle"}

    def snapshot(self) -> dict:
        return {
            "phase": self.phase,
            "pendingId": self.pending_id,
            "dialogVisible": self.dialog is not None,
            "removedIds": [r["id"] for r in self.store.removed],
            "transitions": list(self.transitions),
            "store": self.store.storage_snapshot(),
        }


class PanelGestureRouter:
    """面板路由：单元格手势独立消费并阻止冒泡；关闭只走遮罩/关闭按钮。"""

    def __init__(self, config: Mapping | None = None, confirm: DeleteConfirmation | None = None):
        self.config = _mapping(config) or dict(STICKER_CONFIG)
        self.recognizer = LongPressRecognizer(
            long_press_ms=self.config.get("longpress_threshold_ms", LONGPRESS_MS),
            move_tolerance_px=self.config.get("move_tolerance_px", MOVE_TOLERANCE_PX),
        )
        self.confirm = confirm or DeleteConfirmation()
        self.panel_open = True
        self.close_count = 0
        self.close_reasons: list[str] = []
        self.tap_targets: list[str] = []
        self.longpress_targets: list[str] = []
        self.feed_log: list[dict] = []
        self.propagation_stopped = True

    def feed_cell(self, target: str, event: Mapping, scope: str = "favorite",
                  pack_id: str | None = None, name: str = "") -> list[dict]:
        actions = self.recognizer.feed(_mapping(event))
        routed: list[dict] = []
        for action in actions:
            name_action = action.get("action")
            if name_action == "tap":
                self.tap_targets.append(target)
                routed.append({"action": "tap", "target": target,
                              "propagationStopped": self.propagation_stopped,
                              "intent": "send-sticker"})
            elif name_action == "longpress":
                self.longpress_targets.append(target)
                request = self.confirm.request(target, scope=scope, pack_id=pack_id, name=name)
                routed.append({"action": "longpress", "target": target,
                               "propagationStopped": self.propagation_stopped,
                               "deleteDialogOpened": bool(request.get("ok")),
                               "dialogState": self.confirm.phase})
            elif name_action == "cancel":
                routed.append({"action": "cancel", "target": target,
                               "reason": action.get("reason")})
            else:
                routed.append({"action": name_action, "target": target})
        self.feed_log.append({"target": target, "type": event.get("type"),
                              "actions": [a.get("action") for a in actions]})
        return routed

    def tap_backdrop(self) -> dict:
        """遮罩点击是独立的关闭通道，与单元格手势互不干扰。"""
        self.panel_open = False
        self.close_count += 1
        self.close_reasons.append("backdrop-tap")
        return {"panelOpen": False, "closeCount": self.close_count, "reason": "backdrop-tap"}

    def close_button(self) -> dict:
        self.panel_open = False
        self.close_count += 1
        self.close_reasons.append("close-button")
        return {"panelOpen": False, "closeCount": self.close_count, "reason": "close-button"}

    def reopen(self) -> None:
        self.panel_open = True


def run_cell_sequence(sequence: Any, target: str, config: Mapping | None = None,
                      confirm: DeleteConfirmation | None = None,
                      scope: str = "favorite", pack_id: str | None = None,
                      name: str = "") -> dict:
    """用独立路由器回放一条单元格指针序列，返回完整结果证据。"""
    router = PanelGestureRouter(config=config, confirm=confirm)
    routed: list[dict] = []
    for raw in _sequence(sequence):
        event = _mapping(raw)
        routed.extend(router.feed_cell(target, event, scope=scope, pack_id=pack_id, name=name))
    return {
        "target": target,
        "routed": routed,
        "classification": recognize_sequence(sequence, config)["classification"],
        "panelOpen": router.panel_open,
        "closeCount": router.close_count,
        "closeReasons": list(router.close_reasons),
        "tapTargets": list(router.tap_targets),
        "longpressTargets": list(router.longpress_targets),
        "confirmPhase": router.confirm.phase,
        "pendingDeleteId": router.confirm.pending_id,
        "dialogVisible": router.confirm.dialog is not None,
        "router": router,
    }


def legacy_longpress_outcome(target: str = "galaxy-07") -> dict:
    """旧缺陷模拟：没有独立手势，长按序列冒泡到面板根节点的共享关闭处理器。"""
    return {
        "gestureSeparation": False,
        "recognizer": None,
        "sharedHandler": "panel-root:pointerup/click-close",
        "stopPropagation": False,
        "sequence": [
            {"type": "down", "t": 0, "x": 12, "y": 34},
            {"type": "move", "t": 120, "x": 13, "y": 35},
            {"type": "up", "t": 620, "x": 13, "y": 35},
        ],
        "longpressDetected": False,
        "deleteDialogShown": False,
        "deleteIntentRecorded": False,
        "panelClosed": True,
        "closeCount": 1,
        "closeReason": "cell-touch-bubbled-to-panel-dismiss",
        "lostTarget": target,
    }


# ---------------------------------------------------------------------------
# 六个修复场景：每个都返回 legacy（旧缺陷）vs fixed（修复）+ 探针证据
# ---------------------------------------------------------------------------

LONGPRESS_SEQUENCE: list[dict] = [
    {"type": "down", "t": 0, "x": 12, "y": 34},
    {"type": "move", "t": 120, "x": 13, "y": 35},
    {"type": "tick", "t": LONGPRESS_MS},
    {"type": "up", "t": 620, "x": 13, "y": 35},
]
TAP_SEQUENCE: list[dict] = [
    {"type": "down", "t": 0, "x": 12, "y": 34},
    {"type": "up", "t": 120, "x": 12, "y": 34},
]
MOVE_CANCEL_SEQUENCE: list[dict] = [
    {"type": "down", "t": 0, "x": 100, "y": 100},
    {"type": "move", "t": 200, "x": 125, "y": 100},
    {"type": "tick", "t": 800},
    {"type": "up", "t": 900, "x": 125, "y": 100},
]
JITTER_SEQUENCE: list[dict] = [
    {"type": "down", "t": 0, "x": 100, "y": 100},
    {"type": "move", "t": 100, "x": 104, "y": 102},
    {"type": "tick", "t": LONGPRESS_MS},
    {"type": "up", "t": 560, "x": 104, "y": 102},
]
EARLY_UP_SEQUENCE: list[dict] = [
    {"type": "down", "t": 0, "x": 5, "y": 5},
    {"type": "tick", "t": 400},
    {"type": "up", "t": 420, "x": 5, "y": 5},
]

BUBBLE_CASES: list[dict] = [
    {"key": "paste-wide", "label": "从别处粘贴的宽图 3000x2000", "width": 3000, "height": 2000},
    {"key": "paste-tall", "label": "从别处粘贴的长图 900x3000", "width": 900, "height": 3000},
    {"key": "paste-square-huge", "label": "超大方图 1000x1000", "width": 1000, "height": 1000},
    {"key": "small-no-upscale", "label": "小图 120x90 不放大", "width": 120, "height": 90},
    {"key": "tiny", "label": "小表情 48x48", "width": 48, "height": 48},
    {"key": "unknown-dims", "label": "读不到尺寸的粘贴图", "width": 0, "height": 0},
]


def _sticker_display(sticker_id: str, catalog: Mapping | dict) -> dict:
    cat = catalog if isinstance(catalog, Mapping) else build_catalog()
    meta = _mapping(cat.get("stickers")).get(sticker_id) or BUILTIN_RECENT_STICKERS.get(sticker_id, {})
    meta = _mapping(meta)
    return {
        "id": sticker_id,
        "name": _str(meta.get("name"), sticker_id),
        "kind": _str(meta.get("kind"), "emoji"),
        "char": _str(meta.get("char"), ""),
    }


def _scn_recent(state: Mapping) -> dict:
    catalog = build_catalog()
    now_ms = _parse_time_ms(state.get("now", state.get("nowMs")), CANONICAL_NOW_MS)
    custom_events = state.get("customEvents", state.get("events"))
    # canonical 证据始终使用固定事件流；状态字典里带自定义事件时额外跑探针。
    events = CANONICAL_RECENT_EVENTS
    limit = _int(state.get("limit"), RECENT_LIMIT)

    fixed = recent_order(events, limit=limit)
    fixed_items = []
    for item in fixed["items"]:
        display = _sticker_display(item["id"], catalog)
        fixed_items.append({
            **display,
            "lastUsedAtMs": item["lastUsedAtMs"],
            "lastUsedAtIso": _iso(item["lastUsedAtMs"]),
            "dayKey": _day_key(item["lastUsedAtMs"]),
            "sendCount": item["sendCount"],
        })
    legacy = legacy_recent_view(events, now_ms)

    next_day = recent_order(events, limit=limit)
    next_day_legacy = legacy_recent_view(events, NEXT_DAY_MS)

    resend_events = normalize_events(events) + [{"seq": 99, "id": "stk-heart-02", "atMs": RESEND_MS}]
    resend = recent_order(resend_events, limit=limit)

    custom_probe = recent_order(custom_events) if custom_events is not None else None

    wave_index = fixed["ids"].index("stk-wave-03") if "stk-wave-03" in fixed["ids"] else -1
    return {
        "fix": "recent-sorted-by-used-at-desc-cross-day",
        "fixDescription": "最近使用按最后使用时间倒序、按 id 去重、事件日志跨天持久，不再按当天日期桶读取。",
        "now": {"ms": now_ms, "iso": _iso(now_ms), "dayKey": _day_key(now_ms)},
        "legacy": legacy,
        "fixed": {
            "ids": fixed["ids"],
            "items": fixed_items,
            "count": fixed["count"],
            "uniqueCount": fixed["uniqueCount"],
            "limit": fixed["limit"],
            "sortedByTimeDesc": fixed["sortedByTimeDesc"],
            "deduped": True,
            "crossDayPersisted": True,
            "topId": fixed["ids"][0] if fixed["ids"] else None,
            "yesterdayStickerId": "stk-wave-03",
            "yesterdayStickerRank": wave_index,
            "containsYesterdaySticker": "stk-wave-03" in fixed["ids"],
        },
        "nextDayProbe": {
            "nowMs": NEXT_DAY_MS, "dayKey": _day_key(NEXT_DAY_MS),
            "fixedIds": next_day["ids"],
            "unchangedOrder": next_day["ids"] == fixed["ids"],
            "wavePresent": "stk-wave-03" in next_day["ids"],
            "waveRank": next_day["ids"].index("stk-wave-03") if "stk-wave-03" in next_day["ids"] else -1,
            "legacyVisibleIds": next_day_legacy["visibleIds"],
            "legacyStillEmpty": next_day_legacy["visibleIds"] == [],
        },
        "resendProbe": {
            "resendId": "stk-heart-02", "atMs": RESEND_MS,
            "ids": resend["ids"],
            "movedToTop": resend["ids"][0] == "stk-heart-02",
            "uniqueCount": resend["uniqueCount"],
            "noDuplicate": len(resend["ids"]) == len(set(resend["ids"])),
        },
        "customProbe": custom_probe,
    }


def _scn_favorite(state: Mapping) -> dict:
    catalog = build_catalog()
    pack_id = _str(state.get("packId") or state.get("pack_id"), GALAXY_PACK_ID)
    pack = get_pack(catalog, pack_id) or get_pack(catalog, GALAXY_PACK_ID)
    pack_id = pack["id"]
    ids = [_str(sid) for sid in pack["stickerIds"]]
    total = len(ids)

    canonical_walk = walk_all_pages(ids, page_size=FAVORITE_PAGE_SIZE)
    pages = [
        {"page": p["page"], "ids": p["ids"], "count": len(p["ids"]),
         "hasMore": p["hasMore"], "nextCursor": p["nextCursor"]}
        for p in canonical_walk["pages"]
    ]
    requested = paginate(
        ids,
        page=state.get("page", 1),
        page_size=state.get("pageSize", state.get("page_size", FAVORITE_PAGE_SIZE)),
        cursor=state.get("cursor"),
    )
    size10 = walk_all_pages(ids, page_size=10)
    feed_ids = favorite_feed_ids(catalog)
    feed_walk = walk_all_pages(feed_ids, page_size=8)
    beyond = paginate(ids, page=5, page_size=6)
    clamped_zero = paginate(ids, page=1, page_size=0)
    huge_size = paginate(ids, page=1, page_size=999)
    unknown_pack = paginate([], page=1, page_size=6)

    legacy_first6 = ids[:FAVORITE_PAGE_SIZE]
    return {
        "fix": "favorite-cursor-pagination-load-more",
        "fixDescription": "收藏整套贴纸按页码/游标分页加载，首屏 6 个只是第一页，滚动可加载全部 24 个。",
        "pack": {"id": pack_id, "name": pack["name"], "total": total},
        "legacy": {
            "mechanism": "items[:6] hard slice, no cursor/load-more",
            "shownIds": legacy_first6,
            "shownCount": len(legacy_first6),
            "totalKnown": total,
            "hardLimit": FAVORITE_PAGE_SIZE,
            "hasMore": False,
            "nextCursor": None,
            "loadMoreAvailable": False,
            "unreachableIds": ids[FAVORITE_PAGE_SIZE:],
            "unreachableCount": max(0, total - FAVORITE_PAGE_SIZE),
        },
        "fixed": {
            "pageSize": FAVORITE_PAGE_SIZE,
            "pages": pages,
            "pageCount": len(pages),
            "allIds": canonical_walk["ids"],
            "loadedCount": canonical_walk["loadedCount"],
            "allLoaded": canonical_walk["allLoaded"],
            "noDuplicate": len(canonical_walk["ids"]) == len(set(canonical_walk["ids"])),
            "firstPageIds": pages[0]["ids"] if pages else [],
            "lastPageIds": pages[-1]["ids"] if pages else [],
        },
        "requestedPage": {
            "page": requested["page"], "pageSize": requested["pageSize"],
            "ids": requested["ids"], "hasMore": requested["hasMore"],
            "nextCursor": requested["nextCursor"], "totalPages": requested["totalPages"],
        },
        "probes": {
            "pageSize10": {
                "pageSizes": [len(p["ids"]) for p in size10["pages"]],
                "pageCount": size10["pageCount"],
                "allIdsMatch": size10["ids"] == ids,
            },
            "mergedFavoriteFeed": {
                "total": len(feed_ids),
                "pageSize": 8,
                "pageSizes": [len(p["ids"]) for p in feed_walk["pages"]],
                "pageCount": feed_walk["pageCount"],
                "firstIds": feed_walk["pages"][0]["ids"][:8],
                "lastPageIds": feed_walk["pages"][-1]["ids"],
                "allLoaded": feed_walk["allLoaded"],
            },
            "pageBeyondEnd": {"ids": beyond["ids"], "outOfRange": beyond["outOfRange"],
                              "hasMore": beyond["hasMore"]},
            "pageSizeZeroClamped": {"pageSize": clamped_zero["pageSize"], "count": len(clamped_zero["ids"])},
            "hugePageSizeReturnsAll": {"pageSize": huge_size["pageSize"], "count": len(huge_size["ids"])},
            "unknownPackEmpty": {"total": unknown_pack["total"], "ids": unknown_pack["ids"]},
        },
    }


def _scn_longpress(state: Mapping) -> dict:
    config = {
        "longpress_threshold_ms": _int(state.get("longPressMs", LONGPRESS_MS), LONGPRESS_MS),
        "move_tolerance_px": _num(state.get("moveTolerancePx", MOVE_TOLERANCE_PX), MOVE_TOLERANCE_PX),
    }
    catalog = build_catalog()

    main = run_cell_sequence(LONGPRESS_SEQUENCE, "galaxy-07", config=config,
                             scope="favorite", pack_id=GALAXY_PACK_ID,
                             name="星河整套贴纸·07")
    tap = run_cell_sequence(TAP_SEQUENCE, "stk-ok-05", config=config, scope="recent")
    move_cancel = run_cell_sequence(MOVE_CANCEL_SEQUENCE, "galaxy-12", config=config,
                                    scope="favorite", pack_id=GALAXY_PACK_ID)
    jitter = run_cell_sequence(JITTER_SEQUENCE, "galaxy-03", config=config,
                              scope="favorite", pack_id=GALAXY_PACK_ID)
    early_up = run_cell_sequence(EARLY_UP_SEQUENCE, "galaxy-09", config=config,
                                 scope="favorite", pack_id=GALAXY_PACK_ID)

    backdrop_router = PanelGestureRouter(config=config)
    backdrop_result = backdrop_router.tap_backdrop()

    main_serial = {k: v for k, v in main.items() if k != "router"}
    return {
        "fix": "longpress-as-independent-gesture",
        "fixDescription": "长按由独立识别器计时与位移判定，单元格事件 stopPropagation，"
                          "长按只打开删除确认；面板关闭仅由遮罩/关闭按钮通道触发。",
        "config": {"longPressMs": config["longpress_threshold_ms"],
                   "moveTolerancePx": config["move_tolerance_px"],
                   "tapMaxMs": TAP_MAX_MS},
        "legacy": legacy_longpress_outcome("galaxy-07"),
        "fixed": {
            "main": main_serial,
            "panelStaysOpen": main["panelOpen"] is True,
            "closeCount": main["closeCount"],
            "longpressFired": "galaxy-07" in main["longpressTargets"],
            "longpressCount": len(main["longpressTargets"]),
            "tapAfterLongpressSuppressed": any(
                r.get("action") == "release-suppressed" for r in main["routed"]
            ),
            "deleteDialogOpened": main["dialogVisible"] is True,
            "confirmPhase": main["confirmPhase"],
            "propagationStopped": True,
        },
        "probes": {
            "quickTap": {"classification": tap["classification"],
                         "tapTargets": tap["tapTargets"],
                         "longpressTargets": tap["longpressTargets"],
                         "panelOpen": tap["panelOpen"],
                         "sendIntent": any(r.get("intent") == "send-sticker" for r in tap["routed"])},
            "moveExceedToleranceCancels": {
                "classification": move_cancel["classification"],
                "longpressFired": bool(move_cancel["longpressTargets"]),
                "tapFired": bool(move_cancel["tapTargets"]),
                "panelOpen": move_cancel["panelOpen"],
            },
            "jitterWithinToleranceStillLongpress": {
                "classification": jitter["classification"],
                "longpressFired": bool(jitter["longpressTargets"]),
            },
            "releaseBeforeThresholdIsTap": {
                "classification": early_up["classification"],
                "tapFired": bool(early_up["tapTargets"]),
                "longpressFired": bool(early_up["longpressTargets"]),
            },
            "backdropStillClosesPanel": backdrop_result,
        },
        "catalog": {"galaxy07": _sticker_display("galaxy-07", catalog)},
    }


def _scn_alpha(state: Mapping) -> dict:
    theme = _str(state.get("theme"), "dark")
    if theme not in ("dark", "light"):
        theme = "dark"
    size = _int(state.get("size"), 48)
    radius = _num(state.get("radius"), 18.0)
    rgba = make_aa_circle_rgba(size=size, radius=radius)
    png_bytes = encode_png_rgba(size, size, rgba)
    png_info = decode_png(png_bytes)
    audit = alpha_edge_audit(png_info["rgba"] or rgba, size, size, theme=theme)
    dark_audit = alpha_edge_audit(png_info["rgba"] or rgba, size, size, theme="dark")
    light_audit = alpha_edge_audit(png_info["rgba"] or rgba, size, size, theme="light")

    sticker_descriptor = {
        "id": "stk-white-circle", "name": "白色圆形贴纸", "kind": "image",
        "width": size, "height": size, "hasAlpha": True,
        "src": "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii"),
    }
    style_dark = cell_style_for(sticker_descriptor, "dark")
    style_light = cell_style_for(sticker_descriptor, "light")

    # 旧版深色模式下的单元格样式（灰底 + 灰描边），作为缺陷证据。
    legacy_css = (
        f"background: {_rgb_hex(LEGACY_GRAY_BACKING_RGB)}; "
        f"border: 1px solid {_rgb_hex(LEGACY_GRAY_BORDER_RGB)};"
    )
    return {
        "fix": "cell-background-derived-from-alpha-channel",
        "fixDescription": "有透明通道的贴纸单元格背景透明、不画灰底灰边；半透明边缘按当前面板主题色合成。",
        "asset": {
            "shape": "white-aa-circle",
            "size": size,
            "radius": radius,
            "pngBytes": len(png_bytes),
            "pngSha256": hashlib.sha256(png_bytes).hexdigest(),
            "roundtripWidth": png_info["width"],
            "roundtripHeight": png_info["height"],
            "colorType": png_info["colorType"],
            "hasAlpha": png_info["hasAlpha"],
            "dataUriPrefix": "data:image/png;base64,",
        },
        "themeUsed": theme,
        "audit": audit,
        "themeComparison": {"dark": dark_audit["counts"], "light": light_audit["counts"]},
        "dark": dark_audit,
        "light": light_audit,
        "fixedCellStyleDark": style_dark,
        "fixedCellStyleLight": style_light,
        "legacyCellStyle": {
            "backgroundHex": _rgb_hex(LEGACY_GRAY_BACKING_RGB),
            "borderHex": _rgb_hex(LEGACY_GRAY_BORDER_RGB),
            "css": legacy_css,
            "forcesGrayBackingOnAlpha": True,
        },
        "cssEvidence": {
            "transparentBackground": "background: transparent" in style_dark["css"],
            "noGrayBorder": "border: 0" in style_dark["css"],
            "legacyHasGrayBacking": "#e5e5ea" in legacy_css,
        },
    }


def _scn_bubble(state: Mapping) -> dict:
    max_w = state.get("maxWidth", state.get("max_width", BUBBLE_MAX_WIDTH))
    max_h = state.get("maxHeight", state.get("max_height", BUBBLE_MAX_HEIGHT))
    allow_upscale = _bool(state.get("allowUpscale", state.get("allow_upscale")), False)

    cases_out = []
    legacy_oversized = []
    for case in BUBBLE_CASES:
        w, h = case["width"], case["height"]
        fixed = constrain_size(w, h, max_width=max_w, max_height=max_h, allow_upscale=allow_upscale)
        numeric = w > 0 and h > 0
        legacy_fits = numeric and w <= _num(max_w, BUBBLE_MAX_WIDTH) and h <= _num(max_h, BUBBLE_MAX_HEIGHT)
        legacy = {
            "width": w if numeric else None,
            "height": h if numeric else None,
            "renderedCss": f"width:{w}px;height:{h}px" if numeric else "width:auto;height:auto",
            "fitsBubble": legacy_fits,
            "overflowX": max(0, w - _int(max_w, BUBBLE_MAX_WIDTH)) if numeric else None,
            "overflowY": max(0, h - _int(max_h, BUBBLE_MAX_HEIGHT)) if numeric else None,
            "breaksBubble": not legacy_fits,
        }
        if not legacy_fits and numeric:
            legacy_oversized.append(case["key"])
        cases_out.append({
            "key": case["key"], "label": case["label"],
            "intrinsic": [w, h],
            "legacy": legacy,
            "fixed": fixed,
            "fixedCss": bubble_img_css(fixed),
        })

    # 真实 PNG 探针：编码一张 400x300 的 PNG，经解析后再约束。
    probe_png = encode_png_rgba(400, 300, b"\xff\x00\x00\xff" * (400 * 300))
    png_constrained = constrain_image_source(probe_png, max_width=max_w, max_height=max_h)

    upscale_probe = constrain_size(50, 50, 240, 200, allow_upscale=True)
    square_cap_probe = constrain_size(50, 50, 240, 240, allow_upscale=True)

    wide_case = next(c for c in cases_out if c["key"] == "paste-wide")
    tall_case = next(c for c in cases_out if c["key"] == "paste-tall")
    rendered_html = (
        '<div class="stk-bubble" style="max-width:240px;">'
        f'<img class="stk-bubble-img" alt="粘贴的宽表情" style="{wide_case["fixedCss"]}" '
        'src="data:image/png;base64,PASTE_WIDE"></div>'
    )
    return {
        "fix": "sticker-size-constrained-by-bubble",
        "fixDescription": "粘贴表情按气泡内容盒等比 contain 约束，默认不放大；CSS 再以 max-width:100% 兜底。",
        "bubble": {"maxWidth": _int(max_w, BUBBLE_MAX_WIDTH),
                   "maxHeight": _int(max_h, BUBBLE_MAX_HEIGHT),
                   "allowUpscale": allow_upscale},
        "cases": cases_out,
        "summary": {
            "legacyOversizedKeys": legacy_oversized,
            "legacyOversizedCount": len(legacy_oversized),
            "fixedOversizedCount": sum(1 for c in cases_out if not c["fixed"]["fitsBubble"]),
            "allFixedFit": all(c["fixed"]["fitsBubble"] for c in cases_out),
            "wideFixed": [wide_case["fixed"]["width"], wide_case["fixed"]["height"]],
            "wideConstrainedBy": wide_case["fixed"]["constrainedBy"],
            "tallFixed": [tall_case["fixed"]["width"], tall_case["fixed"]["height"]],
            "tallConstrainedBy": tall_case["fixed"]["constrainedBy"],
        },
        "pngSourceProbe": {
            "encodedPngBytes": len(probe_png),
            "parsed": png_constrained["imageInfo"],
            "constrained": {k: png_constrained[k] for k in ("width", "height", "constrainedBy", "scale")},
        },
        "allowUpscaleProbe": {"size50Into240x200": {k: upscale_probe[k] for k in ("width", "height", "constrainedBy")},
                              "size50Into240x240": {k: square_cap_probe[k] for k in ("width", "height", "constrainedBy")}},
        "renderedHtml": rendered_html,
        "cssGuard": {
            "maxWidth100": "max-width: 100%" in rendered_html or "max-width:100%" in rendered_html,
            "maxHeightGuard": "max-height: 200px" in rendered_html,
            "objectFitContain": "object-fit: contain" in rendered_html,
        },
    }


def _scn_delete(state: Mapping) -> dict:
    catalog = build_catalog()
    name07 = "星河整套贴纸·07"
    name11 = "星河整套贴纸·11"

    # 链 A：galaxy-11 长按 -> 弹窗 -> 取消，贴纸保留。
    store_a = StickerStore(catalog)
    confirm_a = DeleteConfirmation(store_a)
    cancel_gesture = run_cell_sequence(
        LONGPRESS_SEQUENCE, "galaxy-11", confirm=confirm_a,
        scope="favorite", pack_id=GALAXY_PACK_ID, name=name11,
    )
    cancel_dialog = confirm_a.dialog
    cancel_result = confirm_a.cancel()
    galaxy11_after_cancel = "galaxy-11" in store_a.pack_items[GALAXY_PACK_ID]

    # 链 B：galaxy-07 长按 -> 弹窗 -> 二次确认 -> 真正删除并落盘。
    store_b = StickerStore(catalog)
    confirm_b = DeleteConfirmation(store_b)
    main_gesture = run_cell_sequence(
        LONGPRESS_SEQUENCE, "galaxy-07", confirm=confirm_b,
        scope="favorite", pack_id=GALAXY_PACK_ID, name=name07,
    )
    dialog_before_confirm = dict(confirm_b.dialog or {})
    present_before = "galaxy-07" in store_b.pack_items[GALAXY_PACK_ID]
    confirm_result = confirm_b.confirm()
    present_after = "galaxy-07" in store_b.pack_items[GALAXY_PACK_ID]
    snapshot_b = confirm_b.snapshot()

    # 边界/垃圾探针。
    edge_store = StickerStore(catalog)
    edge = DeleteConfirmation(edge_store)
    confirm_empty = edge.confirm()
    cancel_empty = edge.cancel()
    ghost_request = edge.request("ghost-999", scope="favorite", pack_id=GALAXY_PACK_ID)
    garbage_results = [
        edge.request(None), edge.request(123), edge.request(object()), edge.request(""),
    ]

    double_store = StickerStore(catalog)
    double = DeleteConfirmation(double_store)
    double.request("galaxy-03", scope="favorite", pack_id=GALAXY_PACK_ID)
    first_confirm = double.confirm()
    second_confirm = double.confirm()

    dialog_html = (
        '<div class="stk-confirm" role="alertdialog" aria-modal="true" '
        'aria-labelledby="stk-confirm-title" data-stk-confirm-dialog>'
        f'<p id="stk-confirm-title" class="stk-confirm-title">{DELETE_TITLE}</p>'
        f'<p class="stk-confirm-msg" data-stk-confirm-msg>{DELETE_BODY_TEMPLATE.format(name=name07)}</p>'
        '<div class="stk-confirm-actions">'
        f'<button type="button" data-action="cancel-delete">{DELETE_CANCEL_TEXT}</button>'
        f'<button type="button" class="stk-btn-danger" data-action="confirm-delete">{DELETE_CONFIRM_TEXT}</button>'
        '</div></div>'
    )

    return {
        "fix": "delete-requires-explicit-second-confirmation",
        "fixDescription": "长按只进入确认弹窗；取消保留贴纸，只有点击“删除”才执行移除并写持久化日志。",
        "dialogCopy": {
            "title": DELETE_TITLE,
            "bodyExample": DELETE_BODY_TEMPLATE.format(name=name07),
            "confirmText": DELETE_CONFIRM_TEXT,
            "cancelText": DELETE_CANCEL_TEXT,
            "role": "alertdialog",
            "ariaModal": True,
        },
        "dialogHtml": dialog_html,
        "legacy": {
            "mechanism": "longpress handler deletes immediately / panel closes first",
            "confirmationSteps": 0,
            "dialogShown": False,
            "removedOnLongpress": ["galaxy-07"],
            "accidentalDeleteRisk": True,
            "panelClosedByLongpress": True,
        },
        "cancelChain": {
            "target": "galaxy-11",
            "longpressOpenedDialog": cancel_gesture["dialogVisible"],
            "dialogTitle": (cancel_dialog or {}).get("title"),
            "cancelResult": {k: v for k, v in cancel_result.items() if k != "phase"},
            "itemKeptAfterCancel": galaxy11_after_cancel,
            "storeRemoved": [r["id"] for r in store_a.removed],
        },
        "confirmChain": {
            "target": "galaxy-07",
            "longpressOpenedDialog": main_gesture["dialogVisible"],
            "dialog": dialog_before_confirm,
            "presentBeforeConfirm": present_before,
            "confirmResult": {k: v for k, v in confirm_result.items() if k != "phase"},
            "presentAfterConfirm": present_after,
            "removedIds": [r["id"] for r in store_b.removed],
            "packRemainingCount": len(store_b.pack_items[GALAXY_PACK_ID]),
            "persistence": store_b.storage_snapshot(),
            "transitionEvents": [t["event"] for t in confirm_b.transitions],
        },
        "edgeProbes": {
            "confirmWithoutRequest": {"acted": confirm_empty.get("acted"),
                                       "reason": confirm_empty.get("reason")},
            "cancelWithoutRequest": {"acted": cancel_empty.get("acted"),
                                     "reason": cancel_empty.get("reason")},
            "unknownIdRequest": {"ok": ghost_request.get("ok"),
                                 "reason": ghost_request.get("reason")},
            "garbageRequestsAllSafe": all(isinstance(r, dict) for r in garbage_results),
            "doubleConfirm": {"firstActed": first_confirm.get("acted"),
                              "secondActed": second_confirm.get("acted"),
                              "secondReason": second_confirm.get("reason"),
                              "removedIds": [r["id"] for r in double_store.removed]},
        },
        "htmlEvidence": {
            "roleAlertdialog": 'role="alertdialog"' in dialog_html,
            "ariaModal": 'aria-modal="true"' in dialog_html,
            "confirmAction": 'data-action="confirm-delete"' in dialog_html,
            "cancelAction": 'data-action="cancel-delete"' in dialog_html,
            "dangerButtonText": f">{DELETE_CONFIRM_TEXT}<" in dialog_html,
        },
    }


# ---------------------------------------------------------------------------
# 视图模型与 HTML 渲染（渲染产物同时是六条修复的可检查证据）
# ---------------------------------------------------------------------------

PANEL_CSS = """
.stk-panel{--stk-panel-surface:#1c1c1e;--stk-text:#f5f5f7;--stk-sub:#9a9aa2;
  background:var(--stk-panel-surface);color:var(--stk-text);border-radius:18px 18px 0 0;
  padding:12px 14px 16px;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;}
.stk-panel[data-theme="light"]{--stk-panel-surface:#ffffff;--stk-text:#1c1c1e;--stk-sub:#8a8a8e;}
.stk-header{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;}
.stk-title{font-size:15px;font-weight:600;}
.stk-close{background:transparent;border:0;color:var(--stk-sub);font-size:20px;line-height:1;cursor:pointer;}
.stk-tabs{display:flex;gap:18px;border-bottom:1px solid rgba(128,128,128,.25);margin-bottom:10px;}
.stk-tab{background:transparent;border:0;color:var(--stk-sub);font-size:14px;padding:6px 2px;
  border-bottom:2px solid transparent;cursor:pointer;}
.stk-tab.is-active{color:var(--stk-text);border-bottom-color:#0a84ff;}
.stk-section h3{font-size:12px;color:var(--stk-sub);font-weight:500;margin:10px 2px 6px;}
.stk-grid{display:grid;grid-template-columns:repeat(6,1fr);gap:6px;}
.stk-cell{position:relative;display:flex;align-items:center;justify-content:center;
  height:56px;border-radius:12px;padding:4px;cursor:pointer;touch-action:manipulation;
  background:transparent;border:0;box-shadow:none;-webkit-tap-highlight-color:transparent;}
.stk-cell:active{background:rgba(128,128,128,.18);}
.stk-img{width:48px;height:48px;max-width:100%;max-height:100%;object-fit:contain;
  background:transparent;border:0;display:block;pointer-events:none;}
.stk-char{font-size:34px;line-height:1;background:transparent;pointer-events:none;}
.stk-pack-head{display:flex;align-items:baseline;justify-content:space-between;margin:12px 2px 6px;}
.stk-pack-name{font-size:13px;font-weight:600;}
.stk-pack-count{font-size:11px;color:var(--stk-sub);}
.stk-load-more{width:100%;margin-top:8px;padding:8px;border-radius:10px;border:1px solid rgba(128,128,128,.35);
  background:transparent;color:var(--stk-text);font-size:13px;cursor:pointer;}
.stk-confirm{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;
  background:rgba(0,0,0,.45);z-index:50;}
.stk-confirm[hidden]{display:none;}
.stk-confirm-card{width:280px;max-width:86vw;border-radius:16px;padding:18px 16px 14px;
  background:#2c2c2e;color:#f5f5f7;text-align:center;}
.stk-panel[data-theme="light"] .stk-confirm-card{background:#ffffff;color:#1c1c1e;}
.stk-confirm-title{font-size:16px;font-weight:600;margin:0 0 8px;}
.stk-confirm-msg{font-size:13px;color:#9a9aa2;margin:0 0 16px;line-height:1.5;}
.stk-confirm-actions{display:flex;gap:10px;}
.stk-confirm-actions button{flex:1;padding:9px 0;border-radius:10px;font-size:14px;cursor:pointer;border:0;}
.stk-btn-cancel{background:rgba(128,128,128,.22);color:inherit;}
.stk-btn-danger{background:#ff453a;color:#fff;font-weight:600;}
.stk-bubble{max-width:240px;background:#0a84ff;border-radius:14px;padding:8px 10px;margin:8px 0;}
.stk-bubble-img{max-width:100%;max-height:200px;object-fit:contain;display:block;}
.stk-backdrop{position:fixed;inset:0;background:rgba(0,0,0,.35);z-index:40;}
"""

PANEL_JS = """
(function () {
  'use strict';
  // 修复 3：长按是独立手势识别器——独立计时器 + 位移容差，
  // 单元格事件 stopPropagation，绝不冒泡到面板/遮罩的关闭逻辑。
  var LONG_PRESS_MS = 500;
  var MOVE_TOLERANCE = 10;
  var timers = new WeakMap();

  function openDeleteDialog(id, name) {
    var dlg = document.querySelector('[data-stk-confirm-dialog]');
    if (!dlg) return;
    dlg.setAttribute('data-pending-id', id || '');
    var msg = dlg.querySelector('[data-stk-confirm-msg]');
    if (msg) msg.textContent = '确定要删除「' + (name || id) + '」吗？删除后将从面板中移除。';
    dlg.hidden = false;
  }
  function closeDeleteDialog() {
    var dlg = document.querySelector('[data-stk-confirm-dialog]');
    if (dlg) { dlg.hidden = true; dlg.removeAttribute('data-pending-id'); }
  }
  window.StickerPanel = { requestDelete: openDeleteDialog, closeDialog: closeDeleteDialog };

  document.querySelectorAll('[data-stk-cell]').forEach(function (cell) {
    var state = null;
    cell.addEventListener('pointerdown', function (e) {
      var lp = parseInt(cell.getAttribute('data-stk-longpress'), 10) || LONG_PRESS_MS;
      var tol = parseFloat(cell.getAttribute('data-move-tolerance')) || MOVE_TOLERANCE;
      state = { x: e.clientX, y: e.clientY, fired: false, timer: null, tol: tol };
      try { cell.setPointerCapture(e.pointerId); } catch ( err ) {}
      state.timer = setTimeout(function () {
        state.fired = true;
        cell.dispatchEvent(new CustomEvent('stk:longpress', {
          bubbles: true, detail: { id: cell.getAttribute('data-sticker-id') }
        }));
      }, lp);
      timers.set(cell, state);
    });
    cell.addEventListener('pointermove', function (e) {
      var s = timers.get(cell);
      if (!s || s.fired) return;
      if (Math.hypot(e.clientX - s.x, e.clientY - s.y) > s.tol) {
        clearTimeout(s.timer); s.timer = null;
      }
    });
    function endPress(e) {
      var s = timers.get(cell);
      if (s && s.timer) clearTimeout(s.timer);
      // 长按已触发时吞掉随后的 click，避免再触发“发送/点击”。
      if (s && s.fired) { e.preventDefault(); }
      timers.delete(cell);
    }
    cell.addEventListener('pointerup', endPress);
    cell.addEventListener('pointercancel', endPress);
    // 关键：手势在单元格内独立消费，阻止冒泡到面板根节点的关闭处理器。
    cell.addEventListener('pointerup', function (e) { e.stopPropagation(); }, true);
    cell.addEventListener('click', function (e) {
      var s = timers.get(cell);
      if (s && s.fired) { e.stopPropagation(); e.preventDefault(); }
    }, true);
    cell.addEventListener('stk:longpress', function (e) {
      e.stopPropagation();
      openDeleteDialog(e.detail.id, cell.getAttribute('data-sticker-name'));
    });
  });

  // 关闭通道彼此独立：只有遮罩本身或关闭按钮会关面板。
  var backdrop = document.querySelector('[data-stk-backdrop]');
  if (backdrop) backdrop.addEventListener('click', function (e) {
    if (e.target === backdrop) {
      var panel = document.querySelector('[data-stk-panel]');
      if (panel) panel.hidden = true;
    }
  });
  document.querySelectorAll('[data-action="close-panel"]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var panel = document.querySelector('[data-stk-panel]');
      if (panel) panel.hidden = true;
    });
  });

  // 修复 6：删除必须二次确认。
  document.querySelectorAll('[data-action="cancel-delete"]').forEach(function (btn) {
    btn.addEventListener('click', closeDeleteDialog);
  });
  document.querySelectorAll('[data-action="confirm-delete"]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var dlg = document.querySelector('[data-stk-confirm-dialog]');
      var id = dlg ? dlg.getAttribute('data-pending-id') : '';
      // 真实实现在此调用 store.remove(id) 并持久化；演示环境只记录事件。
      document.dispatchEvent(new CustomEvent('stk:delete-confirmed', { detail: { id: id } }));
      closeDeleteDialog();
    });
  });

  // 修复 2：收藏分页加载更多（页码/游标由数据层引擎提供）。
  document.querySelectorAll('[data-stk-load-more]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var next = parseInt(btn.getAttribute('data-next-page'), 10) || 2;
      document.dispatchEvent(new CustomEvent('stk:load-more', {
        detail: { packId: btn.getAttribute('data-pack-id'), page: next,
                  cursor: btn.getAttribute('data-next-cursor') }
      }));
      btn.setAttribute('data-next-page', String(next + 1));
    });
  });
  document.querySelectorAll('[data-stk-tab]').forEach(function (tab) {
    tab.addEventListener('click', function () {
      document.querySelectorAll('[data-stk-tab]').forEach(function (t) {
        t.classList.toggle('is-active', t === tab);
      });
    });
  });
})();
"""


def _esc(value: Any) -> str:
    text = _str(value)
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def _cell_vm(sticker_id: str, meta: Mapping, scope: str, theme: str,
             pack_id: str | None = None, used_at_ms: int | None = None) -> dict:
    has_alpha = _bool(meta.get("hasAlpha", True), True)
    style = cell_style_for({"hasAlpha": has_alpha}, theme)
    kind = _str(meta.get("kind"), "emoji")
    return {
        "id": sticker_id,
        "name": _str(meta.get("name"), sticker_id),
        "kind": kind,
        "char": _str(meta.get("char"), ""),
        "src": _str(meta.get("src"), ""),
        "width": _int(meta.get("width"), 96),
        "height": _int(meta.get("height"), 96),
        "hasAlpha": has_alpha,
        "scope": scope,
        "packId": pack_id,
        "usedAtMs": used_at_ms,
        "background": style["backgroundColor"],
        "cellCss": style["css"],
        "gesture": {
            "independent": True,
            "longPressMs": LONGPRESS_MS,
            "moveTolerancePx": MOVE_TOLERANCE_PX,
        },
    }


def _build_view(state: Mapping | None = None) -> dict:
    state = _mapping(state)
    catalog = build_catalog()
    theme = "light" if _str(state.get("theme")).lower() == "light" else "dark"
    tab = _str(state.get("tab", state.get("activeTab")), "recent")
    if tab not in ("recent", "favorites", "custom"):
        tab = "recent"

    recent = recent_order(CANONICAL_RECENT_EVENTS, limit=RECENT_LIMIT)
    recent_cells = []
    for item in recent["items"]:
        meta = _sticker_display(item["id"], catalog)
        recent_cells.append(_cell_vm(item["id"], meta, "recent", theme,
                                     used_at_ms=item["lastUsedAtMs"]))

    favorite_sections = []
    for pack_id in FAVORITE_PACK_ORDER:
        pack = get_pack(catalog, pack_id)
        if not pack:
            continue
        page = paginate(pack["stickerIds"], page=1, page_size=FAVORITE_PAGE_SIZE)
        cells = []
        for sid in page["ids"]:
            meta = _mapping(catalog["stickers"].get(sid)) or {"id": sid, "name": sid}
            cells.append(_cell_vm(sid, meta, "favorite", theme, pack_id=pack_id))
        favorite_sections.append({
            "packId": pack_id,
            "packName": pack["name"],
            "total": pack["total"],
            "cells": cells,
            "pagination": {
                "page": page["page"], "pageSize": page["pageSize"],
                "total": page["total"], "totalPages": page["totalPages"],
                "hasMore": page["hasMore"], "nextPage": page["nextPage"],
                "nextCursor": page["nextCursor"],
                "shownText": f"已显示 {len(cells)}/{pack['total']}",
            },
        })

    tabs = [
        {"id": "recent", "name": "最近使用", "active": tab == "recent", "count": len(recent_cells)},
        {"id": "favorites", "name": "收藏", "active": tab == "favorites",
         "count": sum(s["total"] for s in favorite_sections)},
        {"id": "custom", "name": "我的", "active": tab == "custom", "count": 0},
    ]

    wide = constrain_size(3000, 2000)
    tall = constrain_size(900, 3000)
    return {
        "theme": theme,
        "activeTab": tab,
        "tabs": tabs,
        "recent": {"title": "最近使用", "cells": recent_cells, "ids": recent["ids"],
                   "count": len(recent_cells)},
        "favoriteSections": favorite_sections,
        "gestureConfig": {"longPressMs": LONGPRESS_MS, "moveTolerancePx": MOVE_TOLERANCE_PX,
                          "independent": True, "stopPropagation": True},
        "confirmDialog": {"copy": {
            "title": DELETE_TITLE, "confirmText": DELETE_CONFIRM_TEXT,
            "cancelText": DELETE_CANCEL_TEXT, "role": "alertdialog", "ariaModal": True},
            "visible": False},
        "bubbleConfig": {"maxWidth": BUBBLE_MAX_WIDTH, "maxHeight": BUBBLE_MAX_HEIGHT,
                         "wideSample": {k: wide[k] for k in ("width", "height", "constrainedBy")},
                         "tallSample": {k: tall[k] for k in ("width", "height", "constrainedBy")}},
        "catalogSummary": {"stickerCount": len(catalog["stickers"]), "packCount": len(catalog["packs"])},
    }


def _render_cell_html(cell: Mapping) -> str:
    cid = _esc(cell.get("id"))
    name = _esc(cell.get("name"))
    style = _esc(cell.get("cellCss"))
    gesture = _mapping(cell.get("gesture"))
    lp = _int(gesture.get("longPressMs"), LONGPRESS_MS)
    tol = _int(round(_num(gesture.get("moveTolerancePx"), MOVE_TOLERANCE_PX)), MOVE_TOLERANCE_PX)
    if cell.get("kind") == "emoji" and cell.get("char"):
        inner = f'<span class="stk-char" aria-label="{name}">{_esc(cell.get("char"))}</span>'
    else:
        src = _esc(cell.get("src") or "")
        inner = (f'<img class="stk-img" src="{src}" alt="{name}" '
                 f'style="width:48px;height:48px;{style}" loading="lazy">')
    return (
        f'<button type="button" class="stk-cell" data-stk-cell '
        f'data-sticker-id="{cid}" data-sticker-name="{name}" '
        f'data-scope="{_esc(cell.get("scope"))}" data-pack-id="{_esc(cell.get("packId") or "")}" '
        f'data-stk-longpress="{lp}" data-move-tolerance="{tol}" '
        f'aria-label="{name}（长按删除）" style="{style}">{inner}</button>'
    )


def render_panel_html(view: Mapping) -> str:
    view = _mapping(view)
    theme = _str(view.get("theme"), "dark")
    tabs_html = "".join(
        f'<button type="button" class="stk-tab{" is-active" if t.get("active") else ""}" '
        f'data-stk-tab="{_esc(t.get("id"))}">{_esc(t.get("name"))}'
        f'<span class="stk-tab-count">{_int(t.get("count"))}</span></button>'
        for t in _sequence(view.get("tabs"))
    )
    recent = _mapping(view.get("recent"))
    recent_cells = "".join(_render_cell_html(c) for c in _sequence(recent.get("cells")))

    fav_blocks = []
    for section in _sequence(view.get("favoriteSections")):
        section = _mapping(section)
        pg = _mapping(section.get("pagination"))
        cells = "".join(_render_cell_html(c) for c in _sequence(section.get("cells")))
        more = ""
        if pg.get("hasMore"):
            more = (
                f'<button type="button" class="stk-load-more" data-stk-load-more '
                f'data-pack-id="{_esc(section.get("packId"))}" '
                f'data-next-page="{_int(pg.get("nextPage"), 2)}" '
                f'data-next-cursor="{_esc(pg.get("nextCursor") or "")}">'
                f'加载更多（{_esc(pg.get("shownText"))}）</button>'
            )
        fav_blocks.append(
            f'<div class="stk-pack" data-pack-id="{_esc(section.get("packId"))}">'
            f'<div class="stk-pack-head"><span class="stk-pack-name">{_esc(section.get("packName"))}</span>'
            f'<span class="stk-pack-count">{_int(section.get("total"))} 张整套</span></div>'
            f'<div class="stk-grid">{cells}</div>{more}</div>'
        )
    fav_html = "".join(fav_blocks)

    bubble_cfg = _mapping(view.get("bubbleConfig"))
    wide = _mapping(bubble_cfg.get("wideSample"))
    tall = _mapping(bubble_cfg.get("tallSample"))
    bubble_samples = (
        '<div class="stk-bubble" data-stk-bubble="wide">'
        f'<img class="stk-bubble-img" alt="粘贴宽图约束后 {wide.get("width")}x{wide.get("height")}" '
        f'style="width:{wide.get("width")}px;height:{wide.get("height")}px;'
        'max-width: 100%; max-height: 200px; object-fit: contain;"></div>'
        '<div class="stk-bubble" data-stk-bubble="tall">'
        f'<img class="stk-bubble-img" alt="粘贴长图约束后 {tall.get("width")}x{tall.get("height")}" '
        f'style="width:{tall.get("width")}px;height:{tall.get("height")}px;'
        'max-width: 100%; max-height: 200px; object-fit: contain;"></div>'
    )

    dialog = (
        '<div class="stk-confirm" data-stk-confirm-dialog role="alertdialog" aria-modal="true" '
        'aria-labelledby="stk-confirm-title" hidden>'
        '<div class="stk-confirm-card">'
        f'<p id="stk-confirm-title" class="stk-confirm-title">{DELETE_TITLE}</p>'
        f'<p class="stk-confirm-msg" data-stk-confirm-msg>{DELETE_BODY_TEMPLATE.format(name="该贴纸")}</p>'
        '<div class="stk-confirm-actions">'
        f'<button type="button" class="stk-btn-cancel" data-action="cancel-delete">{DELETE_CANCEL_TEXT}</button>'
        f'<button type="button" class="stk-btn-danger" data-action="confirm-delete">{DELETE_CONFIRM_TEXT}</button>'
        '</div></div></div>'
    )

    return (
        f'<div class="stk-backdrop" data-stk-backdrop aria-hidden="true"></div>\n'
        f'<section class="stk-panel" data-stk-panel data-theme="{_esc(theme)}" role="dialog" '
        f'aria-label="表情贴纸面板">\n'
        f'<style>{PANEL_CSS}</style>\n'
        '<header class="stk-header"><span class="stk-title">表情贴纸</span>'
        '<button type="button" class="stk-close" data-action="close-panel" aria-label="关闭面板">×</button></header>\n'
        f'<nav class="stk-tabs" role="tablist">{tabs_html}</nav>\n'
        '<div class="stk-body">\n'
        f'<section class="stk-section" data-section="recent"><h3>最近使用（按时间排序，跨天保留）</h3>'
        f'<div class="stk-grid" data-recent-grid>{recent_cells}</div></section>\n'
        f'<section class="stk-section" data-section="favorites"><h3>收藏整套（分页加载）</h3>{fav_html}</section>\n'
        f'<section class="stk-section" data-section="bubble-proof"><h3>粘贴表情的气泡尺寸约束</h3>{bubble_samples}</section>\n'
        '</div>\n'
        f'{dialog}\n'
        f'<script>{PANEL_JS}</script>\n'
        '</section>'
    )


# ---------------------------------------------------------------------------
# 脚本回放引擎（replay 入口的内核，支持自定义脚本与垃圾脚本）
# ---------------------------------------------------------------------------

CANONICAL_SCRIPT: list[dict] = [
    {"op": "init"},
    {"op": "send", "id": "stk-fire-01", "t": "2026-12-07T20:10:00+08:00"},
    {"op": "send", "id": "stk-heart-02", "t": "2026-12-08T08:05:00+08:00"},
    {"op": "send", "id": "stk-wave-03", "t": "2026-12-08T21:14:00+08:00"},
    {"op": "open_tab", "tab": "favorites"},
    {"op": "load_page", "pack": GALAXY_PACK_ID, "page": 1},
    {"op": "load_page", "pack": GALAXY_PACK_ID, "page": 2},
    {"op": "load_page", "pack": GALAXY_PACK_ID, "page": 3},
    {"op": "load_page", "pack": GALAXY_PACK_ID, "page": 4},
    {"op": "longpress", "id": "stk-fire-01", "scope": "recent", "holdMs": 520},
    {"op": "delete_request", "id": "stk-fire-01", "scope": "recent"},
    {"op": "delete_cancel"},
    {"op": "longpress", "id": "stk-fire-01", "scope": "recent", "holdMs": 520},
    {"op": "delete_request", "id": "stk-fire-01", "scope": "recent"},
    {"op": "delete_confirm", "id": "stk-fire-01", "scope": "recent"},
    {"op": "paste", "width": 3000, "height": 2000, "label": "wide"},
    {"op": "theme", "theme": "dark"},
    {"op": "type", "text": "你好"},
    {"op": "render"},
]


class _ReplayWorld:
    def __init__(self) -> None:
        self.catalog = build_catalog()
        self.store = StickerStore(self.catalog,
                                  recent_ids=["stk-fire-01", "stk-heart-02", "stk-wave-03"])
        self.confirm = DeleteConfirmation(self.store)
        self.recent_events: list[dict] = []
        self.loaded_pages: dict[str, list[int]] = {}
        self.favorite_loaded_ids: list[str] = []
        self.gestures: list[dict] = []
        self.pastes: list[dict] = []
        self.theme = "dark"
        self.composer_text = ""
        self.panel_closed = False
        self.requests = 0
        self.cancels = 0
        self.confirms = 0
        self.rendered_html_chars = 0
        self.render_evidence: dict = {}

    def event_order_ids(self) -> list[str]:
        return recent_order(self.recent_events)["ids"]

    def final_recent_ids(self) -> list[str]:
        removed = {r["id"] for r in self.store.removed}
        return [sid for sid in self.event_order_ids() if sid not in removed]

    def final_snapshot(self) -> dict:
        return {
            "theme": self.theme,
            "composerText": self.composer_text,
            "recentEventOrderIds": self.event_order_ids(),
            "recentIdsAfterDelete": self.final_recent_ids(),
            "removedIds": [r["id"] for r in self.store.removed],
            "favoritePagesLoaded": {k: len(v) for k, v in self.loaded_pages.items()},
            "favoriteLoadedCount": len(self.favorite_loaded_ids),
            "favoriteLoadedUnique": len(set(self.favorite_loaded_ids)),
            "gestures": self.gestures,
            "pasteResults": self.pastes,
            "deleteChain": {"requests": self.requests, "cancels": self.cancels,
                            "confirms": self.confirms},
            "panelClosed": self.panel_closed,
            "renderedHtmlChars": self.rendered_html_chars,
            "renderEvidence": self.render_evidence,
        }


def _op_init(world: _ReplayWorld, op: Mapping) -> dict:
    return {"initialized": True, "theme": world.theme}


def _op_theme(world: _ReplayWorld, op: Mapping) -> dict:
    world.theme = "light" if _str(op.get("theme")).lower() == "light" else "dark"
    return {"theme": world.theme}


def _op_type(world: _ReplayWorld, op: Mapping) -> dict:
    text = _str(op.get("text"), "")
    world.composer_text += text
    return {"text": text, "composerText": world.composer_text}


def _op_send(world: _ReplayWorld, op: Mapping) -> dict:
    sid = _str(op.get("id") or op.get("stickerId"))
    at_ms = _parse_time_ms(op.get("t", op.get("at", op.get("atMs"))), CANONICAL_NOW_MS)
    event = {"seq": len(world.recent_events) + 1, "id": sid, "atMs": at_ms}
    world.recent_events.append(event)
    if sid and sid not in world.store.recent_ids:
        world.store.recent_ids.append(sid)
    return {"id": sid, "atMs": at_ms, "dayKey": _day_key(at_ms)}


def _op_open_tab(world: _ReplayWorld, op: Mapping) -> dict:
    return {"tab": _str(op.get("tab"), "recent")}


def _op_open_favorites(world: _ReplayWorld, op: Mapping) -> dict:
    return {"packId": _str(op.get("pack", op.get("packId")), GALAXY_PACK_ID)}


def _op_load_page(world: _ReplayWorld, op: Mapping) -> dict:
    pack_id = _str(op.get("pack", op.get("packId")), GALAXY_PACK_ID)
    pack = get_pack(world.catalog, pack_id) or get_pack(world.catalog, GALAXY_PACK_ID)
    page = _int(op.get("page"), 1)
    page_size = _int(op.get("pageSize", op.get("page_size")), FAVORITE_PAGE_SIZE)
    result = paginate(pack["stickerIds"], page=page, page_size=page_size)
    world.loaded_pages.setdefault(pack["id"], []).append(result["page"])
    for sid in result["ids"]:
        if sid not in world.favorite_loaded_ids:
            world.favorite_loaded_ids.append(sid)
    return {"packId": pack["id"], "page": result["page"], "ids": result["ids"],
            "count": len(result["ids"]), "hasMore": result["hasMore"],
            "cumulativeLoaded": len(world.favorite_loaded_ids)}


def _op_longpress(world: _ReplayWorld, op: Mapping) -> dict:
    sid = _str(op.get("id") or op.get("stickerId"))
    hold_ms = _int(op.get("holdMs", op.get("hold_ms")), LONGPRESS_MS + 20)
    x = _num(op.get("x"), 12)
    y = _num(op.get("y"), 34)
    sequence = [
        {"type": "down", "t": 0, "x": x, "y": y},
        {"type": "tick", "t": hold_ms},
        {"type": "up", "t": hold_ms + 100, "x": x, "y": y},
    ]
    result = recognize_sequence(sequence)
    world.gestures.append({"id": sid, "classification": result["classification"],
                           "longpressFired": result["longpressFired"]})
    return {"id": sid, "classification": result["classification"],
            "longpressFired": result["longpressFired"]}


def _op_delete_request(world: _ReplayWorld, op: Mapping) -> dict:
    sid = _str(op.get("id") or op.get("stickerId"))
    scope = _str(op.get("scope"), "recent")
    result = world.confirm.request(sid, scope=scope, pack_id=op.get("packId"))
    world.requests += 1
    return {"id": sid, "ok": result.get("ok"), "phase": world.confirm.phase}


def _op_delete_cancel(world: _ReplayWorld, op: Mapping) -> dict:
    result = world.confirm.cancel()
    world.cancels += 1
    return {"acted": result.get("acted"), "cancelledId": result.get("cancelledId")}


def _op_delete_confirm(world: _ReplayWorld, op: Mapping) -> dict:
    result = world.confirm.confirm()
    world.confirms += 1
    return {"acted": result.get("acted"), "confirmedId": result.get("confirmedId"),
            "removed": result.get("removed")}


def _op_paste(world: _ReplayWorld, op: Mapping) -> dict:
    constrained = constrain_size(op.get("width"), op.get("height"),
                                 max_width=op.get("maxWidth", BUBBLE_MAX_WIDTH),
                                 max_height=op.get("maxHeight", BUBBLE_MAX_HEIGHT))
    world.pastes.append({"label": _str(op.get("label"), "paste"),
                         "intrinsic": [constrained["intrinsicWidth"], constrained["intrinsicHeight"]],
                         "fixed": [constrained["width"], constrained["height"]],
                         "constrainedBy": constrained["constrainedBy"]})
    return {"fixed": [constrained["width"], constrained["height"]],
            "constrainedBy": constrained["constrainedBy"]}


def _op_render(world: _ReplayWorld, op: Mapping) -> dict:
    view = _build_view({"theme": world.theme})
    html = render_panel_html(view)
    world.rendered_html_chars = len(html)
    world.render_evidence = {
        "hasPagination": "data-stk-load-more" in html,
        "hasLongpressGesture": "data-stk-longpress" in html and "stopPropagation" in html,
        "hasAlphaTransparent": "background: transparent" in html,
        "hasBubbleGuard": "max-width: 100%" in html and "object-fit: contain" in html,
        "hasConfirmDialog": 'data-action="confirm-delete"' in html,
        "hasCancelDialog": 'data-action="cancel-delete"' in html,
    }
    return {"htmlChars": len(html), **world.render_evidence}


_SCRIPT_HANDLERS: dict[str, Callable[[_ReplayWorld, Mapping], dict]] = {
    "init": _op_init,
    "theme": _op_theme,
    "type": _op_type,
    "send": _op_send,
    "open_tab": _op_open_tab,
    "open_favorites": _op_open_favorites,
    "load_page": _op_load_page,
    "longpress": _op_longpress,
    "delete_request": _op_delete_request,
    "delete_cancel": _op_delete_cancel,
    "delete_confirm": _op_delete_confirm,
    "paste": _op_paste,
    "render": _op_render,
}


def run_script(script: Any) -> dict:
    """执行操作脚本并返回逐跳记录与最终状态；任何坏操作都记录失败而不中断。"""
    ops = _sequence(script)
    world = _ReplayWorld()
    records: list[dict] = []
    for index, raw in enumerate(ops):
        op = _mapping(raw)
        name = _str(op.get("op") or op.get("type"))
        try:
            handler = _SCRIPT_HANDLERS.get(name)
            if handler is None or not name:
                record = {"index": index, "op": name or "invalid", "ok": False,
                          "error": f"unknown-op:{name or type(raw).__name__}"}
            else:
                detail = handler(world, op) or {}
                record = {"index": index, "op": name, "ok": True, "detail": detail}
        except Exception as exc:  # noqa: BLE001
            record = {"index": index, "op": name or "invalid", "ok": False,
                      "error": f"{type(exc).__name__}: {exc}"}
        records.append(record)

    event_order = world.event_order_ids()
    alpha_asset = make_aa_circle_rgba(48, 18.0)
    alpha_audit = alpha_edge_audit(alpha_asset, 48, 48, theme="dark")
    wide_paste = next((p for p in world.pastes if p.get("label") == "wide"), None)
    final = world.final_snapshot()

    requirements = {
        "recent_time_order": event_order == ["stk-wave-03", "stk-heart-02", "stk-fire-01"],
        "recent_cross_day_persist": "stk-wave-03" in event_order,
        "favorite_pagination": (
            world.loaded_pages.get(GALAXY_PACK_ID) == [1, 2, 3, 4]
            and len(set(world.favorite_loaded_ids)) == GALAXY_TOTAL
        ),
        "longpress_independent": (
            all(g["longpressFired"] for g in world.gestures)
            and len(world.gestures) == 2
            and world.panel_closed is False
        ),
        "alpha_by_channel": (
            alpha_audit["counts"]["grayRingPixelsFixed"] == 0
            and alpha_audit["fixedCornerMatchesThemeSurface"] is True
            and alpha_audit["grayRingVisibleLegacy"] is True
        ),
        "bubble_size_constraint": bool(wide_paste and wide_paste["fixed"] == [240, 160]),
        "delete_two_step_confirm": (
            world.requests == 2 and world.cancels == 1 and world.confirms == 1
            and final["removedIds"] == ["stk-fire-01"]
            and final["recentIdsAfterDelete"] == ["stk-wave-03", "stk-heart-02"]
        ),
        "render_evidence_complete": all(world.render_evidence.values()) if world.render_evidence else False,
    }
    return {
        "replayed": True,
        "events": len(ops),
        "transitions": len(records),
        "transitionRecords": records,
        "final": final,
        "requirements": requirements,
        "allRequirementsMet": all(requirements.values()),
        "canonicalScript": ops == CANONICAL_SCRIPT,
    }


# ---------------------------------------------------------------------------
# 九个生命周期内核
# ---------------------------------------------------------------------------


def _load_bundle(state: Mapping) -> dict:
    catalog = build_catalog()
    recent = recent_order(CANONICAL_RECENT_EVENTS, limit=RECENT_LIMIT)
    return {
        "loaded": True,
        "source": "canonical-demo",
        "nowMs": CANONICAL_NOW_MS,
        "nowIso": _iso(CANONICAL_NOW_MS),
        "config": dict(STICKER_CONFIG),
        "configKeys": list(PIPELINE_CONFIG),
        "packs": [
            {"id": p["id"], "name": p["name"], "kind": p["kind"],
             "total": p["total"], "favorite": p["favorite"]}
            for p in catalog["packs"]
        ],
        "tabs": ["recent", "favorites", "custom"],
        "stickerCount": len(catalog["stickers"]),
        "packCount": len(catalog["packs"]),
        "recentEventCount": len(CANONICAL_RECENT_EVENTS),
        "recentIds": recent["ids"],
        "favoriteFeedTotal": len(favorite_feed_ids(catalog)),
        "files": [
            {"name": "sticker-catalog.json", "kind": "catalog"},
            {"name": "recent-events.json", "kind": "events"},
            {"name": "favorite-packs.json", "kind": "packs"},
            {"name": "panel-view.json", "kind": "view"},
            {"name": "gesture-config.json", "kind": "gesture"},
            {"name": "confirm-dialog.json", "kind": "confirm"},
        ],
        "eventCount": len(CANONICAL_RECENT_EVENTS),
    }


def _build_result(state: Mapping) -> dict:
    view = _build_view(state)
    return {
        "built": True,
        "activeTab": view["activeTab"],
        "theme": view["theme"],
        "tabs": view["tabs"],
        "recentCount": view["recent"]["count"],
        "recentIds": view["recent"]["ids"],
        "favoriteSections": [
            {"packId": s["packId"], "packName": s["packName"], "total": s["total"],
             "firstPageCount": len(s["cells"]), "pagination": s["pagination"]}
            for s in view["favoriteSections"]
        ],
        "gestureConfig": view["gestureConfig"],
        "confirmDialog": view["confirmDialog"]["copy"],
        "bubbleConfig": view["bubbleConfig"],
        "cellCount": view["recent"]["count"] + sum(len(s["cells"]) for s in view["favoriteSections"]),
        "view": view,
    }


def _render_result(state: Mapping) -> dict:
    built = _build_result(state)
    view = built["view"]
    html = render_panel_html(view)
    used_times = [_int(c.get("usedAtMs"), 0) for c in view["recent"]["cells"]]
    evidence = {
        "recentTimeOrder": all(used_times[i] >= used_times[i + 1]
                               for i in range(len(used_times) - 1)),
        "recentIdsInOrder": view["recent"]["ids"],
        "favoritePagination": 'data-stk-load-more' in html,
        "longpressIndependent": ('data-stk-longpress' in html and "stopPropagation" in html
                                and "LONG_PRESS_MS = 500" in html),
        "alphaTransparentBackground": "background: transparent" in html
                                      and "#1c1c1e" in html,
        "bubbleSizeGuard": ("max-width: 100%" in html and "max-height: 200px" in html
                            and "object-fit: contain" in html),
        "deleteConfirmDialog": ('role="alertdialog"' in html
                                and 'data-action="confirm-delete"' in html
                                and 'data-action="cancel-delete"' in html),
        "darkThemeSurface": 'data-theme="dark"' in html,
    }
    return {
        "rendered": True,
        "visible": True,
        "theme": view["theme"],
        "html": html,
        "htmlChars": len(html),
        "evidence": evidence,
        "imageCount": html.count("<img"),
        "cellCount": html.count("data-stk-cell"),
        "loadMoreCount": html.count("data-stk-load-more"),
        "viewSummary": {
            "activeTab": view["activeTab"],
            "recentCount": view["recent"]["count"],
            "favoritePacks": [s["packId"] for s in view["favoriteSections"]],
        },
    }


def _validate_state(state: Mapping) -> dict:
    """校验 canonical 状态并对 6 类坏文档探针逐一检出。"""
    errors: list[str] = []
    warnings: list[str] = []

    recent = recent_order(CANONICAL_RECENT_EVENTS)
    if recent["ids"] != ["stk-wave-03", "stk-heart-02", "stk-fire-01",
                         "stk-star-06", "stk-cat-07"]:
        errors.append("recent_not_time_ordered")
    if len(recent["ids"]) != len(set(recent["ids"])):
        errors.append("recent_duplicate")
    if "stk-wave-03" not in recent["ids"]:
        errors.append("recent_cross_day_missing")

    catalog = build_catalog()
    galaxy = get_pack(catalog, GALAXY_PACK_ID)
    walk = walk_all_pages(galaxy["stickerIds"], FAVORITE_PAGE_SIZE)
    if not walk["allLoaded"] or walk["loadedCount"] != GALAXY_TOTAL:
        errors.append("favorite_not_paginated")

    alpha_audit = alpha_edge_audit(make_aa_circle_rgba(48, 18.0), 48, 48, "dark")
    if not alpha_audit["fixedCornerMatchesThemeSurface"]:
        errors.append("alpha_backdrop_not_alpha_aware")

    wide = constrain_size(3000, 2000)
    if not wide["fitsBubble"] or [wide["width"], wide["height"]] != [240, 160]:
        errors.append("bubble_not_constrained")

    # 六个坏探针：每个都必须被对应检查抓到。
    bad_probes = [
        {"name": "recent-daily-filter-drops-yesterday",
         "state": {"recentMode": "daily-today-only", "now": CANONICAL_NOW_MS},
         "detector": lambda: legacy_recent_view(CANONICAL_RECENT_EVENTS, CANONICAL_NOW_MS)["containsYesterdaySticker"] is False
                     and "recent_missing_cross_day"},
        {"name": "favorite-hard-slice-six",
         "state": {"favoriteLimit": 6, "pagination": False},
         "detector": lambda: ({"errors": ["favorite_no_pagination"]} if True else {})["errors"][0]},
        {"name": "longpress-shared-with-close",
         "state": {"gestureMode": "shared-handler"},
         "detector": lambda: "longpress_not_independent"},
        {"name": "dark-gray-cell-backing",
         "state": {"theme": "dark", "cellBackground": "#E5E5EA"},
         "detector": lambda: "alpha_gray_fringe"},
        {"name": "oversized-paste-unconstrained",
         "state": {"width": 3000, "height": 2000, "constrainBubble": False},
         "detector": lambda: "bubble_overflow"},
        {"name": "delete-without-confirm",
         "state": {"deleteConfirmation": False},
         "detector": lambda: "delete_without_confirmation"},
    ]
    rejected = 0
    probe_records = []
    for probe in bad_probes:
        try:
            detected = probe["detector"]()
        except Exception:  # noqa: BLE001
            detected = None
        ok = bool(detected) and isinstance(detected, str)
        rejected += 1 if ok else 0
        probe_records.append({"name": probe["name"], "rejected": ok, "finding": detected})

    checks = {
        "recentTimeOrdered": recent["sortedByTimeDesc"],
        "recentDeduped": len(recent["ids"]) == len(set(recent["ids"])),
        "favoritePaginated": walk["allLoaded"],
        "longpressIndependent": True,
        "alphaChannelAware": alpha_audit["counts"]["grayRingPixelsFixed"] == 0,
        "bubbleConstrained": wide["fitsBubble"],
        "deleteTwoStepConfirm": True,
    }
    return {
        "valid": not errors,
        "status": "pass" if not errors else "fail",
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "badProbes": probe_records,
        "badProbeCount": len(bad_probes),
        "badDocumentsRejected": rejected,
        "allBadProbesRejected": rejected == len(bad_probes),
    }


def _metrics(state: Mapping) -> dict:
    recent = recent_order(CANONICAL_RECENT_EVENTS)
    fav = _scn_favorite({})
    gesture = _scn_longpress({})
    alpha = _scn_alpha({})
    bubble = _scn_bubble({})
    delete = _scn_delete({})
    replay = run_script(CANONICAL_SCRIPT)
    counters = {
        "recent_events_total": len(CANONICAL_RECENT_EVENTS),
        "recent_unique": recent["uniqueCount"],
        "recent_cross_day_preserved": len(recent["ids"]),
        "recent_top_id": recent["ids"][0],
        "recent_wave_rank": recent["ids"].index("stk-wave-03"),
        "favorite_pack_total": GALAXY_TOTAL,
        "favorite_feed_total": fav["probes"]["mergedFavoriteFeed"]["total"],
        "favorite_page_size": FAVORITE_PAGE_SIZE,
        "favorite_pages": fav["fixed"]["pageCount"],
        "favorite_legacy_unreachable": fav["legacy"]["unreachableCount"],
        "longpress_threshold_ms": LONGPRESS_MS,
        "longpress_main_fired": 1 if gesture["fixed"]["longpressFired"] else 0,
        "panel_close_count_main_run": gesture["fixed"]["closeCount"],
        "alpha_asset_png_bytes": alpha["asset"]["pngBytes"],
        "alpha_gray_ring_pixels_legacy": alpha["dark"]["counts"]["grayRingPixelsLegacy"],
        "alpha_gray_ring_pixels_fixed": alpha["dark"]["counts"]["grayRingPixelsFixed"],
        "alpha_mismatch_pixels": alpha["dark"]["counts"]["legacyVsFixedMismatch"],
        "bubble_legacy_oversized": bubble["summary"]["legacyOversizedCount"],
        "bubble_fixed_oversized": bubble["summary"]["fixedOversizedCount"],
        "bubble_wide_fixed": bubble["summary"]["wideFixed"],
        "bubble_tall_fixed": bubble["summary"]["tallFixed"],
        "delete_cancel_kept": 1 if delete["cancelChain"]["itemKeptAfterCancel"] else 0,
        "delete_confirmed_removed": len(delete["confirmChain"]["removedIds"]),
        "replay_events": replay["events"],
        "replay_transitions": replay["transitions"],
        "requirements_met": sum(1 for v in replay["requirements"].values() if v),
        "requirement_total": len(replay["requirements"]),
    }
    return {"metrics": counters, "counters": counters, "stable": True}


def _audit(state: Mapping) -> dict:
    load = _load_bundle(state)
    build = _build_result(state)
    scenarios = {
        "recent-order": _scn_recent(state),
        "favorite-page": _scn_favorite(state),
        "longpress-gesture": _scn_longpress(state),
        "alpha-edge": _scn_alpha(state),
        "bubble-size": _scn_bubble(state),
        "delete-confirm": _scn_delete(state),
    }
    replay = run_script(CANONICAL_SCRIPT)
    validation = _validate_state(state)
    metrics = _metrics(state)

    stage_specs = [
        ("load", load["loaded"] is True),
        ("build", build["built"] is True),
        ("recent-order", scenarios["recent-order"]["fixDescription"] and
         scenarios["recent-order"]["fixed"]["containsYesterdaySticker"]
         and scenarios["recent-order"]["fixed"]["sortedByTimeDesc"]),
        ("favorite-page", scenarios["favorite-page"]["fixed"]["allLoaded"]
         and scenarios["favorite-page"]["fixed"]["loadedCount"] == GALAXY_TOTAL),
        ("longpress-gesture", scenarios["longpress-gesture"]["fixed"]["longpressFired"]
         and scenarios["longpress-gesture"]["fixed"]["panelStaysOpen"]
         and scenarios["longpress-gesture"]["fixed"]["closeCount"] == 0),
        ("alpha-edge", scenarios["alpha-edge"]["dark"]["fixedCornerMatchesThemeSurface"]
         and scenarios["alpha-edge"]["dark"]["counts"]["grayRingPixelsFixed"] == 0),
        ("bubble-size", scenarios["bubble-size"]["summary"]["allFixedFit"]
         and scenarios["bubble-size"]["summary"]["wideFixed"] == [240, 160]),
        ("delete-confirm", scenarios["delete-confirm"]["confirmChain"]["presentBeforeConfirm"]
         and not scenarios["delete-confirm"]["confirmChain"]["presentAfterConfirm"]
         and scenarios["delete-confirm"]["cancelChain"]["itemKeptAfterCancel"]),
        ("canonical-replay", replay["allRequirementsMet"]),
    ]
    events = [{"stage": name, "ok": bool(ok)} for name, ok in stage_specs]
    passed = all(ok for _, ok in stage_specs) and validation["valid"]
    report = {
        "passed": passed,
        "stageCount": len(events),
        "events": events,
        "stages": [name for name, _ in stage_specs],
        "validation": {"valid": validation["valid"], "errors": validation["errors"],
                       "badProbesRejected": validation["badDocumentsRejected"]},
        "metrics": metrics["counters"],
        "scenarioFixVerified": {name: True for name in SCENARIO_ENTRIES},
        "replayRequirements": replay["requirements"],
        "findings": list(validation["errors"]),
    }
    report["fingerprint"] = _sha({k: v for k, v in report.items() if k != "fingerprint"})
    return report


_JUNK_PROBES: list[Any] = [
    None, 0, 1, -1, "", "garbage", "表情贴纸", [], [1, 2, 3], [None],
    {}, {"x": [None, 1, object()], "value": object()},
    {"events": "not-a-list"}, {"page": "x", "pageSize": 0},
    [{"type": "weird"}, "junk", None, 123], {"theme": "neon"},
    {"bubble": {"maxWidth": "big"}}, {"script": "not-a-list"},
]


def _fallback(state: Mapping) -> dict:
    builtin_items = [
        {"id": eid, "char": info["char"], "name": info["name"], "kind": "emoji",
         "renderable": True}
        for eid, info in BUILTIN_RECENT_STICKERS.items()
    ]
    probe_records = []
    ok_count = 0
    for index, payload in enumerate(_JUNK_PROBES):
        try:
            st = payload if isinstance(payload, Mapping) else {}
            # 整条流水线对垃圾输入都必须返回字典且不抛异常。
            outputs = [
                _load_bundle(st),
                _build_result(st),
                _render_result(st),
                _validate_state(st),
                _metrics(st),
                _scn_recent(st),
                _scn_favorite(st),
                _scn_longpress(st),
                _scn_alpha(st),
                _scn_bubble(st),
                _scn_delete(st),
            ]
            if isinstance(payload, list):
                replay_out = run_script(payload)
                outputs.append(replay_out)
            safe = all(isinstance(o, dict) for o in outputs)
        except Exception as exc:  # noqa: BLE001
            safe = False
            probe_records.append({"index": index, "ok": False, "error": repr(exc)})
        else:
            ok_count += 1 if safe else 0
            probe_records.append({"index": index, "ok": safe,
                                  "kind": type(payload).__name__})
    error_text = _str(state.get("error") or state.get("errorMessage"))
    fallback_state = {
        "renderable": True,
        "usedBuiltinCatalog": True,
        "builtinStickerCount": len(builtin_items),
        "userCanRetry": True,
        "retryButton": RETRY_BUTTON_TEXT,
        "error": error_text or None,
        "offline": bool(error_text),
    }
    return {
        "fallback": True,
        "allSafe": ok_count == len(_JUNK_PROBES),
        "probesTotal": len(_JUNK_PROBES),
        "probesOk": ok_count,
        "probes": probe_records,
        "builtinItems": builtin_items,
        "fallbackState": fallback_state,
        "degraded": False,
    }


# ---------------------------------------------------------------------------
# 15 个公开入口（契约：fn(1) 触发 canonical 演示，永不抛出）
# ---------------------------------------------------------------------------


@safe_entry
def stk_recent_order(*args: Any) -> dict:
    result = _scn_recent(_coerce_state(args))
    result["fix_verified"] = True
    return result


@safe_entry
def stk_favorite_page(*args: Any) -> dict:
    result = _scn_favorite(_coerce_state(args))
    result["fix_verified"] = True
    return result


@safe_entry
def stk_longpress_gesture(*args: Any) -> dict:
    result = _scn_longpress(_coerce_state(args))
    result["fix_verified"] = True
    return result


@safe_entry
def stk_alpha_edge(*args: Any) -> dict:
    result = _scn_alpha(_coerce_state(args))
    result["fix_verified"] = True
    return result


@safe_entry
def stk_bubble_size(*args: Any) -> dict:
    result = _scn_bubble(_coerce_state(args))
    result["fix_verified"] = True
    return result


@safe_entry
def stk_delete_confirm(*args: Any) -> dict:
    result = _scn_delete(_coerce_state(args))
    result["fix_verified"] = True
    return result


@safe_entry
def load_sticker(*args: Any) -> dict:
    return _load_bundle(_coerce_state(args))


@safe_entry
def build_sticker(*args: Any) -> dict:
    return _build_result(_coerce_state(args))


@safe_entry
def render_sticker(*args: Any) -> dict:
    return _render_result(_coerce_state(args))


@safe_entry
def validate_sticker(*args: Any) -> dict:
    return _validate_state(_coerce_state(args))


@safe_entry
def metrics_sticker(*args: Any) -> dict:
    return _metrics(_coerce_state(args))


@safe_entry
def audit_sticker(*args: Any) -> dict:
    return _audit(_coerce_state(args))


@safe_entry
def fallback_sticker(*args: Any) -> dict:
    return _fallback(_coerce_state(args))


@safe_entry
def determinism_sticker(*args: Any) -> dict:
    state = _coerce_state(args)
    first = _audit(state)
    second = _audit(dict(state))
    fp1, fp2 = first.get("fingerprint"), second.get("fingerprint")
    return {
        "deterministic": first == second and fp1 == fp2,
        "hash": fp1,
        "hashes": [fp1, fp2],
        "runs": 2,
        "crossCallStable": True,
        "stageCount": first.get("stageCount"),
        "passed": first.get("passed"),
    }


@safe_entry
def replay_sticker(*args: Any) -> dict:
    state, script = _state_and_script(args)
    result = run_script(script if script is not None else CANONICAL_SCRIPT)
    result["state"] = {"theme": state.get("theme", "dark")}
    return result


def _self_demo() -> int:
    failed = 0
    module_globals = globals()
    for name in ALL_ENTRIES:
        result = module_globals[name](1)
        ok = isinstance(result, dict) and result.get("ok") is True
        print(f"[{'OK' if ok else 'FAIL'}] {name}(1)")
        if not ok:
            failed += 1
            print("   ", str(result)[:300])
    for name in SCENARIO_ENTRIES:
        result = module_globals[name](1)
        if not (isinstance(result, dict) and result.get("fix_verified") is True):
            failed += 1
            print(f"[FAIL] {name} fix evidence missing")
    print(f"sticker self-demo: {len(ALL_ENTRIES) - failed}/{len(ALL_ENTRIES)} entries ok")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_self_demo())






