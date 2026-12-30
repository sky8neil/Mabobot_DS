"""OpenAI-style video generation client with optional local downscaling."""
from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
from PIL import Image

from app.utils.video_frames import _resolve_media_tools, _run_command

logger = logging.getLogger(__name__)


class VideoGenerationError(RuntimeError):
    pass


class _VideoTimeout(VideoGenerationError):
    pass


@dataclass(frozen=True)
class VideoRequest:
    prompt: str
    seconds: int
    size: str
    image: bytes | None = None
    image_name: str = "reference.png"
    timeout: float = 1200
    actor: str = "direct-video"
    deadline: float | None = None
    on_notice: Callable[[str], None] | None = None


def _target_dimensions(size: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d{2,5})\s*[xX]\s*(\d{2,5})\s*", str(size or ""))
    if not match:
        raise VideoGenerationError("视频尺寸格式无效")
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise VideoGenerationError("视频尺寸必须为正数")
    return width, height


def target_short_side(size: str) -> int:
    width, height = _target_dimensions(size)
    return min(width, height)


def _timeout_error(job_id: str | None) -> _VideoTimeout:
    if job_id:
        return _VideoTimeout(f"视频生成超时（任务 ID：{job_id}）")
    return _VideoTimeout("视频生成超时")


def _gateway_error_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("detail") or error.get("code")
        if message:
            return str(message)
    elif isinstance(error, str) and error:
        return error
    for key in ("message", "detail", "msg"):
        if payload.get(key):
            return str(payload[key])
    return ""


def _gateway_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "").strip()[:500]
    message = _gateway_error_payload(payload)
    if message:
        return message[:500]
    return (response.text or "").strip()[:500]


def _safe_filename(name) -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1].strip()
    raw = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).lstrip(".").strip()
    if not raw:
        return "video.mp4"
    if "." not in raw:
        raw += ".mp4"
    return raw[:120]


_REFERENCE_IMAGE_FORMATS = {
    "JPEG": ("reference.jpg", "image/jpeg"),
    "PNG": ("reference.png", "image/png"),
    "WEBP": ("reference.webp", "image/webp"),
    "GIF": ("reference.gif", "image/gif"),
}


def _prepare_reference_image(data: bytes) -> tuple[str, str]:
    if not data:
        raise VideoGenerationError("引用图片为空或已损坏")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image_format = str(image.format or "").upper()
            image.load()
    except Exception as exc:
        raise VideoGenerationError("引用图片已损坏或格式不受支持") from exc
    target = _REFERENCE_IMAGE_FORMATS.get(image_format)
    if target is None:
        raise VideoGenerationError(f"引用图片格式不受支持：{image_format or '未知'}")
    return target


def _even_dimension(value: float) -> int:
    return max(2, int(round(value / 2.0)) * 2)


def _aspect_mismatch(
    actual_width: int,
    actual_height: int,
    requested_width: int,
    requested_height: int,
    tolerance: float = 0.02,
) -> bool:
    actual_ratio = actual_width / actual_height
    requested_ratio = requested_width / requested_height
    return abs(actual_ratio - requested_ratio) / requested_ratio > tolerance


def _resolve_media_tool(tool: str, missing_message: str) -> str:
    try:
        ffmpeg, ffprobe = _resolve_media_tools()
        return ffmpeg if tool == "ffmpeg" else ffprobe
    except (FileNotFoundError, OSError) as exc:
        if tool == "ffprobe" and "ffprobe" in str(exc).lower():
            raise VideoGenerationError(missing_message) from exc
        candidate = shutil.which(tool)
        if candidate:
            return candidate
        raise VideoGenerationError(missing_message) from exc


def _resolve_ffprobe() -> str:
    return _resolve_media_tool("ffprobe", "本地缺少 ffprobe，无法验证下载的视频")


def _resolve_ffmpeg() -> str:
    return _resolve_media_tool("ffmpeg", "本地缺少 ffmpeg 编码器，无法缩放视频")


