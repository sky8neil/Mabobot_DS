"""Bypass the chat model for an explicit @ image request."""
from __future__ import annotations

import base64
import uuid
from pathlib import Path

GENERATE_MARKS = ("生成一张", "画一张", "生图", "封面", "海报")
EDIT_MARKS = ("改成", "仿照", "照着这张")
OUTPUT_ROOT = Path(r"C:\Users\Administrator\Mabobot\data\direct_image")


def should_bypass(text: str, *, has_image: bool) -> bool:
    if any(mark in text for mark in GENERATE_MARKS):
        return True
    return bool(has_image) and any(mark in text for mark in EDIT_MARKS)


def image_bytes_from_payload(payload: str | None) -> bytes | None:
    if not payload:
        return None
    raw = payload.split(",", 1)[1] if payload.startswith("data:") else payload
    return base64.b64decode(raw)


def generate(prompt: str, *, image_bytes: bytes | None = None, image_name: str = "reference.png") -> list[Path]:
    from app.services.image_generation_config import read_settings
    from app.services.image_generation_service import ImageInput, ImageRequest, generate_images

    images = [ImageInput.from_bytes(image_bytes, image_name)] if image_bytes else []
    request = ImageRequest(prompt=prompt, images=images, count=1, timeout=240, actor="direct-image")
    output_dir = OUTPUT_ROOT / uuid.uuid4().hex
    output_dir.mkdir(parents=True, exist_ok=True)
    result = generate_images(read_settings(), request, output_dir)
    paths = getattr(result, "paths", None)
    if paths is None:
        paths = result[0]
    return [Path(path) for path in paths]
