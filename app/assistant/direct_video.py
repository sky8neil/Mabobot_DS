"""Bypass the chat model for an explicit @ video request."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from app.assistant.media_intent import classify_text
from app.services.message_processing import processing
from app.services.video_generation_config import read_settings
from app.services.video_generation_service import VideoRequest, generate_video
from app.services.wechat_file_receipt import FileSendResult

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
_ASPECT_MARKERS = (
    ("9:16", ("竖屏", "竖版", "竖构图"), ("portrait", "vertical")),
    ("16:9", ("横屏", "横版", "横构图"), ("widescreen", "landscape")),
    ("1:1", ("方形", "正方形"), ("square",)),
)
_DURATION_RE = re.compile(
    r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:秒钟?|s(?:ec(?:ond)?s?)?)(?![A-Za-z])",
    re.IGNORECASE,
)
_RESOLUTION_RE = re.compile(
    r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*p(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ASPECT_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[:：]\s*(\d+(?:\.\d+)?)(?!\d)"
)
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="direct-video")
MAX_VIDEO_JOBS = 2
_SLOTS = threading.BoundedSemaphore(MAX_VIDEO_JOBS)
_SHUTDOWN = threading.Event()
_cleanup_lock = threading.Lock()
_cleanup_started = False


@dataclass(frozen=True)
class VideoPlan:
    prompt: str
    seconds: int
    size: str
    target_short_side: int


@dataclass(frozen=True)
class VideoJob:
    wx_manager: object
    chat_name: str
    plan: VideoPlan
    image_bytes: bytes | None
    config: dict
    generation: int | None
    deadline: float


def should_bypass(text: str, keywords) -> bool:
    return classify_text(text, video_keywords=keywords or ()) == "video"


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


def _parse_seconds(text: str, config: dict) -> int:
    values = []
    for match in _DURATION_RE.finditer(text):
        raw = match.group(1)
        if not re.fullmatch(r"\d+", raw):
            raise ValueError(f"视频时长 {raw} 秒无效：必须为 1–30 的整数")
        seconds = int(raw)
        if not 1 <= seconds <= 30:
            raise ValueError(f"视频时长 {raw} 秒无效：必须为 1–30 的整数")
        values.append(seconds)
    if len(set(values)) > 1:
        raise ValueError("视频时长参数冲突，请只指定一个时长")
    if values:
        return values[0]
    return max(1, min(30, int(config.get("default_seconds", 6))))


def _parse_resolution(text: str) -> int | None:
    values = []
    for match in _RESOLUTION_RE.finditer(text):
        raw = match.group(1)
        if not re.fullmatch(r"\d+", raw):
            raise ValueError(f"视频短边分辨率 {raw}p 无效：必须为 240–2160 的偶数")
        value = int(raw)
        if not 240 <= value <= 2160 or value % 2:
            raise ValueError(f"视频短边分辨率 {raw}p 无效：必须为 240–2160 的偶数")
        values.append(value)
    if len(set(values)) > 1:
        raise ValueError("视频分辨率参数冲突，请只指定一个短边分辨率")
    return values[0] if values else None


def _parse_aspect(text: str) -> str | None:
    lowered = text.lower()
    aspects = set()
    for match in _ASPECT_RE.finditer(text):
        ratio = f"{match.group(1)}:{match.group(2)}"
        if ratio not in _CANONICAL_ASPECTS:
            raise ValueError(
                f"不支持的画幅比例 {ratio}，仅支持 16:9、9:16、1:1、4:3、3:4、21:9"
            )
        aspects.add(ratio)
    for name, chinese_tokens, english_tokens in _ASPECT_MARKERS:
        if any(token in lowered for token in chinese_tokens):
            aspects.add(name)
        for token in english_tokens:
            if re.search(rf"(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])", lowered):
                aspects.add(name)
    if len(aspects) > 1:
        raise ValueError("画幅比例参数冲突，请只指定一个画幅比例")
    return next(iter(aspects), None)


def plan_request(text: str, config: dict) -> VideoPlan:
    text = str(text or "")
    default_width, default_height = _parse_size(config.get("default_size", "854x480"))
    seconds = _parse_seconds(text, config)
    aspect = _parse_aspect(text)
    resolution = _parse_resolution(text)

    if aspect is None and resolution is None:
        width, height = default_width, default_height
    elif aspect is None:
        if default_width >= default_height:
            height = resolution
            width = _even_dimension(resolution * default_width / default_height)
        else:
            width = resolution
            height = _even_dimension(resolution * default_height / default_width)
    else:
        short_side = resolution if resolution is not None else min(default_width, default_height)
        width, height = _size_for_aspect(aspect, short_side)

    return VideoPlan(
        prompt=text,
        seconds=seconds,
        size=f"{width}x{height}",
        target_short_side=min(width, height),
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


_DELIVERY_STATE_FILE = ".delivery.json"
_DELIVERY_STATE_TMP = ".delivery.json.tmp"
_FRAGMENT_TTL_SECONDS = 3600.0
_COMPLETE_VIDEO_TTL_SECONDS = 12 * 3600.0
_FRAGMENT_SUFFIXES = (".part", ".tmp", ".temp", ".partial")
_PENDING_CONFIRM_TTL_SECONDS = 48 * 3600.0
_FAILED_TTL_SECONDS = 24 * 3600.0
_CLEANUP_MAX_INTERVAL_SECONDS = 600.0


def _write_delivery_state(directory: Path, state: dict) -> None:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        tmp_path = directory / _DELIVERY_STATE_TMP
        tmp_path.write_text(
            json.dumps(state, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp_path, directory / _DELIVERY_STATE_FILE)
    except Exception as exc:
        logger.warning("写入视频交付状态失败: path=%s error=%s", directory, exc)


def _read_delivery_state(directory: Path) -> dict | None:
    state_path = directory / _DELIVERY_STATE_FILE
    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _remove_video_dir(directory: Path) -> bool:
    try:
        shutil.rmtree(directory)
        return True
    except Exception as exc:
        logger.warning("删除视频目录失败: path=%s error=%s", directory, exc)
        return False


def _is_fragment_file(name: str) -> bool:
    return name.lower().endswith(_FRAGMENT_SUFFIXES)


def _legacy_video_deadline(directory: Path) -> float | None:
    """Return cleanup deadline for a directory without valid delivery state."""
    try:
        latest = directory.stat().st_mtime
        entries = list(directory.iterdir())
    except OSError as exc:
        logger.warning("读取视频目录时间失败: path=%s error=%s", directory, exc)
        return None
    has_complete_video = False
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if entry.name in {_DELIVERY_STATE_FILE, _DELIVERY_STATE_TMP}:
                continue
            if _is_fragment_file(entry.name):
                continue
            has_complete_video = True
            latest = max(latest, entry.stat().st_mtime)
        except OSError:
            continue
    ttl = _COMPLETE_VIDEO_TTL_SECONDS if has_complete_video else _FRAGMENT_TTL_SECONDS
    return latest + ttl


def _cleanup_legacy_directory(directory: Path, now: float) -> float | None:
    deadline = _legacy_video_deadline(directory)
    if deadline is None:
        return None
    if now > deadline:
        _remove_video_dir(directory)
        return None
    return deadline


def _cleanup_once() -> float | None:
    """Clean expired video task directories, returning the next deletion deadline."""
    now = time.time()
    next_deadline: float | None = None
    if not OUTPUT_ROOT.exists():
        return None
    for directory in OUTPUT_ROOT.iterdir():
        try:
            if not directory.is_dir() or directory.name.endswith(".tmp"):
                continue
            state = _read_delivery_state(directory)
            if state is None:
                deadline = _cleanup_legacy_directory(directory, now)
                if deadline is not None:
                    next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
                continue
            status = state.get("status")
            try:
                sent_at = float(state.get("sent_at"))
            except (TypeError, ValueError):
                sent_at = None
            if status == "sent":
                try:
                    delete_after = float(state.get("delete_after"))
                except (TypeError, ValueError):
                    logger.warning("视频交付状态缺少有效 delete_after: path=%s", directory)
                    deadline = _cleanup_legacy_directory(directory, now)
                    if deadline is not None:
                        next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
                    continue
                if now >= delete_after:
                    _remove_video_dir(directory)
                else:
                    next_deadline = delete_after if next_deadline is None else min(next_deadline, delete_after)
            elif status == "pending_confirm":
                if sent_at is None:
                    logger.warning("视频交付状态缺少有效 sent_at: path=%s", directory)
                    deadline = _cleanup_legacy_directory(directory, now)
                    if deadline is not None:
                        next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
                    continue
                deadline = sent_at + _PENDING_CONFIRM_TTL_SECONDS
                if now >= deadline:
                    logger.info("删除未确认交付的视频残留: path=%s", directory)
                    _remove_video_dir(directory)
                else:
                    next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
            elif status in {"failed", "generate_failed"}:
                if sent_at is None:
                    logger.warning("视频交付状态缺少有效 sent_at: path=%s", directory)
                    deadline = _cleanup_legacy_directory(directory, now)
                    if deadline is not None:
                        next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
                    continue
                deadline = sent_at + _FAILED_TTL_SECONDS
                if now >= deadline:
                    _remove_video_dir(directory)
                else:
                    next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
            else:
                logger.warning("未知视频交付状态，跳过清理: path=%s status=%s", directory, status)
                deadline = _cleanup_legacy_directory(directory, now)
                if deadline is not None:
                    next_deadline = deadline if next_deadline is None else min(next_deadline, deadline)
        except Exception as exc:
            logger.warning("清理视频目录失败: path=%s error=%s", directory, exc)
    return next_deadline


def _cleanup_loop() -> None:
    while not _SHUTDOWN.is_set():
        next_deadline = None
        try:
            next_deadline = _cleanup_once()
        except Exception:
            logger.exception("直连视频清理循环失败")
        if _SHUTDOWN.is_set():
            break
        timeout = _CLEANUP_MAX_INTERVAL_SECONDS
        if next_deadline is not None:
            timeout = max(1.0, min(_CLEANUP_MAX_INTERVAL_SECONDS, next_deadline - time.time()))
        _SHUTDOWN.wait(timeout)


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


def start_cleanup() -> None:
    _ensure_cleanup_thread()


def _send_message_safe(wx_manager, chat_name: str, text: str) -> None:
    try:
        wx_manager.send_message(chat_name, text)
    except Exception:
        logger.exception("发送直连视频提示失败: chat=%s", chat_name)


def _cancel_reason(job: VideoJob) -> str | None:
    if _SHUTDOWN.is_set():
        return "服务正在关闭，排队任务已取消"
    if time.monotonic() >= job.deadline:
        return "排队超时，视频任务已取消"
    try:
        config = read_settings()
    except Exception:
        return "视频配置不可用，任务已取消"
    if not config.get("enabled"):
        return "视频功能已关闭，排队任务已取消"
    if config.get("version") != job.config.get("version"):
        return "视频配置已变更，排队任务已取消"
    if job.generation is not None and not processing.allowed(job.generation):
        return "消息处理已暂停，排队任务已取消"
    return None


def _deliver_video(job: VideoJob, path: Path) -> None:
    wx_manager = job.wx_manager
    chat_name = job.chat_name
    paths = [str(path)]
    send_result = getattr(wx_manager, "send_files_result", None)
    if callable(send_result):
        result = send_result(chat_name, paths)
    else:
        sent = bool(wx_manager.send_files(chat_name, paths))
        result = FileSendResult(
            "confirmed" if sent else "failed",
            error_code=None if sent else "send_failed",
            message="" if sent else "send_files returned false",
        )
    if not isinstance(result, FileSendResult):
        result = FileSendResult.from_receipt(result, paths)
    state = result.state
    directory = path.parent
    common = {
        "file": path.name,
        "chat": chat_name,
        "request_id": result.request_id,
        "receipt_state": state,
    }
    if state in {"confirmed", "submitted"}:
        sent_at = time.time()
        try:
            retention_hours = float(job.config.get("retention_hours") or 12)
        except (TypeError, ValueError):
            retention_hours = 12.0
        _write_delivery_state(
            directory,
            {
                "status": "sent",
                "sent_at": sent_at,
                "delete_after": sent_at + retention_hours * 3600.0,
                **common,
            },
        )
        logger.info(
            "直连视频已发送: chat=%s state=%s request_id=%s path=%s",
            chat_name, state, result.request_id, path,
        )
        return
    if state in {"uncertain", "partial"}:
        _write_delivery_state(
            directory,
            {
                "status": "pending_confirm",
                "sent_at": time.time(),
                **common,
            },
        )
        logger.warning(
            "直连视频发送回执未确认: chat=%s state=%s request_id=%s code=%s path=%s",
            chat_name, state, result.request_id, result.error_code, path,
        )
        _send_message_safe(
            wx_manager,
            chat_name,
            "视频已提交到微信，但还没拿到确认回执，请先看聊天窗口，不要重复生成",
        )
        return
    _write_delivery_state(
        directory,
        {
            "status": "failed",
            "sent_at": time.time(),
            **common,
        },
    )
    logger.warning(
        "直连视频发送失败: chat=%s state=%s request_id=%s code=%s path=%s",
        chat_name, state, result.request_id, result.error_code, path,
    )
    _send_message_safe(
        wx_manager,
        chat_name,
        f"视频已生成，但发送到微信失败（{result.error_code}）：{str(result.message or '')[:120]}",
    )


def _delivery_allowed(job: VideoJob) -> bool:
    if _SHUTDOWN.is_set():
        return False
    try:
        return bool(processing.allowed(job.generation))
    except Exception:
        logger.exception("检查直连视频任务代次失败: chat=%s", job.chat_name)
        return False


def _run_job(job: VideoJob, *, has_slot: bool = False) -> None:
    held_slot = bool(has_slot)
    try:
        if not held_slot:
            while not _SLOTS.acquire(timeout=1.0):
                reason = _cancel_reason(job)
                if reason:
                    _send_message_safe(job.wx_manager, job.chat_name, reason)
                    return
            held_slot = True
        reason = _cancel_reason(job)
        if reason:
            _send_message_safe(job.wx_manager, job.chat_name, reason)
            return
        config = job.config
        plan = job.plan
        notices: list[str] = []
        request = VideoRequest(
            prompt=plan.prompt,
            seconds=plan.seconds,
            size=plan.size,
            image=job.image_bytes,
            timeout=float(config.get("timeout") or 1200),
            actor="direct-video",
            deadline=job.deadline,
            on_notice=notices.append,
        )
        output_dir = OUTPUT_ROOT / uuid.uuid4().hex
        try:
            path = generate_video(config, request, output_dir)
        except Exception as exc:
            logger.exception("直连视频生成失败: chat=%s", job.chat_name)
            still_allowed = _delivery_allowed(job)
            _write_delivery_state(
                output_dir,
                {
                    "status": "generate_failed",
                    "sent_at": time.time(),
                    "chat": job.chat_name,
                },
            )
            if still_allowed:
                _send_message_safe(job.wx_manager, job.chat_name, f"视频生成失败：{str(exc)[:180]}")
            return
        if not _delivery_allowed(job):
            logger.info("直连视频任务已失效，跳过发送: chat=%s path=%s", job.chat_name, path)
            _write_delivery_state(
                path.parent,
                {
                    "status": "failed",
                    "sent_at": time.time(),
                    "file": path.name,
                    "chat": job.chat_name,
                    "request_id": None,
                    "receipt_state": "not_sent",
                },
            )
            return
        for notice in notices:
            if notice:
                _send_message_safe(job.wx_manager, job.chat_name, str(notice))
        try:
            _deliver_video(job, path)
        except Exception as exc:
            logger.exception("直连视频发送失败: chat=%s", job.chat_name)
            still_allowed = _delivery_allowed(job)
            _write_delivery_state(
                path.parent,
                {
                    "status": "failed",
                    "sent_at": time.time(),
                    "file": path.name,
                    "chat": job.chat_name,
                    "request_id": None,
                    "receipt_state": "exception",
                },
            )
            if still_allowed:
                _send_message_safe(
                    job.wx_manager,
                    job.chat_name,
                    f"视频已生成，但发送到微信失败：{str(exc)[:120]}",
                )
    finally:
        if held_slot:
            _SLOTS.release()


def shutdown() -> None:
    _SHUTDOWN.set()


def start(
    event,
    text: str,
    chat_name: str,
    *,
    image_bytes: bytes | None = None,
) -> bool | None:
    if _SHUTDOWN.is_set():
        wx_manager = event.context.get("wx")
        if wx_manager is not None:
            _send_message_safe(_unwrap_transport(wx_manager), chat_name, "视频服务正在关闭，请稍后再试")
        return True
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
    try:
        plan = plan_request(text, config)
    except ValueError as exc:
        _send_message_safe(wx_manager, chat_name, f"视频参数错误：{exc}")
        return True
    frozen_config = copy.deepcopy(config)
    generation = event.context.get("_message_generation")
    if generation is None:
        try:
            generation = processing.state()[1]
        except Exception:
            generation = None
    deadline = time.monotonic() + float(frozen_config.get("timeout") or 1200)
    job = VideoJob(
        wx_manager=wx_manager,
        chat_name=chat_name,
        plan=plan,
        image_bytes=image_bytes,
        config=frozen_config,
        generation=generation,
        deadline=deadline,
    )
    _ensure_cleanup_thread()
    has_slot = _SLOTS.acquire(blocking=False)
    if has_slot:
        width, height = plan.size.split("x", 1)
        wx_manager.send_message(
            chat_name,
            f"🎬 正在生成视频（{plan.seconds} 秒，{width}x{height}），完成后自动发出来",
        )
        _EXECUTOR.submit(_run_job, job, has_slot=True)
    else:
        wx_manager.send_message(
            chat_name,
            "🎬 视频任务已排队（前面还有任务在生成），完成后自动发出来",
        )
        _EXECUTOR.submit(_run_job, job, has_slot=False)
    return True
