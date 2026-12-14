"""Локальная проверяемая аналитика Штирлица. Сети, секретов и отправки нет."""
from __future__ import annotations

import hashlib
import html
import json
import math
import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.1.0"
MAX_POSTS = 20000


class Invalid(ValueError):
    """Некорректные данные или несовпадающее основание анализа."""


def stamp(value):
    if not isinstance(value, str):
        raise Invalid("Время должно быть строкой ISO с часовым поясом.")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise Invalid("Некорректная дата.") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise Invalid("Время без часового пояса не допускается.")
    return result.astimezone(timezone.utc)


def text(value, name, limit=1000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise Invalid(f"Некорректное поле {name}.")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise Invalid(f"Управляющий символ в {name}.")
    return value.strip()


def counter(value):
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 10**12:
        raise Invalid("Счётчик должен быть неотрицательным целым или null, не догадкой.")
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def load(path):
    p = Path(path)
    if p.stat().st_size > 64 * 1024 * 1024:
        raise Invalid("Слишком большой JSON: предел 64 МБ.")
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise Invalid("Повторяющийся ключ JSON.")
            out[key] = value
        return out
    def bad_constant(value):
        raise Invalid("Недопустимая числовая константа JSON.")
    return json.loads(p.read_text(encoding="utf-8-sig"), object_pairs_hook=unique,
                      parse_constant=bad_constant)


def profile(value):
    if not isinstance(value, dict):
        raise Invalid("Профиль должен быть объектом.")
    # Наблюдение за конкурентами не требует заранее знать позиционирование.
    owner = text(value['owner'], 'владелец', 120) if value.get('owner') not in (None, '') else None
    niche = text(value['niche'], 'тематика', 1000) if value.get('niche') not in (None, '') else None
    audience = text(value['audience'], 'аудитория', 1000) if value.get('audience') not in (None, '') else None
    start, end = stamp(value.get("start")), stamp(value.get("end"))
    if end <= start or end - start > timedelta(days=366):
        raise Invalid("Выберите непустой период не больше 366 дней.")
    sources = value.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 200:
        raise Invalid("Нужно от 1 до 200 явно выбранных источников.")
    out, seen = [], set()
    for source in sources:
        if not isinstance(source, dict):
            raise Invalid("Источник должен быть объектом.")
        sid = text(source.get("id"), "ID канала", 40)
        if not re.fullmatch(r"[1-9][0-9]{0,19}", sid) or sid in seen:
            raise Invalid("ID канала должен быть уникальным положительным числом, записанным строкой.")
        seen.add(sid)
        role = source.get("role")
        if role not in ("competitor", "source"):
            raise Invalid("Роль источника: competitor или source.")
        username = source.get("username")
        if username is not None and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username):
            raise Invalid("Некорректное публичное имя Telegram.")
        out.append({"id": sid, "title": text(source.get("title"), "канал", 160),
                    "role": role, "username": username})
    return {"owner": owner, "niche": niche, "audience": audience,
            "start": start.isoformat(), "end": end.isoformat(),
            "sources": sorted(out, key=lambda s: s["id"])}


