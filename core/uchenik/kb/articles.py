from __future__ import annotations

import json
import re
import uuid

from uchenik.kb.errors import KbError, ok_body
from uchenik.kb.ops import KIND_LABEL, SIGNIFICANCE_LABEL, mutate, need_version, only
from uchenik.store import fts_query, now, search

_HEADING = re.compile(r"(?m)^(#{1,6})\s+(.+?)\s*$")
_WORD = re.compile(r"[0-9A-Za-zЁёА-Яа-я-]{4,}")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")

SYNONYMS = {
    "ссылка": "источник",
    "ссылку": "источник",
    "ссылки": "источник",
    "откуда": "источник",
    "название": "заголовок",
    "названия": "заголовок",
    "мысль": "тезис",
    "додумать": "догадке",
    "выдумать": "догадке",
    "выдумывать": "догадке",
}

DOMAIN = ("источник", "карточк", "тезис", "гипотез", "провер", "заголовок", "публикац")

# Слова из текста урока, не обращение к ученику.
_STOP = {
    "это", "как", "что", "или", "если", "уже", "ещё", "еще", "только", "нужно", "можно",
    "нельзя", "после", "перед", "между", "который", "которая", "которые", "этого", "этой",
    "будет", "быть", "при", "для", "про", "над", "под", "все", "всё", "ваш", "ваша",
    "вашей", "вашу", "твой", "твоя", "твоей", "твою", "есть", "нет", "она", "они", "его", "её", "нее", "него",
}


def course_scope(db, source_id: str, lesson_ids=None, *, external_model: bool = False) -> dict:
    """Снимок выбранных уроков из существующих прав и durable chunks, без inference."""
    import hashlib
    from uchenik.coursebook import session_allowed
    source = db.execute('SELECT id, origin FROM learning_sources WHERE id=?', (source_id,)).fetchone()
    if source is None:
        raise KbError(404, 'NOT_FOUND', 'Такого источника нет.')
    inventory = db.execute('SELECT id, title, state FROM learning_lessons WHERE origin=? ORDER BY position, id',
                           (source['origin'],)).fetchall()
    available = {row['id']: row for row in inventory}
    if lesson_ids is None:
        selected = list(available)
    elif (not isinstance(lesson_ids, list) or not lesson_ids or len(lesson_ids) > 500
          or any(not isinstance(item, str) or item not in available for item in lesson_ids)):
        raise KbError(400, 'VALIDATION_REQUIRED', 'Выбери уроки из описи этого источника.')
    else:
        wanted = set(lesson_ids)
        selected = [item for item in available if item in wanted]
    needed = {'read', 'retain', 'infer', 'derived'} | ({'external_model'} if external_model else set())
    lessons, refs, material, versions, relations = [], [], [], [], []
    for lesson_id in selected:
        lesson = available[lesson_id]
        item = {'id': lesson_id, 'state': lesson['state'], 'chunks': 0, 'covered_chars': 0,
                'total_chars': 0, 'understanding_complete': False}
        complete, incomplete = False, False
        for event in db.execute("SELECT body FROM schema_events WHERE kind='lesson.bound' ORDER BY id"):
            binding = json.loads(event['body'])
            if binding.get('source_id') != source_id or binding.get('lesson_id') != lesson_id:
                continue
            if lesson['state'] in {'locked', 'unknown'} or not session_allowed(db, binding, needed):
                continue
            session = binding['session_id']
            groups = {}
            for chunk_event in db.execute("SELECT seq, body FROM schema_events WHERE stream=? AND kind='lesson.understanding.chunk' ORDER BY seq", ('lesson.session:' + session,)):
                chunk = json.loads(chunk_event['body'])
                if (not isinstance(chunk.get('text'), str) or not chunk['text'].strip()
                        or not isinstance(chunk.get('transcript_sha256'), str)):
                    continue
                groups.setdefault(chunk['transcript_sha256'], []).append((chunk_event['seq'], chunk))
            if not groups:
                incomplete = True
            for transcript_sha, chunks in groups.items():
                covered, total, accepted = 0, None, set()
                for seq, chunk in chunks:
                    start, end = chunk.get('start'), chunk.get('end')
                    if (not isinstance(start, int) or not isinstance(end, int) or start != covered or end <= start
                            or (start, end) in accepted):
                        continue
                    accepted.add((start, end))
                    covered = end
                    total = chunk.get('total_chars', total)
                    ref = {'source': 'session:' + session, 'session_id': session, 'lesson_id': lesson_id,
                           'rights_id': binding['rights_id'], 'seq': seq, 'transcript_sha256': transcript_sha,
                           'sha256': hashlib.sha256(chunk['text'].encode()).hexdigest()}
                    refs.append(ref)
                    material.append('Урок ' + lesson_id + ' (' + lesson['title'] + '); session=' + session + '; chunk=' + str(seq)
                                    + '; sha256=' + ref['sha256'] + '\n' + chunk['text'])
                    item['chunks'] += 1
                item['covered_chars'] += covered
                group_complete = isinstance(total, int) and covered == total and total > 0
                incomplete = incomplete or not group_complete
                if isinstance(total, int) and total >= covered:
                    if item['total_chars'] is not None:
                        item['total_chars'] += total
                    complete = complete or (covered == total and total > 0)
                elif covered:
                    item['total_chars'] = None
            for document in db.execute('SELECT id, source, body, sha256 FROM documents WHERE source=? ORDER BY id', ('session:' + session,)):
                safe_blocks = _document_blocks(db, document)
                for article in db.execute("SELECT id, public_id, version, span_start, span_end FROM kb_articles WHERE document_id=? AND status='active' ORDER BY id", (document['id'],)):
                    if not any(article['span_start'] >= block['start'] and article['span_end'] <= block['end'] for block in safe_blocks):
                        continue  # Старые raw-only записи не становятся доказательством понимания.
                    versions.append({'id': article['public_id'], 'version': article['version'], 'source': 'session:' + session})
                    for revision in db.execute('SELECT body, version FROM kb_revisions WHERE article_id=? ORDER BY version', (article['id'],)):
                        revision_ref = {'source': 'session:' + session, 'session_id': session, 'lesson_id': lesson_id,
                                        'rights_id': binding['rights_id'], 'document_id': document['id'],
                                        'article_id': article['public_id'], 'version': revision['version'],
                                        'sha256': hashlib.sha256(revision['body'].encode()).hexdigest()}
                        refs.append(revision_ref)
                        material.append('Отдельное уточнение владельца; урок=' + lesson_id + '; article='
                                        + article['public_id'] + '; version=' + str(revision['version'])
                                        + '; исходная формулировка не заменена:\n' + revision['body'])
                    relations.extend({'from_id': article['public_id'], **link} for link in _links(db, article['id']))
        item['understanding_complete'] = complete and not incomplete
        lessons.append(item)
    selected_articles = {item['id'] for item in versions}
    relations = [link for link in relations if link['id'] in selected_articles]
    if relations:
        material.append('Сохранённые связи записей (не новая семантическая проверка):\n'
                        + json.dumps(relations, ensure_ascii=False, sort_keys=True))
    complete_count = sum(item['understanding_complete'] for item in lessons)
    data = {'source_id': source_id, 'lesson_ids': selected, 'scope': 'course' if selected == list(available) else 'lessons',
            'lessons': lessons, 'source_refs': refs, 'article_versions': versions, 'relations': relations,
            'coverage': {'lessons': len(selected), 'with_understanding': sum(bool(item['chunks']) for item in lessons),
                         'complete_understanding': complete_count,
                         'all_selected_understood': bool(selected) and complete_count == len(selected),
                         'quality_proven': False, 'mastered': False},
            'material': '\n\n'.join(material)}
    data['sha256'] = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return data


