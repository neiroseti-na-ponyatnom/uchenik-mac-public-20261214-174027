"""Голос Ученика и команда «вот это сохрани».

Модуль Telegram вызывает accept_voice_file и сам звук не распознаёт.
"""

from __future__ import annotations


def accept_voice_file(*args, **kwargs):
    from uchenik.voice.intake import accept_voice_file as impl

    return impl(*args, **kwargs)