def prepare(raw, settings):
    """Не удаляет кросс-посты: частота считается по фактам публикации, не по тексту."""
    cfg = profile(settings)
    if not isinstance(raw, dict) or not isinstance(raw.get("posts"), list):
        raise Invalid("Нужен объект с posts и coverage.")
    if len(raw["posts"]) > MAX_POSTS:
        raise Invalid("Превышен предел числа постов учебного этапа.")
    observed = stamp(raw.get("observed_at"))
    start, end = stamp(cfg["start"]), stamp(cfg["end"])
    if end > observed:
        raise Invalid("Конец периода позже даты наблюдения: будущие данные ещё не собраны.")
    allowed = {s["id"]: s for s in cfg["sources"]}
    coverage = raw.get("coverage")
    if not isinstance(coverage, list):
        raise Invalid("Нужен явный отчёт о полноте по каждому источнику.")
    checked, ids = [], set()
    for row in coverage:
        if not isinstance(row, dict):
            raise Invalid("Некорректная строка полноты.")
        sid = row.get("channel_id")
        if sid not in allowed or sid in ids:
            raise Invalid("Полнота указана для неизвестного или повторного источника.")
        ids.add(sid)
        a, b = stamp(row.get("start")), stamp(row.get("end"))
        status = row.get("status")
        if status not in ("complete", "partial", "unavailable") or b <= a:
            raise Invalid("Некорректная полнота источника.")
        if status == "complete" and (a > start or b < end):
            raise Invalid("Заявленная полнота не покрывает выбранный период.")
        ignored = counter(row.get("ignored_without_text"))
        reason = row.get("reason")
        if reason is not None:
            reason = text(reason, "причина статуса охвата", 160)
        checked.append({"channel_id": sid, "start": a.isoformat(), "end": b.isoformat(),
                        "status": status, "ignored_without_text": ignored, "reason": reason})
    if ids != set(allowed):
        raise Invalid("Для каждого выбранного источника должна быть указана полнота.")
    coverage_by = {r["channel_id"]: r for r in checked}
    posts, keys = [], set()
    for row in raw["posts"]:
        if not isinstance(row, dict):
            raise Invalid("Пост должен быть объектом.")
        sid = row.get("channel_id")
        if sid not in allowed:
            raise Invalid("Пост не из выбранного источника.")
        if coverage_by[sid]["status"] == "unavailable":
            raise Invalid("Недоступный источник не может содержать собранные посты.")
        mid = row.get("message_id")
        if type(mid) is not int or not 1 <= mid <= 2**31 - 1:
            raise Invalid("Некорректный номер сообщения.")
        key = f"{sid}:{mid}"
        if key in keys:
            raise Invalid("Повторный ID поста: сначала объедините его наблюдения, не считайте дважды.")
        keys.add(key)
        created = stamp(row.get("published_at"))
        if created > observed:
            raise Invalid("Пост опубликован позже наблюдения.")
        if not start <= created < end:
            continue
        body = text(row.get("text"), "текст поста", 20000)
        source = allowed[sid]
        base = source["username"] or f"c/{sid}"
        views, reactions, comments = (counter(row.get(k)) for k in ("views", "reactions", "comments"))
        posts.append({"key": key, "channel_id": sid, "message_id": mid,
                      "published_at": created.isoformat(), "text": body,
                      "text_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                      "url": f"https://t.me/{base}/{mid}",
                      "views": views, "reactions": reactions, "comments": comments})
    posts.sort(key=lambda p: (p["published_at"], p["key"]))
    scope = raw.get("scope", "provided_texts_only")
    if scope not in ("text_posts_only", "provided_texts_only"):
        raise Invalid("Неизвестная область содержания выгрузки.")
    batch = {"format": 1, "version": VERSION, "profile": cfg, "scope": scope,
             "observed_at": observed.isoformat(), "coverage": sorted(checked, key=lambda r: r["channel_id"]),
             "posts": posts}
    batch["input_sha256"] = digest(batch)
    return batch


def validate_batch(batch):
    if not isinstance(batch, dict):
        raise Invalid("Нет входной партии.")
    original = batch.get("input_sha256")
    if original != digest({k: v for k, v in batch.items() if k != "input_sha256"}):
        raise Invalid("Входная партия изменена.")
    rebuilt = prepare({"observed_at": batch.get("observed_at"), "posts": batch.get("posts"),
                       "coverage": batch.get("coverage"), "scope": batch.get("scope")}, batch.get("profile"))
    if rebuilt != batch:
        raise Invalid("Партия не соответствует нормализованному формату.")
    return batch


IDEA_PRESENTATION_LIMITS = {'title': 140, 'angle': 800, 'format': 160}


def checked_idea_presentation(value):
    """Проверка формы подачи, не оценка креативности или достоверности замысла."""
    if not isinstance(value, dict) or set(value) != set(IDEA_PRESENTATION_LIMITS):
        raise Invalid('У подачи идеи нужны заголовок, замысел и вариант подачи.')
    return {name: text(value[name], 'подача идеи: ' + name, limit)
            for name, limit in IDEA_PRESENTATION_LIMITS.items()}


