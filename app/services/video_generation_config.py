"""Versioned direct video generation configuration; credentials stay on the host."""
from __future__ import annotations

import copy
import json
import re
import threading

KEY = "VIDEO_GENERATION_CONFIG_SECRET"
CATEGORY = "video_generation"
_lock = threading.RLock()

DEFAULT_KEYWORDS = [
    "生成视频", "视频生成", "生成一段视频", "生成一个视频", "生成短视频", "生成个视频",
    "做个视频", "做视频", "做段视频", "做一个小视频", "搞个视频",
    "来段视频", "来一段视频", "拍个视频", "拍段视频", "制作视频",
    "文生视频", "图生视频", "生成动画", "做个动画",
    "让这张动起来", "让这张图动起来", "让图片动起来",
]


class VideoConfigError(ValueError):
    pass


class VideoConfigConflict(VideoConfigError):
    pass


def _defaults() -> dict:
    return {
        "enabled": False,
        "model": "muse2api/muse-video",
        "base_url": "https://magpie.803866.xyz/v1",
        "api_key": "",
        "default_seconds": 6,
        "default_size": "854x480",
        "timeout": 1200,
        "retention_hours": 12,
        "keywords": list(DEFAULT_KEYWORDS),
    }


def _validate_data(data) -> dict:
    if not isinstance(data, dict):
        raise VideoConfigError("视频生成配置格式不正确")
    enabled = data.get("enabled")
    if type(enabled) is not bool:
        raise VideoConfigError("启用开关必须为布尔值")
    model = data.get("model")
    if not isinstance(model, str):
        raise VideoConfigError("模型必须为字符串")
    model = model.strip()
    if not 1 <= len(model) <= 128:
        raise VideoConfigError("模型名称长度必须为 1–128 个字符")
    base_url = data.get("base_url")
    if (
        not isinstance(base_url, str)
        or not (base_url.startswith("http://") or base_url.startswith("https://"))
        or any(char.isspace() for char in base_url)
    ):
        raise VideoConfigError("API 地址必须以 http:// 或 https:// 开头且不含空白字符")
    api_key = data.get("api_key", "")
    if not isinstance(api_key, str):
        raise VideoConfigError("API Key 必须为字符串")
    if len(api_key) > 4096 or any(char in api_key for char in "\r\n\x00"):
        raise VideoConfigError("API Key 格式不正确")
    default_seconds = data.get("default_seconds")
    if type(default_seconds) is not int or not 1 <= default_seconds <= 30:
        raise VideoConfigError("默认时长必须为 1–30 的整数")
    default_size = data.get("default_size")
    if not isinstance(default_size, str) or not re.fullmatch(r"\d{2,5}x\d{2,5}", default_size):
        raise VideoConfigError("默认分辨率格式应为 宽x高")
    width, height = (int(part) for part in default_size.split("x"))
    if width <= 0 or height <= 0:
        raise VideoConfigError("默认分辨率必须为正数")
    if width % 2 or height % 2:
        raise VideoConfigError("默认分辨率宽高必须为偶数")
    short_side, long_side = min(width, height), max(width, height)
    if not 240 <= short_side <= 2160:
        raise VideoConfigError("默认分辨率短边必须为 240–2160")
    if long_side > 5040:
        raise VideoConfigError("默认分辨率长边不能超过 5040")
    timeout = data.get("timeout")
    if type(timeout) is not int or not 60 <= timeout <= 3600:
        raise VideoConfigError("超时必须为 60–3600 的整数")
    retention_hours = data.get("retention_hours")
    if (
        isinstance(retention_hours, bool)
        or not isinstance(retention_hours, (int, float))
        or not 0.1 <= float(retention_hours) <= 720
    ):
        raise VideoConfigError("保留时长必须为 0.1–720 小时")
    keywords = data.get("keywords")
    if not isinstance(keywords, list) or not 1 <= len(keywords) <= 200:
        raise VideoConfigError("关键词必须为 1–200 个非空字符串")
    cleaned_keywords = []
    seen = set()
    for keyword in keywords:
        if not isinstance(keyword, str):
            raise VideoConfigError("关键词必须为字符串")
        item = keyword.strip()
        if not item:
            raise VideoConfigError("关键词不能为空")
        if len(item) > 64:
            raise VideoConfigError("单个关键词不能超过 64 个字符")
        if item not in seen:
            seen.add(item)
            cleaned_keywords.append(item)
    if not cleaned_keywords:
        raise VideoConfigError("至少需要一个关键词")
    return {
        "enabled": enabled,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "default_seconds": default_seconds,
        "default_size": default_size,
        "timeout": timeout,
        "retention_hours": float(retention_hours),
        "keywords": cleaned_keywords,
    }


def read_settings(db=None) -> dict:
    if db is None:
        from app.models.base import SessionLocal
        with SessionLocal() as session:
            return read_settings(session)
    from app.models.setting import Setting
    row = db.query(Setting).filter_by(key=KEY).first()
    if not row:
        data = _defaults()
        data["version"] = 0
        return data
    try:
        raw = json.loads(row.value)
    except (ValueError, TypeError) as exc:
        raise VideoConfigError("视频生成配置损坏，请检查配置") from exc
    if not isinstance(raw, dict):
        raise VideoConfigError("视频生成配置损坏，请检查配置")
    version = raw.get("version", 0)
    if type(version) is not int or version < 0:
        raise VideoConfigError("视频生成配置损坏，请检查配置")
    merged = _defaults()
    for key in merged:
        if key in raw:
            merged[key] = raw[key]
    try:
        data = _validate_data(merged)
    except VideoConfigError as exc:
        raise VideoConfigError("视频生成配置损坏，请检查配置") from exc
    data["version"] = version
    return data


def public_settings(data) -> dict:
    public = copy.deepcopy(data)
    public["key_configured"] = bool(public.pop("api_key", ""))
    return public


def update_settings(db, payload) -> dict:
    from app.models.setting import Setting
    from sqlalchemy.exc import IntegrityError
    with _lock:
        current = read_settings(db)
        if not isinstance(payload, dict) or payload.get("version") != current["version"]:
            raise VideoConfigConflict("配置已变化，请刷新后重试")
        candidate = {}
        for key in (
            "enabled", "model", "base_url", "default_seconds", "default_size",
            "timeout", "retention_hours", "keywords",
        ):
            candidate[key] = payload[key] if key in payload else current[key]
        candidate["api_key"] = payload["api_key"] if "api_key" in payload else current.get("api_key", "")
        data = _validate_data(candidate)
        data["version"] = current["version"] + 1
        row = db.query(Setting).filter_by(key=KEY).first()
        serialized = json.dumps(data, ensure_ascii=False)
        if row:
            changed = db.query(Setting).filter_by(id=row.id, value=row.value).update(
                {"value": serialized, "category": CATEGORY}, synchronize_session=False,
            )
            if not changed:
                db.rollback()
                raise VideoConfigConflict("配置已变化，请刷新后重试")
        else:
            db.add(Setting(key=KEY, value=serialized, category=CATEGORY))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise VideoConfigConflict("配置已变化，请刷新后重试") from None
        return public_settings(data)
