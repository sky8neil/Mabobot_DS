"""Pure media-intent classification for text messages.

This module intentionally has no database/network imports so it can be shared
by the assistant handler, direct media modules and plugins.
"""
from __future__ import annotations

from functools import lru_cache
import re

from app.services.video_generation_config import DEFAULT_KEYWORDS

GENERATE_MARKS = ("生成一张", "画一张", "生图", "封面", "海报")
EDIT_MARKS = ("改成", "仿照", "照着这张")

NEGATION_RE = re.compile(
    r"(不要|不用|不需要|别|无需|不必|不想)(再)?"
    r"(生成|做|来|拍|制作|搞|弄|剪辑|合成|生图|画图|画一张|画个|图生视频|文生视频)"
)
CONSULT_WORDS = (
    "怎么", "如何", "为什么", "为啥", "什么是", "是什么", "教程", "步骤",
    "原理", "区别", "失败", "报错", "异常", "打不开", "看不了", "怎么办",
    "多少", "几秒", "多久",
)
_ACTION_VIDEO_VERBS = ("生成", "制作", "剪辑", "合成", "做", "来", "拍", "搞", "弄")
ACTION_VIDEO_RE = re.compile(
    r"(?:生成|制作|剪辑|合成|做|来|拍|搞|弄)(?!的)"
    r"(?:一个|一段|个|段|条|支|部)?"
    r"[^。！？\n]{0,40}?"
    r"(?:视频|短片|动画)"
    r"(?!封面|图片|海报|截图|素材|文件|格式|大小|时长|分辨率)"
)
# Viewing/summary phrasing such as "来看看这个视频" is not a generation request.
VIEW_ONLY_RE = re.compile(r"(?:看看|看一下|看下|观看|欣赏)[^。！？\n]{0,20}(?:视频|短片|动画)")
VIDEO_KEYWORD_BLOCK_SUFFIXES = (
    "封面", "图片", "海报", "截图", "素材", "文件", "格式", "大小", "时长", "分辨率",
)


def is_blocked_text(text: str) -> bool:
    """Return True for negated, question, troubleshooting or view-only text."""
    text = str(text or "").strip()
    return bool(
        NEGATION_RE.search(text)
        or any(word in text for word in CONSULT_WORDS)
        or text.endswith(("？", "?", "吗"))
        or VIEW_ONLY_RE.search(text)
    )


def _normalize_keywords(keywords):
    if keywords is None:
        return tuple(DEFAULT_KEYWORDS)
    if isinstance(keywords, str):
        return (keywords,)
    return tuple(keywords)


def _enabled_action_verbs(keywords) -> tuple[str, ...]:
    """Action verbs are only loose-matched when a configured keyword enables them."""
    enabled = set()
    for keyword in keywords:
        item = str(keyword or "").strip()
        if not item:
            continue
        for verb in _ACTION_VIDEO_VERBS:
            if item.startswith(verb):
                enabled.add(verb)
                break
    return tuple(verb for verb in _ACTION_VIDEO_VERBS if verb in enabled)


@lru_cache(maxsize=32)
def _action_video_re(verbs: tuple[str, ...]):
    if not verbs:
        return None
    alternatives = "|".join(re.escape(verb) for verb in verbs)
    return re.compile(
        rf"(?:{alternatives})(?!的)"
        r"(?:一个|一段|个|段|条|支|部)?"
        r"[^。！？\n]{0,40}?"
        r"(?:视频|短片|动画)"
        r"(?!封面|图片|海报|截图|素材|文件|格式|大小|时长|分辨率)"
    )


def _keyword_matches(text: str, keywords) -> bool:
    for keyword in keywords:
        if not keyword:
            continue
        start = 0
        while True:
            index = text.find(keyword, start)
            if index < 0:
                break
            after = text[index + len(keyword):]
            if not after.startswith(VIDEO_KEYWORD_BLOCK_SUFFIXES):
                return True
            start = index + 1
    return False


def classify_text(text: str, *, has_image: bool = False, video_keywords=None) -> str:
    text = str(text or "").strip()
    if not text:
        return "chat"

    # Negation, questions and troubleshooting requests never invoke a model.
    if is_blocked_text(text):
        return "chat"

    keywords = _normalize_keywords(video_keywords)
    action_re = _action_video_re(_enabled_action_verbs(keywords))

    # Explicit video generation wins over image wording (e.g. "仿照这张图生成视频").
    if _keyword_matches(text, keywords) or (action_re is not None and action_re.search(text)):
        return "video"

    if any(mark in text for mark in GENERATE_MARKS):
        return "image"
    if has_image and any(mark in text for mark in EDIT_MARKS):
        return "image"

    return "chat"