def _process_timeout(
    remaining: Callable[[], float],
    job_id: str | None,
    cap: int,
) -> int:
    seconds = remaining()
    if seconds < 1.0:
        raise _timeout_error(job_id)
    return min(int(cap), int(seconds))


def _run_media_command(
    command: list[str],
    *,
    timeout: int,
    remaining: Callable[[], float],
):
    try:
        result = _run_command(command, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        remaining()
        raise RuntimeError("媒体命令执行超时") from exc
    remaining()
    return result


_STILL_IMAGE_FORMATS = {
    "image2",
    "image2pipe",
    "mjpeg",
    "gif",
    "apng",
    "webp",
    "bmp",
    "tiff",
    "ppm",
    "pgm",
    "pbm",
    "pam",
    "qoi",
    "dpx",
    "exr",
    "j2k",
    "jpegxl",
}


def _probe_video(
    path: Path,
    ffprobe: str,
    *,
    remaining: Callable[[], float],
    job_id: str | None,
) -> tuple[int, int, bool]:
    timeout = _process_timeout(remaining, job_id, 30)
    result = _run_media_command(
        [
            ffprobe,
            "-v",
            "error",
            "-count_packets",
            "-show_entries",
            "stream=codec_type,width,height,nb_read_packets"
            ":stream_disposition=attached_pic:format=format_name",
            "-of",
            "json",
            str(path),
        ],
        timeout=timeout,
        remaining=remaining,
    )
    if result.returncode != 0 or str(result.stderr or "").strip():
        detail = str(result.stderr or result.stdout or "").strip()[-400:]
        raise RuntimeError(f"ffprobe 失败：{detail}")
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise RuntimeError("ffprobe 返回了无效的 JSON") from exc
    format_info = payload.get("format")
    format_name = (
        str(format_info.get("format_name") or "").lower()
        if isinstance(format_info, dict)
        else ""
    )
    format_tokens = {
        token.strip() for token in format_name.split(",") if token.strip()
    }
    if any(
        token in _STILL_IMAGE_FORMATS
        or token.startswith("image2")
        or token.endswith("_pipe")
        for token in format_tokens
    ):
        raise RuntimeError("ffprobe 检测到静态图片伪装为视频")
    width = height = None
    has_audio = False
    for stream in payload.get("streams") or []:
        if not isinstance(stream, dict):
            continue
        if stream.get("codec_type") == "audio":
            has_audio = True
            continue
        if stream.get("codec_type") != "video":
            continue
        disposition = stream.get("disposition")
        attached_pic = (
            disposition.get("attached_pic")
            if isinstance(disposition, dict)
            else None
        )
        if attached_pic not in (None, 0, False, "0", ""):
            continue
        try:
            packet_count = int(stream.get("nb_read_packets"))
        except (TypeError, ValueError):
            packet_count = 0
        if packet_count <= 0:
            continue
        if width is None:
            stream_width = stream.get("width")
            stream_height = stream.get("height")
            if (
                isinstance(stream_width, int)
                and isinstance(stream_height, int)
                and stream_width > 0
                and stream_height > 0
            ):
                width, height = stream_width, stream_height
    if width is None or height is None:
        raise RuntimeError("ffprobe 未返回有效视频流和宽高")
    return width, height, has_audio


def _downscale_video(
    path: Path,
    short_side: int,
    *,
    width: int,
    height: int,
    has_audio: bool,
    ffprobe: str,
    remaining: Callable[[], float],
    job_id: str | None,
) -> tuple[Path, int, int, str | None]:
    if min(width, height) <= short_side:
        return path, width, height, None
    target_short = short_side if short_side % 2 == 0 else max(2, short_side - 1)
    if width >= height:
        new_height = target_short
        new_width = _even_dimension(width * target_short / height)
    else:
        new_width = target_short
        new_height = _even_dimension(height * target_short / width)
    temp_path = path.with_name(f"{path.stem}.downscale{path.suffix or '.mp4'}")
    try:
        try:
            ffmpeg = _resolve_ffmpeg()
        except VideoGenerationError as exc:
            logger.warning("视频降分辨率缺少编码器，保留原文件: %s", exc)
            return path, width, height, str(exc) or "本地缺少 ffmpeg 编码器"
        command = [
            ffmpeg,
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            f"scale={new_width}:{new_height}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
        ]
        if has_audio:
            command.extend(["-c:a", "copy"])
        command.extend(["-movflags", "+faststart", str(temp_path)])
        timeout = _process_timeout(remaining, job_id, 600)
        result = _run_media_command(command, timeout=timeout, remaining=remaining)
        if result.returncode != 0 or not temp_path.is_file() or temp_path.stat().st_size <= 0:
            detail = str(result.stderr or result.stdout or "").strip()[-400:]
            raise RuntimeError(f"ffmpeg 缩放失败：{detail}" if detail else "ffmpeg 缩放失败")
        try:
            new_width, new_height, _ = _probe_video(
                temp_path,
                ffprobe,
                remaining=remaining,
                job_id=job_id,
            )
        except _VideoTimeout:
            raise
        except Exception as exc:
            raise RuntimeError(f"缩放后的视频校验失败：{exc}") from exc
        remaining()
        os.replace(temp_path, path)
        logger.info("视频已降分辨率: path=%s size=%sx%s", path, new_width, new_height)
        return path, new_width, new_height, None
    except _VideoTimeout:
        raise
    except Exception as exc:
        logger.warning("视频降分辨率失败，保留原文件: %s", exc)
        return path, width, height, str(exc) or "视频缩放失败"
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass


def generate_video(config: dict, request: VideoRequest, output_dir: Path) -> Path:
    deadline = (
        float(request.deadline)
        if request.deadline is not None
        else time.monotonic() + float(request.timeout)
    )
    job_id: str | None = None

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise _timeout_error(job_id)
        return seconds

    base_url = str(config.get("base_url") or "").rstrip("/")
    model = str(config.get("model") or "").strip()
    api_key = str(config.get("api_key") or "")
    if not base_url or not model:
        raise VideoGenerationError("视频生成配置不完整")
    requested_width, requested_height = _target_dimensions(request.size)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    fields = {
        "model": model,
        "prompt": request.prompt,
        "seconds": str(request.seconds),
        "size": request.size,
    }
    files = None
    if request.image is not None:
        filename, mime = _prepare_reference_image(request.image)
        files = {"input_reference": (filename, request.image, mime)}
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    remaining()
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=20.0)) as client:
            seconds_left = remaining()
            post_timeout = httpx.Timeout(
                min(60.0, seconds_left),
                connect=min(20.0, seconds_left),
            )
            if files is not None:
                response = client.post(
                    f"{base_url}/videos",
                    headers=headers,
                    data=fields,
                    files=files,
                    timeout=post_timeout,
                )
            else:
                response = client.post(
                    f"{base_url}/videos",
                    headers=headers,
                    json=fields,
                    timeout=post_timeout,
                )
            if response.status_code >= 300:
                message = _gateway_error(response)
                detail = f"：{message}" if message else ""
                raise VideoGenerationError(f"创建视频任务失败（HTTP {response.status_code}）{detail}")
            try:
                created = response.json()
            except ValueError as exc:
                raise VideoGenerationError("视频接口返回了无效的 JSON") from exc
            if not isinstance(created, dict):
                raise VideoGenerationError("视频接口返回了无效响应")
            job_id = str(created.get("id") or "").strip()
            if not job_id:
                raise VideoGenerationError("视频接口未返回任务 ID")
            remaining()
            result = None
            while True:
                seconds_left = remaining()
                poll_timeout = httpx.Timeout(
                    min(60.0, seconds_left),
                    connect=min(20.0, seconds_left),
                )
                poll = client.get(
                    f"{base_url}/videos/{job_id}",
                    headers=headers,
                    timeout=poll_timeout,
                )
                remaining()
                if poll.status_code >= 300:
                    message = _gateway_error(poll)
                    detail = f"：{message}" if message else ""
                    raise VideoGenerationError(f"查询视频任务失败（HTTP {poll.status_code}）{detail}")
                try:
                    payload = poll.json()
                except ValueError as exc:
                    raise VideoGenerationError("视频任务查询返回了无效的 JSON") from exc
                if not isinstance(payload, dict):
                    raise VideoGenerationError("视频任务查询返回了无效响应")
                status = str(payload.get("status") or "").strip().lower()
                if status == "completed":
                    result = payload.get("result")
                    break
                if status in {"failed", "cancelled", "canceled"}:
                    message = _gateway_error_payload(payload) or status
                    raise VideoGenerationError(f"视频生成失败：{message}")
                seconds_left = remaining()
                time.sleep(min(5.0, seconds_left))
            if not isinstance(result, dict):
                raise VideoGenerationError("视频任务未返回结果")
            url = str(result.get("url") or "").strip()
            if not url:
                raise VideoGenerationError("视频结果缺少下载地址")
            filename = _safe_filename(result.get("filename"))
            path = output_dir / filename
            if path.exists():
                path = output_dir / f"{path.stem}-{uuid.uuid4().hex[:8]}{path.suffix}"
            part_path = path.with_name(f"{path.name}.part")
            try:
                seconds_left = remaining()
                download_timeout = httpx.Timeout(
                    min(300.0, seconds_left),
                    connect=min(30.0, seconds_left),
                )
                with client.stream(
                    "GET",
                    url,
                    follow_redirects=True,
                    timeout=download_timeout,
                ) as download:
                    remaining()
                    if download.status_code != 200:
                        raise VideoGenerationError(f"下载视频失败（HTTP {download.status_code}）")
                    media_type = (
                        (download.headers.get("content-type") or "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                    )
                    if (
                        media_type.startswith("text/")
                        or media_type == "application/json"
                        or media_type.endswith("+json")
                    ):
                        raise VideoGenerationError("下载地址返回了文本或 JSON，不是视频")
                    expected_length = None
                    if "content-encoding" not in download.headers:
                        raw_length = download.headers.get("content-length")
                        if raw_length and raw_length.isdigit():
                            expected_length = int(raw_length)
                    downloaded = 0
                    with part_path.open("wb") as handle:
                        for chunk in download.iter_bytes():
                            remaining()
                            if chunk:
                                handle.write(chunk)
                                downloaded += len(chunk)
                    remaining()
                    if downloaded <= 0 or not part_path.is_file() or part_path.stat().st_size <= 0:
                        raise VideoGenerationError("下载的视频文件为空")
                    if expected_length is not None and downloaded != expected_length:
                        raise VideoGenerationError("视频下载中断，文件不完整")
                    ffprobe = _resolve_ffprobe()
                    try:
                        width, height, has_audio = _probe_video(
                            part_path,
                            ffprobe,
                            remaining=remaining,
                            job_id=job_id,
                        )
                    except _VideoTimeout:
                        raise
                    except Exception as exc:
                        raise VideoGenerationError(f"下载的视频无效：{exc}") from exc
                    remaining()
                    os.replace(part_path, path)
            finally:
                try:
                    if part_path.exists():
                        part_path.unlink()
                except OSError:
                    pass
    except httpx.HTTPError as exc:
        if time.monotonic() >= deadline:
            raise _timeout_error(job_id) from exc
        raise VideoGenerationError(f"视频接口请求失败：{exc}") from exc
    final_path, final_width, final_height, failure_reason = _downscale_video(
        path,
        min(requested_width, requested_height),
        width=width,
        height=height,
        has_audio=has_audio,
        ffprobe=ffprobe,
        remaining=remaining,
        job_id=job_id,
    )
    remaining()
    reasons = []
    if _aspect_mismatch(final_width, final_height, requested_width, requested_height):
        reasons.append(f"画幅比例与请求 {request.size} 不一致")
    if failure_reason:
        reasons.append(failure_reason)
    if reasons:
        notice = (
            f"视频规格提示：实际宽高 {final_width}x{final_height}，"
            f"原因：{'；'.join(reasons)}"
        )
        if request.on_notice is not None:
            try:
                request.on_notice(notice)
            except Exception:
                logger.exception("视频规格提示回调失败")
        else:
            logger.warning("%s", notice)
    return final_path