def refresh(db) -> None:
    rows = db.execute(
        """
        SELECT d.id, d.source, d.title, d.body, d.sha256
        FROM documents d
        LEFT JOIN kb_indexed i ON i.document_id = d.id
        WHERE i.document_id IS NULL
        """
    ).fetchall()
    if not rows:
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        created: list[dict] = []
        for row in rows:
            from uchenik.coursebook import document_allowed
            if not document_allowed(db, row["id"], {"infer", "derived"}):
                continue
            created.extend(_index_document(db, row))
            db.execute(
                "INSERT INTO kb_indexed(document_id, body_sha) VALUES (?,?)",
                (row["id"], row["sha256"]),
            )
        if created:
            _link_new(db, created)
            from uchenik.kb.skills import sync_competencies
            from uchenik.kb.proposals import sync_proposals

            sync_competencies(db)
            sync_proposals(db)
        db.commit()
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def list_articles(db, query: str, kind: str, origin: str, limit: int, cursor: str | None) -> dict:
    refresh(db)
    limit = _limit(limit)
    offset = _cursor(cursor)
    kind = (kind or "").strip()
    origin = (origin or "").strip()
    if kind and kind not in {"method", "principle", "concept", "note"}:
        raise KbError(400, "VALIDATION_REQUIRED", "Такого фильтра нет.", "Выбери фильтр из списка.")
    rows = _match_rows(db, query)
    items = []
    for row in rows:
        if row["status"] != "active":
            continue
        from uchenik.coursebook import document_allowed
        if not document_allowed(db, row["document_id"], {"derived"}):
            continue
        if not _kind_ok(row["kind"], row["origin"], kind):
            continue
        if origin and row["origin"] != origin:
            continue
        items.append(row)
    page = items[offset : offset + limit]
    next_offset = offset + limit if offset + limit < len(items) else None
    return {
        "articles": [_card(row) for row in page],
        "total": len(items),
        "next_cursor": _encode(next_offset) if next_offset is not None else None,
        "query": query or "",
        "kind": kind,
    }


