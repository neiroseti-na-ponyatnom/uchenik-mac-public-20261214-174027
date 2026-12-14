"""Совместимость продукта без персонального разового допуска разработчика.

Обычные пользовательские разрешения остаются в model_policy. Здесь нет
доступа к БД, прежним запросам, credentials или возможности включить исключение.
"""
from contextlib import contextmanager

CONSENT_ID = "disabled-personal-live-cycle"


def _deny(*args, **kwargs):
    from uchenik.model_policy import ModelStartDenied
    raise ModelStartDenied("personal_authorization_not_distributed")


prepare = confirm = require = reserve = _row = _deny


def enabled():
    return False


def scoped():
    return False


def validate_request(messages, *, purpose):
    return None


def scoped_status(result):
    return result


def turn_sources(refs):
    # Обычный путь прежде не приписывал источники пользовательской реплике.
    return []


@contextmanager
def lesson_scope(binding, transcript, frames):
    yield


@contextmanager
def practice_scope(competency_id, context_id):
    _deny()
    yield
