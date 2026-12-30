"""Bypass the chat model for an explicit @ video request."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from app.services.video_generation_config import read_settings
from app.services.video_generation_service import VideoRequest, generate_video

logger = logging.getLogger(__name__)

OUTPUT_ROOT = Path(r"C:\Users\Administrator\Mabobot\data\direct_video")

_CANONICAL_ASPECTS = {
    "16:9": (16, 9),
    "9:16": (9, 16),
    "1:1": (1, 1),
    "4:3": (4, 3),
    "3:4": (3, 4),
    "21:9": (21, 9),
}
_ASPECT_TOKENS = (
    ("9:16", ("竖屏", "竖版", "竖构图", "9:16", "9：16", "portrait", "vertical")),
    ("16:9", ("横屏", "横版", "横构图", "16:9", "16：9", "widescreen", "landscape")),
    ("1:1", ("1:1", "1：1", "方形", "正方形", "square")),
    ("4:3", ("4:3", "4：3")),
    ("3:4", ("3:4", "3：4")),
    ("21:9", ("21:9", "21：9")),
)
_DURATION_RE = re.compile(r"(\d{1,2})\s*(?:秒钟?|s(?:ec(?:ond)?s?)?(?![A-Za-z]))", re.IGNORECASE)
_RESOLUTION_RE = re.compile(r"(\d{3,4})\s*p(?![A-Za-z0-9])", re.IGNORECASE)
_ACTION_VIDEO_RE = re.compile(
    r"(?:生成|做|来|拍|制作|搞|弄)(?!的)(?:一个|一段|个|段|条|支|部)?[^。！？\n]{0,40}?(?:视频|短片|动画)"
)

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="direct-video")
_cleanup_lock = threading.Lock()
_cleanup_started = False


@dataclass(frozen=True)
class VideoPlan:
    prompt: str
    seconds: int
    size: str
    target_short_side: int


def should_bypass(text: str, keywords) -> bool:
    if any(keyword and keyword in text for keyword in (keywords or ())):
        return True
    return bool(_ACTION_VIDEO_RE.search(text or ""))


def _unwrap_transport(wx):
    """Use the real manager for background delivery after the task ends."""
    try:
        from app.utils.source_message_policy import ActionTransportWrapper
    except Exception:
        return wx
    seen = 0
    while isinstance(wx, ActionTransportWrapper) and getattr(wx, "_wx", None) is not None and seen < 16:
        wx = wx._wx
        seen += 1
    return wx


def _parse_size(size: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d{2,5})\s*[xX]\s*(\d{2,5})\s*", str(size or ""))
    if not match:
        return 854, 480
    return int(match.group(1)), int(match.group(2))


def _closest_aspect(width: int, height: int) -> str:
    ratio = width / height if height else 16 / 9
    return min(
        _CANONICAL_ASPECTS,
        key=lambda name: abs((_CANONICAL_ASPECTS[name][0] / _CANONICAL_ASPECTS[name][1]) - ratio),
    )


def _even_dimension(value: float) -> int:
    return max(2, int(round(value / 2.0)) * 2)


def _size_for_aspect(aspect: str, resolution: int) -> tuple[int, int]:
    ratio_width, ratio_height = _CANONICAL_ASPECTS[aspect]
    if ratio_width >= ratio_height:
        height = resolution
        width = _even_dimension(resolution * ratio_width / ratio_height)
    else:
        width = resolution
        height = _even_dimension(resolution * ratio_height / ratio_width)
    return width, height


def plan_request(text: str, config: dict) -> VideoPlan:
    text = str(text or "")
    default_width, default_height = _parse_size(config.get("default_size", "854x480"))
    default_aspect = _closest_aspect(default_width, default_height)

    duration_match = _DURATION_RE.search(text)
    if duration_match:
        seconds = int(duration_match.group(1))
    else:
        seconds = int(config.get("default_seconds", 6))
    seconds = max(1, min(30, seconds))

    lowered = text.lower()
    aspect = default_aspect
    for name, tokens in _ASPECT_TOKENS:
        if any(token in lowered for token in tokens):
            aspect = name
            break

    resolution_match = _RESOLUTION_RE.search(text)
    if resolution_match:
        resolution = int(resolution_match.group(1))
    else:
        resolution = min(default_width, default_height)
    resolution = max(240, min(2160, resolution))

    width, height = _size_for_aspect(aspect, resolution)
    return VideoPlan(
        prompt=text,
        seconds=seconds,
        size=f"{width}x{height}",
        target_short_side=resolution,
    )


def generate(
    text: str,
    *,
    image_bytes: bytes | None = None,
    image_name: str = "reference.png",
) -> Path:
    config = read_settings()
    plan = plan_request(text, config)
    request = VideoRequest(
        prompt=plan.prompt,
        seconds=plan.seconds,
        size=plan.size,
        image=image_bytes,
        image_name=image_name,
        timeout=float(config.get("timeout") or 1200),
        actor="direct-video",
    )
    output_dir = OUTPUT_ROOT / uuid.uuid4().hex
    return generate_video(config, request, output_dir)


def _cleanup_once() -> None:
    try:
        retention_hours = float(read_settings().get("retention_hours") or 12)
    except Exception:
        retention_hours = 12.0
    cutoff = time.time() - retention_hours * 3600.0
    if not OUTPUT_ROOT.exists():
        return
    for subdir in OUTPUT_ROOT.iterdir():
        try:
            if not subdir.is_dir():
                continue
            entries = list(subdir.rglob("*"))
            for item in entries:
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink()
                except OSError as exc:
                    logger.warning("删除过期视频失败: path=%s error=%s", item, exc)
            directories = [item for item in entries if item.is_dir()] + [subdir]
            for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
                try:
                    directory.rmdir()
                except OSError:
                    pass
        except Exception:
            logger.exception("清理视频目录失败: path=%s", subdir)


def _cleanup_loop() -> None:
    while True:
        try:
            _cleanup_once()
        except Exception:
            logger.exception("直连视频清理循环失败")
        time.sleep(600)


def _ensure_cleanup_thread() -> None:
    global _cleanup_started
    with _cleanup_lock:
        if _cleanup_started:
            return
        _cleanup_started = True
        threading.Thread(
            target=_cleanup_loop,
            name="direct-video-cleanup",
            daemon=True,
        ).start()


def _run_job(wx_manager, chat_name: str, plan: VideoPlan, image_bytes: bytes | None) -> None:
    try:
        config = read_settings()
        request = VideoRequest(
            prompt=plan.prompt,
            seconds=plan.seconds,
            size=plan.size,
            image=image_bytes,
            timeout=float(config.get("timeout") or 1200),
            actor="direct-video",
        )
        output_dir = OUTPUT_ROOT / uuid.uuid4().hex
        path = generate_video(config, request, output_dir)
        try:
            os.utime(path, None)
        except OSError:
            logger.debug("更新视频时间戳失败: path=%s", path)
        sent = wx_manager.send_files(chat_name, [str(path)])
        logger.info("直连视频已发送: chat=%s ok=%s path=%s", chat_name, sent, path)
        if not sent:
            try:
                wx_manager.send_message(chat_name, "视频已生成，但发送到微信失败")
            except Exception:
                logger.exception("发送视频失败提示失败: chat=%s", chat_name)
    except Exception as exc:
        logger.exception("直连视频生成失败: chat=%s", chat_name)
        try:
            wx_manager.send_message(chat_name, f"视频生成失败：{str(exc)[:180]}")
        except Exception:
            logger.exception("发送视频失败提示失败: chat=%s", chat_name)


def start(
    event,
    text: str,
    chat_name: str,
    *,
    image_bytes: bytes | None = None,
) -> bool | None:
    try:
        config = read_settings()
    except Exception:
        logger.exception("读取视频生成配置失败: chat=%s", chat_name)
        return None
    if not config.get("enabled"):
        return None
    if not should_bypass(text, config.get("keywords") or []):
        return None
    wx_manager = event.context.get("wx")
    if wx_manager is None:
        return None
    wx_manager = _unwrap_transport(wx_manager)
    if any(mark in text for mark in ("图生视频", "让这张", "让图片")) and image_bytes is None:
        wx_manager.send_message(
            chat_name,
            "图生视频需要先引用一张图片，再 @我 说「图生视频 + 描述」",
        )
        return True
    plan = plan_request(text, config)
    width, height = plan.size.split("x", 1)
    wx_manager.send_message(
        chat_name,
        f"🎬 正在生成视频（{plan.seconds} 秒，{width}x{height}），完成后自动发出来",
    )
    _ensure_cleanup_thread()
    _EXECUTOR.submit(_run_job, wx_manager, chat_name, plan, image_bytes)
    return True
