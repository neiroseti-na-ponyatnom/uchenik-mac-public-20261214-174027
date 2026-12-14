"""Раздельные потоки. Речь занятия и озвучка Ученика — не просьбы человека."""

from __future__ import annotations

OWNER_MIC = "owner_mic"
AGENT_TTS = "agent_tts"
LESSON_AUDIO = "lesson_audio"
LESSON_VIDEO = "lesson_video"
TEXT = "text"
TELEGRAM_OWNER = "telegram_owner"
TELEGRAM_MATERIAL = "telegram_material"

USER_STREAMS = {OWNER_MIC, TEXT, TELEGRAM_OWNER}
BLOCKED_STREAMS = {AGENT_TTS, LESSON_AUDIO, LESSON_VIDEO, TELEGRAM_MATERIAL}


def is_user_stream(stream: str) -> bool:
    return stream in USER_STREAMS