def annotate(batch, labels):
    validate_batch(batch)
    if not isinstance(labels, dict) or labels.get("input_sha256") != batch["input_sha256"]:
        raise Invalid("Разметка относится к другому периоду, профилю или набору.")
    taxonomy = labels.get("taxonomy")
    if not isinstance(taxonomy, list) or len(taxonomy) > 200:
        raise Invalid("Нужен список тем.")
    topics = {}
    titles = set()
    for topic in taxonomy:
        if not isinstance(topic, dict):
            raise Invalid("Некорректная тема.")
        tid = text(topic.get("id"), "ID темы", 60)
        title = text(topic.get("title"), "название темы", 160)
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,59}", tid) or tid in topics or title.casefold() in titles:
            raise Invalid("Повторная или некорректная тема.")
        titles.add(title.casefold())
        topics[tid] = title
    posts = {p["key"]: p for p in batch["posts"]}
    rows = labels.get("items")
    if not isinstance(rows, list) or len(rows) != len(posts):
        raise Invalid("Разметка должна покрывать все посты, включая сомнительные.")
    out = {}
    for row in rows:
        if not isinstance(row, dict):
            raise Invalid("Некорректная разметка.")
        key = row.get("key")
        if key not in posts or key in out:
            raise Invalid("Чужой или повторный ID разметки.")
        confidence = row.get("certainty")
        if confidence not in ("clear", "uncertain", "insufficient"):
            raise Invalid("Не указана уверенность разметки.")
        topic_ids = row.get("topic_ids")
        if not isinstance(topic_ids, list) or len(topic_ids) > 3 or any(type(t) is not str for t in topic_ids):
            raise Invalid("Нужно не больше трёх ID тем на пост.")
        if len(set(topic_ids)) != len(topic_ids) or any(t not in topics for t in topic_ids):
            raise Invalid("Неизвестная или повторная тема поста.")
        if confidence == "clear" and not topic_ids:
            raise Invalid("Уверенно размеченный пост должен иметь тему.")
        quote = text(row.get("evidence"), "цитата-основание", 1000)
        if quote not in posts[key]["text"]:
            raise Invalid("Цитата не найдена в исходном посте.")
        idea = row.get("idea")
        if idea is not None:
            idea = text(idea, "идея", 600)
        if confidence != "clear" and idea is not None:
            raise Invalid("Идея не должна опираться на неуверенную классификацию.")
        out[key] = {"certainty": confidence, "topic_ids": topic_ids, "evidence": quote, "idea": idea}
        if 'idea_presentation' in row:
            presentation = row['idea_presentation']
            if idea is None:
                if presentation is not None:
                    raise Invalid('Подача не может существовать без подтверждённого направления идеи.')
            else:
                presentation = checked_idea_presentation(presentation)
            out[key]['idea_presentation'] = presentation
    return topics, out


