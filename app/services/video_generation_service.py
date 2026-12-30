"""OpenAI-style video generation client with optional local downscaling."""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.utils.video_frames import _resolve_media_tools, _run_command

logger = logging.getLogger(__name__)


class VideoGenerationError(RuntimeError):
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


def target_short_side(size: str) -> int:
    match = re.fullmatch(r"\s*(\d{2,5})\s*[xX]\s*(\d{2,5})\s*", str(size or ""))
    if not match:
        raise VideoGenerationError("视频尺寸格式无效")
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise VideoGenerationError("视频尺寸必须为正数")
    return min(width, height)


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


def _image_mime(name: str, data: bytes) -> str:
    guessed = mimetypes.guess_type(name or "")[0]
    if guessed and guessed.startswith("image/"):
        return guessed
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/png"


def _even_dimension(value: float) -> int:
    return max(2, int(round(value / 2.0)) * 2)


def _probe_video(path: Path, ffprobe: str) -> tuple[int, int, bool]:
    result = _run_command(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height",
            "-of",
            "json",
            str(path),
        ],
        timeout=30,
    )
    if result.returncode != 0:
        detail = str(result.stderr or result.stdout or "").strip()[-400:]
        raise RuntimeError(f"ffprobe 失败：{detail}")
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise RuntimeError("ffprobe 返回了无效的 JSON") from exc
    width = height = None
    has_audio = False
    for stream in payload.get("streams") or []:
        if not isinstance(stream, dict):
            continue
        if stream.get("codec_type") == "audio":
            has_audio = True
        elif stream.get("codec_type") == "video" and width is None:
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
        raise RuntimeError("ffprobe 未返回视频宽高")
    return width, height, has_audio


def _downscale_video(path: Path, short_side: int) -> Path:
    temp_path = path.with_name(f"{path.stem}.downscale{path.suffix or '.mp4'}")
    try:
        ffmpeg, ffprobe = _resolve_media_tools()
        width, height, has_audio = _probe_video(path, ffprobe)
        if min(width, height) <= short_side:
            return path
        if width >= height:
            new_height = short_side
            new_width = _even_dimension(width * short_side / height)
        else:
            new_width = short_side
            new_height = _even_dimension(height * short_side / width)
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
        result = _run_command(command, timeout=600)
        if result.returncode != 0 or not temp_path.is_file() or temp_path.stat().st_size <= 0:
            detail = str(result.stderr or result.stdout or "").strip()[-400:]
            raise RuntimeError(f"ffmpeg 失败：{detail}")
        os.replace(temp_path, path)
        logger.info("视频已降分辨率: path=%s size=%sx%s", path, new_width, new_height)
        return path
    except Exception as exc:
        logger.warning("视频降分辨率失败，保留原文件: %s", exc)
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass
        return path


def generate_video(config: dict, request: VideoRequest, output_dir: Path) -> Path:
    base_url = str(config.get("base_url") or "").rstrip("/")
    model = str(config.get("model") or "").strip()
    api_key = str(config.get("api_key") or "")
    if not base_url or not model:
        raise VideoGenerationError("视频生成配置不完整")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    fields = {
        "model": model,
        "prompt": request.prompt,
        "seconds": str(request.seconds),
        "size": request.size,
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=20.0)) as client:
            if request.image:
                files = {
                    "input_reference": (
                        request.image_name or "reference.png",
                        request.image,
                        _image_mime(request.image_name, request.image),
                    )
                }
                response = client.post(f"{base_url}/videos", headers=headers, data=fields, files=files)
            else:
                response = client.post(f"{base_url}/videos", headers=headers, json=fields)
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
            deadline = time.monotonic() + max(1.0, float(request.timeout))
            result = None
            while True:
                if time.monotonic() >= deadline:
                    raise VideoGenerationError("视频生成超时")
                poll = client.get(f"{base_url}/videos/{job_id}", headers=headers)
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
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VideoGenerationError("视频生成超时")
                time.sleep(min(5.0, remaining))
            if not isinstance(result, dict):
                raise VideoGenerationError("视频任务未返回结果")
            url = str(result.get("url") or "").strip()
            if not url:
                raise VideoGenerationError("视频结果缺少下载地址")
            filename = _safe_filename(result.get("filename"))
            path = output_dir / filename
            if path.exists():
                path = output_dir / f"{path.stem}-{uuid.uuid4().hex[:8]}{path.suffix}"
            with client.stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=httpx.Timeout(300.0, connect=30.0),
            ) as download:
                if download.status_code != 200:
                    raise VideoGenerationError(f"下载视频失败（HTTP {download.status_code}）")
                with path.open("wb") as handle:
                    for chunk in download.iter_bytes():
                        if chunk:
                            handle.write(chunk)
            if not path.is_file() or path.stat().st_size <= 0:
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass
                raise VideoGenerationError("下载的视频文件为空")
    except httpx.HTTPError as exc:
        raise VideoGenerationError(f"视频接口请求失败：{exc}") from exc
    short_side = target_short_side(request.size)
    return _downscale_video(path, short_side)