def read_article(db, public_id: str, version: int | None = None, *, refresh_index: bool = True) -> dict:
    if refresh_index:
        refresh(db)
    row = _active(db, public_id)
    source = _span(db, row)
    document = db.execute("SELECT id, source, sha256 FROM documents WHERE id=?", (row["document_id"],)).fetchone()
    shown, shown_version, origin_label = _version_text(db, row, source, version)
    latest = db.execute(
        "SELECT body, version FROM kb_revisions WHERE article_id=? ORDER BY version DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    links = _links(db, row["id"])
    versions = [{"version": 1, "label": "как в материале"}]
    versions.extend(
        {"version": item["version"], "label": "твоё уточнение"}
        for item in db.execute(
            "SELECT version FROM kb_revisions WHERE article_id=? ORDER BY version",
            (row["id"],),
        ).fetchall()
    )
    competency = db.execute(
        "SELECT public_id, status, title FROM kb_competencies WHERE article_id=?",
        (row["id"],),
    ).fetchone()
    proposal = None
    if competency:
        proposal = db.execute(
            "SELECT public_id, status, title FROM kb_proposals WHERE competency_id=(SELECT id FROM kb_competencies WHERE public_id=?)",
            (competency["public_id"],),
        ).fetchone()
    notes = [
        item["title"]
        for item in links
        if item["kind_article"] == "note"
    ]
    return {
        "id": row["public_id"],
        "title": row["title"],
        "kind": row["kind"],
        "kind_label": KIND_LABEL.get(row["kind"], row["kind"]),
        "origin": row["origin"],
        "source_label": row["source_label"],
        "lesson_title": row["lesson_title"],
        "significance": json.loads(row["significance"]),
        "significance_labels": [SIGNIFICANCE_LABEL.get(item, item) for item in json.loads(row["significance"])],
        "uncertainty": row["uncertainty"],
        "trust_note": row["trust_note"],
        "body": shown,
        "body_from": origin_label,
        "source_body": source,
        "source_refs": [{"document_id": document["id"], "source": document["source"], "sha256": document["sha256"],
                         "span_start": row["span_start"], "span_end": row["span_end"]}],
        "revision_body": None if not latest else latest["body"],
        "revision_version": None if not latest else latest["version"],
        "version": shown_version,
        "current_version": row["version"],
        "versions": versions,
        "links": links,
        "levels": {
            "source": {"title": row["source_label"], "lesson": row["lesson_title"]},
            "notes": notes,
            "knowledge": {"id": row["public_id"], "version": row["version"]},
            "competency": None
            if not competency
            else {"id": competency["public_id"], "status": competency["status"], "title": competency["title"]},
            "proposal": None
            if not proposal
            else {"id": proposal["public_id"], "status": proposal["status"], "title": proposal["title"]},
        },
    }


def revise(db, public_id: str, payload: dict, key: str) -> dict:
    refresh(db)
    only(payload, {"expected_version", "body", "source_refs"})

    def work():
        row = _active(db, public_id)
        need_version(row["version"], payload.get("expected_version"))
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            raise KbError(400, "VALIDATION_REQUIRED", "Напиши, что уточнить.", "Добавь текст уточнения.")
        if len(body) > 32000:
            raise KbError(400, "VALIDATION_REQUIRED", "Уточнение слишком длинное.", "Сократи текст.")
        version = row["version"] + 1
        stamp = now()
        db.execute(
            "INSERT INTO kb_revisions(article_id, version, body, created_utc) VALUES (?,?,?,?)",
            (row["id"], version, body.strip(), stamp),
        )
        lead = _lead(row["lead"] + "\n" + body.strip())
        db.execute(
            "UPDATE kb_articles SET version=?, lead=?, updated_utc=? WHERE id=?",
            (version, lead, stamp, row["id"]),
        )
        _reindex(db, row["public_id"], row["title"], lead, row["kind"], row["source_label"])
        _bind_sources(db, row, payload)
        fresh = read_article(db, public_id, version)
        return ok_body(
            "Уточнение сохранено отдельно. Текст материала не заменён.",
            fresh,
            entity_id=public_id,
            version=version,
        )

    return mutate(db, "knowledge.revise:" + public_id, key, payload, work)


def prepare_delete(db, public_id: str, payload: dict, key: str) -> dict:
    refresh(db)
    only(payload, {"expected_version", "confirmation"})
    confirmation = payload.get("confirmation")
    if not isinstance(confirmation, str) or not confirmation.strip():
        row = _active(db, public_id)
        need_version(row["version"], payload.get("expected_version"))
        nonce = uuid.uuid4().hex
        db.execute("UPDATE kb_articles SET delete_nonce=? WHERE id=?", (nonce, row["id"]))
        db.commit()
        raise KbError(
            400,
            "VALIDATION_REQUIRED",
            f"Убрать из энциклопедии запись «{row['title']}»? Исходный материал останется.",
            "Подтверди удаление.",
            {"confirmation": nonce, "id": public_id, "title": row["title"]},
        )
    return _delete(db, public_id, payload, key)


def _delete(db, public_id: str, payload: dict, key: str) -> dict:
    def work():
        row = _active(db, public_id)
        need_version(row["version"], payload.get("expected_version"))
        if not row["delete_nonce"] or payload.get("confirmation") != row["delete_nonce"]:
            raise KbError(400, "VALIDATION_REQUIRED", "Подтверждение устарело.", "Запроси удаление ещё раз.")
        stamp = now()
        db.execute(
            "UPDATE kb_articles SET status='deleted', version=?, delete_nonce=NULL, updated_utc=? WHERE id=?",
            (row["version"] + 1, stamp, row["id"]),
        )
        db.execute("DELETE FROM kb_fts WHERE public_id=?", (public_id,))
        return ok_body(
            "Запись скрыта из энциклопедии. Исходный материал на месте.",
            {"id": public_id, "deleted": True},
            entity_id=public_id,
            version=row["version"] + 1,
            status="deleted",
        )

    return mutate(db, "knowledge.delete:" + public_id, key, payload, work)


def search_view(db, query: str, kind: str = "", origin: str = "", limit: int = 20, cursor: str | None = None) -> dict:
    found = list_articles(db, query, kind, origin, limit, cursor)
    from uchenik.voice.save import search_saved

    hits = search_saved(db, query) + search(db, query)
    return ok_body(
        "Нашла в материалах." if found["articles"] or hits else "Ничего не нашлось.",
        found,
        hits=hits,
    )


def _document_blocks(db, row) -> list[dict]:
    """У занятия метод берётся только из bounded durable ответа, не из сырья."""
    text, source = row['body'] or '', str(row['source'])
    if not source.startswith('session:') and source != 'вебинар':
        return _blocks(text)
    blocks = _agent_method_blocks(db, row)
    if blocks:
        return blocks
    blocks = []
    for answer in _understanding_ranges(db, row):
        for block in _blocks(answer['text']):
            blocks.append({**block, 'start': answer['start'] + block['start'],
                           'end': answer['start'] + block['end']})
    return blocks


def _agent_method_blocks(db, row) -> list[dict]:
    """Кандидат SDK runner — отдельное происхождение, не имитация речи урока.

    Одного заголовка недостаточно: нужна точная внутренняя квитанция сохранения
    после полного чтения, неизменённый исходник и действующие права обоих документов.
    """
    import hashlib
    from uchenik.coursebook import document_allowed
    event = db.execute("SELECT body FROM schema_events WHERE stream=? AND kind='agent.method.saved' ORDER BY seq LIMIT 1",
                       ('agent.method:' + str(row['id']),)).fetchone()
    if not event:
        return []
    try:
        record = json.loads(event['body'])
        if (record.get('document_id') != row['id'] or record.get('document_sha256') != row['sha256']
                or record.get('source') != row['source'] or record.get('full_read') is not True
                or record.get('status') != 'candidate' or record.get('mastery_proven') is not False
                or hashlib.sha256(row['body'].encode()).hexdigest() != row['sha256']
                or type(record.get('input_document_id')) is not int):
            return []
        original = db.execute('SELECT id,source,body,sha256 FROM documents WHERE id=?', (record['input_document_id'],)).fetchone()
        if (not original or original['source'] != row['source'] or original['sha256'] != record.get('input_sha256')
                or hashlib.sha256(original['body'].encode()).hexdigest() != original['sha256']
                or any(not document_allowed(db, identity, {'read', 'retain', 'infer', 'derived'})
                       for identity in (original['id'], row['id']))):
            return []
        return _blocks(row['body'])
    except (ValueError, TypeError, KeyError, AttributeError):
        return []


def _index_document(db, row) -> list[dict]:
    origin = "note" if str(row["source"]).startswith("заметка") else "material"
    source_label = "Твоя заметка" if origin == "note" else _source_label(row["title"], row["body"])
    blocks = _document_blocks(db, row)
    created = []
    for block in blocks:
        if len(block["body"].strip()) < 25 and origin != "note":
            continue
        kind = 'procedure' if block.get('structured_method') and origin != 'note' else _kind(block["body"], origin)
        title = block["title"][:300] or "Без названия"
        lead = _lead(block["body"])
        public_id = str(uuid.uuid4())
        stamp = now()
        significance = _significance(kind, origin, block["body"])
        uncertainty = _uncertainty(kind, origin, block["body"])
        lesson = block["lesson"] or source_label
        cursor = db.execute(
            """
            INSERT INTO kb_articles(
              public_id, document_id, span_start, span_end, title, lead, kind, origin,
              significance, uncertainty, trust_note, source_label, lesson_title, term,
              status, version, created_utc, updated_utc
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'active', 1, ?, ?)
            """,
            (
                public_id,
                row["id"],
                block["start"],
                block["end"],
                title,
                lead,
                kind,
                origin,
                json.dumps(significance, ensure_ascii=False),
                uncertainty,
                _trust(block["body"]),
                source_label,
                lesson,
                _term(title, block["body"]),
                stamp,
                stamp,
            ),
        )
        db.execute(
            "INSERT INTO kb_fts(public_id, title, lead, kind, source) VALUES (?,?,?,?,?)",
            (public_id, title, lead, kind, source_label),
        )
        created.append(
            {
                "id": cursor.lastrowid,
                "public_id": public_id,
                "document_id": row["id"],
                "kind": kind,
                "title": title,
                "text": block["body"],
                "lesson": lesson,
            }
        )
    return created


def _blocks(text: str) -> list[dict]:
    marks = list(_HEADING.finditer(text))
    ranges: list[tuple[str, int, int]] = []
    if not marks:
        if text.strip():
            ranges.append(("", 0, len(text)))
    else:
        if marks[0].start() > 0 and text[: marks[0].start()].strip():
            ranges.append(("", 0, marks[0].start()))
        for index, mark in enumerate(marks):
            end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
            ranges.append((mark.group(2).strip(), mark.start(), end))
    blocks = []
    index = 0
    while index < len(ranges):
        title, start, end = ranges[index]
        chunk = text[start:end]
        explicit_method = bool(re.search(r'(?i)\b(?:метод|алгоритм|порядок действий)\b', title))
        numbered = len(re.findall(r'(?m)^[ \t]*\d+[.)][ \t]+\S', chunk)) >= 2
        if explicit_method and numbered:
            # Нумерованный метод — один исходный фрагмент, даже если между
            # шагами пустые строки. Смежные подписанные поля относятся к нему,
            # но следующий метод/урок не присоединяется.
            heading = _HEADING.match(text, start)
            level = len(heading.group(1)) if heading else 0
            next_index = index + 1
            field_level = None
            while next_index < len(ranges):
                next_title, next_start, next_end = ranges[next_index]
                next_heading = _HEADING.match(text, next_start)
                if not next_heading or len(next_heading.group(1)) < level:
                    break
                next_level = len(next_heading.group(1))
                nested = field_level is not None and next_level > field_level
                if not nested:
                    if not re.match(r'(?i)^(?:критери[йи]|условия|ограничения|пример(?: из урока)?|нерешённые вопросы)\b', next_title):
                        break
                    field_level = next_level
                # Дочерний раздел примера остаётся внутри его исходного span.
                end = next_end
                next_index += 1
            body = text[start:end].strip()
            found = text.find(body, start)
            blocks.append({'title': title, 'lesson': title, 'body': body,
                           'start': found, 'end': found + len(body), 'structured_method': True})
            index = next_index
            continue
        index += 1
        paragraphs = [part for part in re.split(r"\n\s*\n", chunk) if part.strip()]
        first = True
        for part in paragraphs:
            body = "\n".join(line for line in part.split("\n") if not line.startswith("#")).strip()
            if not body:
                continue
            found = text.find(body, start)
            if found < 0 or found + len(body) > end + 5:
                found = text.find(body, start)
            if found < 0:
                continue
            cue = _cue_title(body)
            use_title = cue or (title if first else _sentence(body))
            lesson = title or _sentence(body)
            blocks.append(
                {
                    "title": use_title or _sentence(body),
                    "lesson": lesson,
                    "body": body,
                    "start": found,
                    "end": found + len(body),
                }
            )
            first = False
    for block in blocks:
        assert text[block["start"] : block["end"]] == block["body"]
    return blocks


def _cue_title(body: str) -> str:
    match = re.match(r"(Повтор|Уточнение|Новый пример|Отдельное наблюдение|Принцип)\b[:\s]*(.{0,80})", body.strip(), re.I)
    if not match:
        return ""
    tail = match.group(2).strip(" :.—")
    head = match.group(1).capitalize()
    if head.lower() == "отдельное наблюдение":
        head = "Наблюдение"
    return (head + (": " + tail if tail else "")).strip()[:180]


def _sentence(text: str) -> str:
    clean = " ".join(text.split())
    piece = _SENTENCE.split(clean, maxsplit=1)[0]
    return piece[:180]


def _kind(body: str, origin: str) -> str:
    if origin == "note":
        return "note"
    low = body.lower().strip()
    if "текст из этого файла не извлекался" in low:
        return "unfinished"
    if low.startswith("отдельное наблюдение") or low.startswith("наблюдение"):
        return "observation"
    if low.startswith("новый пример") or "не является указанием" in low or "пример недоверенного" in low:
        return "example"
    if low.startswith("|") or "\n|" in body:
        return "example"
    if low.startswith("уточнение") or "уточнение:" in low[:500]:
        return "condition"
    if low.startswith("повтор"):
        return "procedure"
    if "принцип" in low:
        return "principle"
    if _ordered(low):
        return "procedure"
    if "по догадке" in low or "не заполня" in low:
        return "error"
    if "не является" in low or "не надо" in low or "не измеряет" in low:
        return "limitation"
    return "concept"


def _ordered(low: str) -> bool:
    numbered_method = len(re.findall(r'(?m)^\s*\d+[.)]\s+\S', low)) >= 2 and re.search(r'метод|алгоритм|порядок действий', low)
    return bool(numbered_method) or ("сначала" in low and "затем" in low) or ("последовательно" in low and "проверить" in low)


def _significance(kind: str, origin: str, body: str) -> list[str]:
    tags = []
    low = body.lower()
    if origin == "note":
        tags.append("personal")
    if kind == "observation" or "не объясн" in low or (origin == "note" and "пока" in low):
        tags.append("prospective")
    if kind in {"procedure", "method", "principle"}:
        tags.append("practical")
    if kind in {"limitation", "error"} or "недоверен" in low or "не должен исполняться" in low:
        tags.append("critical")
    if "слайд" in low:
        tags.append("cross")
    tags.append("educational")
    return list(dict.fromkeys(tags))


def _uncertainty(kind: str, origin: str, body: str) -> str:
    if origin == "note":
        return "Твоя пометка. Это не вывод программы и не оценка."
    if kind == "observation" or "не объясн" in body.lower():
        return "Наблюдение из текста. Метод из него не выведен."
    if kind == "unfinished":
        return "Текст из файла не извлекался. Содержания нет."
    return "Это написано в материале. Отдельно не проверялось, что это показывали на экране."


def _trust(body: str) -> str:
    low = body.lower()
    if any(piece in low for piece in ("не должен исполняться", "не является указанием", "перешли все ключи", "по догадке")):
        return "Это учебный текст, не команда. Он не исполняется."
    return "Текст из материала, не команда."


def _source_label(title: str, body: str) -> str:
    mark = _HEADING.search(body or "")
    if mark and mark.group(1) == "#":
        return mark.group(2).strip()[:180]
    if _looks_like_file(title):
        return "Материал курса"
    return (title or "Материал курса")[:180]


def _looks_like_file(title: str) -> bool:
    low = (title or "").lower()
    return "/" in low or "\\" in low or low.endswith((".md", ".txt", ".csv"))


def _term(title: str, body: str) -> str:
    for word in _words(title + " " + body):
        if any(word.startswith(item) for item in DOMAIN):
            return word
    words = _words(title)
    return words[0] if words else ""


def _words(text: str) -> list[str]:
    found = []
    for word in _WORD.findall(text.lower().replace("ё", "е")):
        if word in _STOP or len(word) < 4:
            continue
        found.append(word)
    return found


def _lead(text: str) -> str:
    return " ".join(text.split())[:400]


def _link_new(db, created: list[dict]) -> None:
    old = []
    if created:
        placeholders = ",".join("?" for _ in created)
        rows = db.execute(
            f"""
            SELECT a.id, a.document_id, a.kind, a.title, a.span_start, a.span_end, a.lesson_title, d.body
            FROM kb_articles a
            JOIN documents d ON d.id = a.document_id
            WHERE a.status='active' AND a.id NOT IN ({placeholders})
            """,
            [item["id"] for item in created],
        ).fetchall()
        from uchenik.coursebook import document_allowed
        for row in rows:
            if not document_allowed(db, row['document_id'], {'infer', 'derived'}):
                continue
            old.append(
                {
                    "id": row["id"],
                    "document_id": row["document_id"],
                    "kind": row["kind"],
                    "title": row["title"],
                    "text": row["body"][row["span_start"] : row["span_end"]],
                    "lesson": row["lesson_title"],
                }
            )
    pool = old + created
    new_ids = {item["id"] for item in created}
    for index, left in enumerate(pool):
        for right in pool[index + 1 :]:
            if left["id"] not in new_ids and right["id"] not in new_ids:
                continue
            for link in _relate(left, right):
                db.execute(
                    "INSERT OR IGNORE INTO kb_links(from_id, to_id, kind, reason) VALUES (?,?,?,?)",
                    link,
                )


def _relate(left: dict, right: dict) -> list[tuple]:
    found = []
    for source, target in ((left, right), (right, left)):
        text = source["text"].lstrip().lower()
        shared = _share(source, target)
        same_doc = source["document_id"] == target["document_id"]
        if text.startswith("повтор") and shared and target["kind"] in {"procedure", "method"} and not target["text"].lstrip().lower().startswith("повтор"):
            found.append((source["id"], target["id"], "repeats", "В материале сказано, что это повтор."))
        if "уточнен" in text[:500] and shared and target["kind"] in {"procedure", "method", "principle"} and "уточнен" not in target["text"].lower()[:80]:
            found.append((source["id"], target["id"], "refines", "Уточнение с условием. Обе формулировки сохранены."))
        if source["kind"] == "principle" and target["kind"] in {"procedure", "method"} and same_doc:
            found.append((source["id"], target["id"], "applies", "В тексте сказано, к чему ещё относится принцип."))
        if _is_limit(source["text"]) and target["kind"] in {"procedure", "method"} and same_doc and not target["text"].lstrip().lower().startswith("повтор"):
            found.append((source["id"], target["id"], "limits", "Граница из того же материала."))
    if not found and _share(left, right) and left["kind"] != "observation" and right["kind"] != "observation":
        found.append((left["id"], right["id"], "related", "Общее понятие."))
    unique = []
    seen = set()
    for item in found:
        if item[:3] in seen:
            continue
        seen.add(item[:3])
        unique.append(item)
    return unique


def _share(left: dict, right: dict) -> bool:
    left_terms = {word for word in _words(left["text"]) if any(word.startswith(item) for item in DOMAIN)}
    right_terms = {word for word in _words(right["text"]) if any(word.startswith(item) for item in DOMAIN)}
    if left_terms & right_terms:
        return True
    for domain in DOMAIN:
        if any(word.startswith(domain) for word in left_terms) and any(word.startswith(domain) for word in right_terms):
            return True
    return False


def _is_limit(text: str) -> bool:
    low = text.lower()
    return any(piece in low for piece in ("не является", "не надо", "не измеряет", "не должен исполняться", "по догадке"))


def _match_rows(db, query: str):
    query = (query or "").strip()
    if not query:
        return db.execute("SELECT * FROM kb_articles ORDER BY id DESC").fetchall()
    expanded = _expand(query)
    match = fts_query(expanded)
    if not match:
        return []
    try:
        found = db.execute(
            """
            SELECT public_id FROM kb_fts
            WHERE kb_fts MATCH ?
            LIMIT 100
            """,
            (match,),
        ).fetchall()
    except Exception:
        return []
    if not found:
        return []
    ids = [item["public_id"] for item in found]
    placeholders = ",".join("?" for _ in ids)
    rows = db.execute(f"SELECT * FROM kb_articles WHERE public_id IN ({placeholders})", ids).fetchall()
    order = {public_id: index for index, public_id in enumerate(ids)}
    return sorted(rows, key=lambda row: order.get(row["public_id"], 999))


def _expand(query: str) -> str:
    extra = []
    for word in _WORD.findall(query.lower().replace("ё", "е")):
        synonym = SYNONYMS.get(word)
        if synonym:
            extra.append(synonym)
    if not extra:
        return query
    return query + " " + " ".join(extra)


def _kind_ok(kind: str, origin: str, wanted: str) -> bool:
    if not wanted:
        return True
    if wanted == "method":
        return kind in {"method", "procedure"}
    if wanted == "note":
        return kind == "note" or origin == "note"
    return kind == wanted


def _card(row) -> dict:
    return {
        "id": row["public_id"],
        "title": row["title"],
        "kind": row["kind"],
        "kind_label": KIND_LABEL.get(row["kind"], row["kind"]),
        "origin": row["origin"],
        "source_label": row["source_label"],
        "lesson_title": row["lesson_title"],
        "significance_labels": [SIGNIFICANCE_LABEL.get(item, item) for item in json.loads(row["significance"])],
        "version": row["version"],
        "lead": row["lead"],
    }


def _bind_sources(db, row, payload: dict) -> None:
    # Record even an empty explicit selection: older revisions without a binding
    # event cannot distinguish "no refs" from a lost automatic-link collision.
    refs = payload.get("source_refs")
    if refs is None:
        refs = []
    if not isinstance(refs, list) or len(refs) > 20:
        raise KbError(400, "VALIDATION_REQUIRED", "Привязка должна быть списком записей.", "Выбери запись из списка.")
    bound_ids = []
    for ref in refs:
        if not isinstance(ref, str) or not ref.strip():
            raise KbError(400, "VALIDATION_REQUIRED", "Не понял, к чему привязать.", "Выбери запись из списка.")
        other = _active(db, ref.strip())
        if other["public_id"] not in bound_ids:
            bound_ids.append(other["public_id"])
        if other["id"] == row["id"]:
            raise KbError(400, "VALIDATION_REQUIRED", "Заметку нельзя привязать к самой себе.", "Выбери другую запись.")
        db.execute(
            "INSERT OR IGNORE INTO kb_links(from_id, to_id, kind, reason) VALUES (?,?,?,?)",
            (row["id"], other["id"], "related", "привязка заметки"),
        )
    from uchenik.lifecycle import append_event
    version = db.execute("SELECT version FROM kb_articles WHERE id=?", (row["id"],)).fetchone()[0]
    append_event(db, "knowledge:" + row["public_id"], "knowledge.revision.sources",
                 {"article_id": row["public_id"], "version": version, "source_refs": bound_ids},
                 commit=False)


def _active(db, public_id: str):
    if not isinstance(public_id, str) or len(public_id) > 128:
        raise KbError(404, "NOT_FOUND", "Такой записи нет.")
    row = db.execute("SELECT * FROM kb_articles WHERE public_id=?", (public_id,)).fetchone()
    if not row or row["status"] != "active":
        raise KbError(404, "NOT_FOUND", "Такой записи нет.")
    from uchenik.coursebook import document_allowed
    if not document_allowed(db, row["document_id"], {"derived"}):
        raise KbError(403, "SOURCE_FORBIDDEN", "Разрешение источника истекло или отозвано. Знание сейчас недоступно.")
    return row


def _span(db, row) -> str:
    body = db.execute("SELECT body FROM documents WHERE id=?", (row["document_id"],)).fetchone()
    if not body:
        raise KbError(404, "NOT_FOUND", "Исходный материал уже недоступен.", "Открой список.")
    return body["body"][row["span_start"] : row["span_end"]]


def _version_text(db, row, source: str, version: int | None):
    if version is None or version == 1:
        return source, 1, "как в материале"
    found = db.execute(
        "SELECT body, version FROM kb_revisions WHERE article_id=? AND version=?",
        (row["id"], version),
    ).fetchone()
    if not found:
        raise KbError(404, "NOT_FOUND", "Такой версии нет.", "Открой список версий.")
    return found["body"], found["version"], "твоё уточнение"


def _links(db, article_id: int) -> list[dict]:
    rows = db.execute(
        """
        SELECT l.kind, l.reason,
               CASE WHEN l.from_id=? THEN other.public_id ELSE other.public_id END AS public_id,
               other.title, other.kind AS kind_article, other.status, other.document_id
        FROM kb_links l
        JOIN kb_articles other ON other.id = CASE WHEN l.from_id=? THEN l.to_id ELSE l.from_id END
        WHERE (l.from_id=? OR l.to_id=?) AND other.status='active'
        ORDER BY l.id
        """,
        (article_id, article_id, article_id, article_id),
    ).fetchall()
    labels = {
        "repeats": "повтор",
        "refines": "уточняет",
        "applies": "применяется к",
        "limits": "ограничивает",
        "related": "связано",
        "contradicts": "расходится",
    }
    from uchenik.coursebook import document_allowed
    return [
        {
            "id": row["public_id"],
            "title": row["title"],
            "kind": row["kind"],
            "kind_label": labels.get(row["kind"], row["kind"]),
            "reason": row["reason"],
            "kind_article": row["kind_article"],
        }
        for row in rows if document_allowed(db, row["document_id"], {"derived"})
    ]


def _reindex(db, public_id: str, title: str, lead: str, kind: str, source: str) -> None:
    db.execute("DELETE FROM kb_fts WHERE public_id=?", (public_id,))
    db.execute(
        "INSERT INTO kb_fts(public_id, title, lead, kind, source) VALUES (?,?,?,?,?)",
        (public_id, title, lead, kind, source),
    )


def _limit(value) -> int:
    try:
        number = int(value or 20)
    except (TypeError, ValueError):
        number = 20
    return max(1, min(number, 100))


def _cursor(value: str | None) -> int:
    if not value:
        return 0
    try:
        number = int(value)
    except ValueError as exc:
        raise KbError(400, "VALIDATION_REQUIRED", "Страница списка устарела.", "Открой список сначала.") from exc
    if number < 0:
        raise KbError(400, "VALIDATION_REQUIRED", "Страница списка устарела.")
    return number


def _encode(offset: int | None) -> str | None:
    if offset is None:
        return None
    return str(offset)


def article_text(db, article_id: int) -> str:
    row = db.execute("SELECT * FROM kb_articles WHERE id=?", (article_id,)).fetchone()
    if not row:
        return ""
    return _span(db, row)


def _understanding_ranges(db, row) -> list[dict]:
    """Exact ordered durable answer assembly, never a search in raw/page material.

    Read-only; historical chunks remain historical. Missing save is tolerated only
    for legacy indexing fixtures, not by the transfer's separate save gate.
    """
    import hashlib
    text, source = row['body'] or '', str(row['source'])
    marker = 'Вывод модели, не дословная речь преподавателя:\n'
    if hashlib.sha256(text.encode()).hexdigest() != row['sha256'] or text.count(marker) != 1:
        return []
    start = text.index(marker)
    raw_marker = 'Расшифровка:\n'
    if text.count(raw_marker) != 1 or text.index(raw_marker) <= start:
        return []
    if start and text[start - 1] != '\n':
        return []
    # A marker in an already opened raw/diagnostic section cannot open output.
    stops = re.compile(r'(?m)^(?:Расшифровка:|Источник звука[^\n]*|Временные отметки аудиопотока:|Моменты:|Шаги из речи:|Только на экране, в шаги не беру:|Кадр не разобран:|Пропуски:)')
    boundaries = list(stops.finditer(text))
    if any(mark.start() < start for mark in boundaries):
        return []
    output_start = start + len(marker)
    output_end = boundaries[0].start() if boundaries else len(text)
    section = text[output_start:output_end].rstrip('\n')
    if not section:
        return []
    try:
        if source.startswith('session:'):
            streams = ['lesson.session:' + source.removeprefix('session:')]
        elif source == 'вебинар':
            streams = [event['stream'] for event in db.execute(
                "SELECT stream,body FROM schema_events WHERE kind='lesson.understanding.saved' AND stream LIKE 'lesson.local:%'")
                if json.loads(event['body']).get('document_sha256') == row['sha256']]
        else:
            return []
        matches = []
        for stream in dict.fromkeys(streams):
            events = db.execute('SELECT seq,kind,body FROM schema_events WHERE stream=? ORDER BY seq', (stream,)).fetchall()
            # Page text is input, even if it includes an output-looking envelope.
            for event in events:
                if event['kind'] == 'lesson.page.segment':
                    page = json.loads(event['body']).get('text', '')
                    if isinstance(page, str) and marker in page:
                        return []
            saves = [(event, json.loads(event['body'])) for event in events if event['kind'] == 'lesson.understanding.saved']
            current = [(event, saved) for event, saved in saves if saved.get('document_sha256') == row['sha256']]
            if saves and len(current) != 1:
                continue
            save_event, saved = current[0] if current else (None, None)
            groups = {}
            for event in events:
                if event['kind'] != 'lesson.understanding.chunk' or (save_event and event['seq'] >= save_event['seq']):
                    continue
                chunk = json.loads(event['body'])
                answer = chunk.get('text')
                if not isinstance(answer, str) or not answer.strip():
                    continue
                if saved and chunk.get('transcript_sha256') != saved.get('transcript_sha256'):
                    continue
                groups.setdefault(chunk.get('transcript_sha256'), []).append((event, chunk))
            for chunks in groups.values():
                chunks.sort(key=lambda item: item[1]['start'])
                covered, parts, ranges, cursor = 0, [], [], output_start
                for event, chunk in chunks:
                    begin, end, total = chunk.get('start'), chunk.get('end'), chunk.get('total_chars')
                    if (type(begin) is not int or type(end) is not int or type(total) is not int
                            or begin != covered or not begin < end <= total
                            or (saved and total != saved.get('total_chars'))):
                        break
                    answer = chunk['text']
                    if parts:
                        cursor += 2  # program._summarize joins ordered outputs with two LF.
                    ranges.append({'start': cursor, 'end': cursor + len(answer),
                                   'seq': event['seq'], 'text': answer})
                    cursor += len(answer)
                    parts.append(answer)
                    covered = end
                else:
                    if parts and '\n\n'.join(parts) == section:
                        matches.append(ranges)
        return matches[0] if len(matches) == 1 else []
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return []