def analyse(batch, labels):
    topics, annotations = annotate(batch, labels)
    sources = {s["id"]: s for s in batch["profile"]["sources"]}
    observed = stamp(batch["observed_at"])
    competitors = [p for p in batch["posts"] if sources[p["channel_id"]]["role"] == "competitor"]
    clear = [p for p in competitors if annotations[p["key"]]["certainty"] == "clear"]
    mature = [p for p in clear if observed - stamp(p["published_at"]) >= timedelta(hours=24)]
    frequency = []
    for tid, title in topics.items():
        rows = [p for p in clear if tid in annotations[p["key"]]["topic_ids"]]
        if rows:
            frequency.append({"topic_id": tid, "title": title, "posts": len(rows),
                              "channels": len({p["channel_id"] for p in rows}),
                              "distinct_texts": len({p["text_hash"] for p in rows}),
                              "share_of_classified_posts": round(len(rows) / len(clear), 4),
                              "post_keys": [p["key"] for p in rows]})
    frequency.sort(key=lambda r: (-r["posts"], -r["channels"], r["topic_id"]))
    # Один отсортированный ряд на канал/показатель; исключение текущего поста
    # выбирает медиану по индексам, не строит заново список остальных постов.
    from bisect import bisect_left
    baselines = defaultdict(lambda: defaultdict(list))
    for p in mature:
        for name in ('views', 'reactions', 'comments'):
            if p[name] is not None:
                baselines[p['channel_id']][name].append(p[name])
    for channel in baselines.values():
        for values in channel.values():
            values.sort()
    performance = []
    for p in mature:
        metrics = {}
        for name in ("views", "reactions", "comments"):
            values = baselines[p['channel_id']][name]
            current = p[name]
            removed = bisect_left(values, current) if current is not None else len(values)
            n = len(values) - (current is not None)
            def at(index):
                return values[index + (index >= removed)]
            med = (at(n // 2) if n % 2 else (at(n // 2 - 1) + at(n // 2)) / 2) if n else None
            ratio = current / med if current is not None and n >= 4 and med and med > 0 else None
            metrics[name] = {"value": current, "baseline_n": n, "baseline_median": med,
                             "ratio": round(ratio, 4) if ratio is not None else None}
        # Метрики хранятся отдельно: отсутствие реакций не превращает комментарии в реакции.
        chosen = next((name for name in ("reactions", "comments") if metrics[name]["ratio"] is not None), None)
        performance.append({"key": p["key"], "channel_id": p["channel_id"], "url": p["url"],
                            "topic_ids": annotations[p["key"]]["topic_ids"], "metrics": metrics,
                            "basis": chosen, "score": metrics[chosen]["ratio"] if chosen else None})
    # Разные метрики не состязаются в одном рейтинге даже на уровне постов.
    basis_order = {"reactions": 0, "comments": 1, None: 2}
    performance.sort(key=lambda r: (basis_order[r["basis"]], -(r["score"] or 0), r["key"]))
    theme_performance = []
    for metric in ("reactions", "comments"):
        for tid, title in topics.items():
            eligible = [r for r in performance if tid in r["topic_ids"] and r["metrics"][metric]["ratio"] is not None]
            by_channel = defaultdict(list)
            for r in eligible:
                by_channel[r["channel_id"]].append(r["metrics"][metric]["ratio"])
            # Равный вес каналам; отдельный итог для каждой метрики.
            if eligible:
                score = statistics.median(statistics.median(xs) for xs in by_channel.values())
                theme_performance.append({"topic_id": tid, "title": title, "metric": metric,
                                          "score": round(score, 4), "posts": len(eligible), "channels": len(by_channel),
                                          "status": "наблюдение, не устойчивый вывод" if len(eligible) < 3 or len(by_channel) < 2
                                          else "предварительный сравнительный сигнал",
                                          "post_keys": [r["key"] for r in eligible]})
    theme_performance.sort(key=lambda r: (basis_order[r["metric"]], -r["score"], r["topic_id"]))
    ideas = [{"key": p["key"], "idea": annotations[p["key"]]["idea"], "evidence": annotations[p["key"]]["evidence"],
              "url": p["url"], "status": "предложение, не факт и не готовый пост"}
             for p in batch["posts"] if annotations[p["key"]]["idea"] is not None]
    for row in ideas:
        presentation = annotations[row['key']].get('idea_presentation')
        if presentation is not None:
            row['idea_presentation'] = dict(presentation)
    warnings = ["Методика 0.1 — предварительная, критерий качества ещё не принят владельцем.",
                "Анализ охватывает только полученные тексты и подписи. Изображения, видео и аудио не анализировались; полнота истории не означает полноту анализа содержания.",
                "Период относится к датам публикаций. Счётчики — на дату наблюдения, не исторические значения на конец периода.",
                "Частота считается по уверенно размеченным публикациям конкурентов; у поста до трёх тем, сумма долей может быть больше 100%.",
                "Кросс-посты разных каналов сохранены; одинаковые тексты не означают независимые идеи.",
                "Отклик сравнивается внутри канала по постам выбранного периода возрастом от 24 часов; различия возраста всё ещё влияют на результат.",
                "Рейтинги реакций и комментариев раздельны: каждый показатель сравнивается с медианой остальных постов того же канала. Просмотры показаны как охват, не отклик.",
                "Для индекса нужны четыре других поста с показателем и положительная медиана; неизвестный показатель не равен нулю."]
    for row in batch["coverage"]:
        if row["ignored_without_text"] is None:
            warnings.append(f"Источник {row['channel_id']}: число публикаций без текста не предоставлено.")
        elif row["ignored_without_text"]:
            warnings.append(f"Источник {row['channel_id']}: не проанализированы {row['ignored_without_text']} публикаций без текста.")
        if row["status"] != "complete" and row["reason"]:
            warnings.append(f"Источник {row['channel_id']}: причина неполноты — {row['reason']}.")
    incomplete = [r["channel_id"] for r in batch["coverage"] if r["status"] != "complete"]
    if incomplete:
        warnings.append("Охват неполный: " + ", ".join(incomplete) + ". Выводы относятся только к полученной части.")
    if len(clear) < len(competitors):
        warnings.append(f"Неуверенно размечены и не включены в частоту/рейтинг: {len(competitors) - len(clear)} постов конкурентов.")
    if not theme_performance:
        warnings.append("Данных для сравнения отклика недостаточно; лучшая тема не определена.")
    return {"format": 1, "version": VERSION, "input_sha256": batch["input_sha256"],
            "annotation_sha256": digest(labels), "profile": batch["profile"], "observed_at": batch["observed_at"],
            "coverage": batch["coverage"], "scope": batch["scope"], "counts": {"posts": len(batch["posts"]), "competitor_posts": len(competitors),
            "classified_competitor_posts": len(clear), "mature_competitor_posts": len(mature)},
            "frequent_topics": frequency, "response_topics": theme_performance, "post_performance": performance,
            "ideas": ideas, "sources": [{"key": p["key"], "url": p["url"], "channel_id": p["channel_id"]}
                                       for p in batch["posts"]], "warnings": warnings}


def render(report):
    """Без внешних ресурсов и исполняемых данных. Пишет только сводку, не сырые посты."""
    e = lambda value: html.escape(str(value), quote=True)
    cfg = report["profile"]
    blocks = ["<!doctype html><html lang='ru'><meta charset='utf-8'>",
              "<meta name='viewport' content='width=device-width,initial-scale=1'>",
              "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">",
              "<title>Штирлиц — учебный отчёт</title><style>body{font:17px/1.55 system-ui;max-width:980px;margin:40px auto;padding:0 22px;color:#202020;background:#faf9f6}h1,h2{line-height:1.2}li{margin:10px 0}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:10px;border-bottom:1px solid #ccc}small{color:#555}a{color:#16488b}aside{padding:16px;background:#fff0d4}code{overflow-wrap:anywhere}</style>",
              "<h1>Штирлиц — локальный отчёт</h1><aside>" + ("Проба на вымышленных данных. " if report.get("demonstration") is True else "Расчёт по предоставленным данным; их происхождение этой страницей не подтверждено. ") + "Методика предварительная и пока не принята владельцем.</aside>",
              f"<p>Владелец: {e(cfg['owner'])}<br>Тематика: {e(cfg['niche'])}<br>Период: {e(cfg['start'])} — {e(cfg['end'])} (конец не включён).<br>Наблюдение: {e(report['observed_at'])}</p>",
              "<h2>О чём говорят чаще</h2><table><tr><th>Тема</th><th>Публикаций</th><th>Каналов</th><th>Разных текстов</th></tr>"]
    for r in report["frequent_topics"]:
        blocks.append(f"<tr><td>{e(r['title'])}</td><td>{r['posts']}</td><td>{r['channels']}</td><td>{r['distinct_texts']}</td></tr>")
    blocks.append("</table><h2>Сравнение отклика по темам</h2><p>Реакции и комментарии — отдельные рейтинги. Индекс 1 — обычный уровень канала; меньше 1 — ниже обычного. Это сигнал, не доказательство причины успеха.</p><ul>")
    for r in report["response_topics"]:
        metric_title = "реакции" if r["metric"] == "reactions" else "комментарии"
        blocks.append(f"<li><strong>{e(r['title'])}</strong> ({metric_title}): {r['score']:g}×; постов {r['posts']}, каналов {r['channels']}. {e(r['status'])}. Основания: {e(', '.join(r['post_keys']))}</li>")
    if not report["response_topics"]:
        blocks.append("<li>Недостаточно данных. Победитель не назначен.</li>")
    blocks.append("</ul><h2>Идеи для собственных постов</h2><ol>")
    for idea in report["ideas"]:
        if idea.get('idea_presentation') is not None:
            presentation = checked_idea_presentation(idea['idea_presentation'])
            blocks.append('<li><strong>' + e(presentation['title']) + '</strong><p>' + e(presentation['angle'])
                          + '</p><p>Вариант подачи: ' + e(presentation['format']) + '</p><small>Исходное направление: '
                          + e(idea['idea']) + '. Основание: «' + e(idea['evidence']) + '». <a href="'
                          + e(idea['url']) + '" rel="noreferrer noopener">Публикация ' + e(idea['key']) + '</a>.</small></li>')
            continue
        blocks.append(f"<li>{e(idea['idea'])}<br><small>Основание: «{e(idea['evidence'])}». <a href='{e(idea['url'])}' rel='noreferrer noopener'>Публикация {e(idea['key'])}</a>. {e(idea['status'])}.</small></li>")
    blocks.append("</ol><h2>Проверяемые показатели</h2><ul>")
    for p in report["post_performance"]:
        parts = []
        for name, title in (("views", "просмотры"), ("reactions", "реакции"), ("comments", "комментарии")):
            metric = p["metrics"][name]
            val = "не получено" if metric["value"] is None else str(metric["value"])
            parts.append(f"{title}: {val}; база {metric['baseline_n']}, медиана {metric['baseline_median']}")
        blocks.append(f"<li><a href='{e(p['url'])}' rel='noreferrer noopener'>{e(p['key'])}</a>: {e('; '.join(parts))}. Индекс: {e(p['score'])}; основание: {e(p['basis'])}.</li>")
    blocks.append("</ul><h2>Ограничения</h2><ul>")
    blocks.extend(f"<li>{e(warning)}</li>" for warning in report["warnings"])
    blocks.append(f"</ul><p><small>Отпечаток входа: <code>{e(report['input_sha256'])}</code></small></p></html>")
    return "\n".join(blocks)


def save_new(path, content):
    """Не перезаписывает результаты и не следует по существующему файлу-ссылке."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(content)


def save_json(path, value):
    save_new(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
