import pytest

from app.assistant import direct_image, direct_video
from app.assistant.media_intent import classify_text
from app.services.video_generation_config import DEFAULT_KEYWORDS


CASES = [
    ("生成一张视频封面", "image", False),
    ("不要生成视频，只解释原理", "chat", False),
    ("视频生成失败怎么办", "chat", False),
    ("来看看这个视频", "chat", False),
    ("封面尺寸是多少", "chat", False),
    ("生成一段雨中街道的视频", "video", False),
    ("生成视频 一只猫", "video", False),
    ("仿照这张图生成视频", "video", True),
    ("图生视频 一只猫", "video", False),
    ("生成一张海报", "image", False),
]


@pytest.mark.parametrize("text,expected,has_image", CASES)
def test_classify_text_table(text, expected, has_image):
    assert classify_text(text, has_image=has_image, video_keywords=DEFAULT_KEYWORDS) == expected


@pytest.mark.parametrize("text,expected,has_image", CASES)
def test_direct_media_should_bypass_consistent(text, expected, has_image):
    assert direct_video.should_bypass(text, DEFAULT_KEYWORDS) == (expected == "video")
    assert direct_image.should_bypass(text, has_image=has_image) == (expected == "image")


def test_video_keywords_are_configurable():
    assert classify_text("开拍 一只猫", video_keywords=["开拍"]) == "video"
    assert classify_text("生成视频 一只猫", video_keywords=["开拍"]) == "chat"
    assert classify_text("生成一段雨中街道的视频", video_keywords=["开拍"]) == "chat"
    assert classify_text("拍一段猫的视频", video_keywords=["开拍"]) == "chat"
    assert classify_text("拍一段猫的视频", video_keywords=["拍视频"]) == "video"
    assert classify_text("生成视频 一只猫", video_keywords=[]) == "chat"
    assert classify_text("开拍 一只猫", video_keywords=[]) == "chat"
    assert classify_text("图生视频", video_keywords=[]) == "chat"
    assert classify_text("生成视频 一只猫", video_keywords=DEFAULT_KEYWORDS) == "video"
    assert classify_text("生成视频封面", video_keywords=["生成视频"]) == "image"
    assert classify_text("不要生成视频", video_keywords=["生成视频"]) == "chat"


def test_direct_video_should_bypass_respects_configured_keywords():
    assert direct_video.should_bypass("生成视频 一只猫", ["开拍"]) is False
    assert direct_video.should_bypass("开拍 一只猫", ["开拍"]) is True
    assert direct_video.should_bypass("生成视频 一只猫", []) is False


@pytest.mark.parametrize("text", ["你好", "今天天气怎么样"])
def test_ordinary_chat(text):
    assert classify_text(text) == "chat"
