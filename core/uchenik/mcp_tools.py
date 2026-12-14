"""Действия MCP. Одинаковые у stdio и у локального HTTP. Модель не вызывается сама."""

from __future__ import annotations

from uchenik.kb.articles import list_articles, read_article
from uchenik.store import connect, search


def method_transfer(db, competency_id: str, context_id: str, *, source_scope: list[str] | None = None) -> dict:
    """Точный сохранённый метод + действующие поправки выбранного разговора.

    Только связка read_competency/read_article/context_corrections; не конспект оператора,
    не новая квалификация и не установка навыка во внешнюю программу.
    Вызывающий уже обновил индекс либо читает внутри task-транзакции.
    """
    from uchenik.kb.skills import read_competency
    from uchenik.voice.save import context_corrections
    from uchenik.coursebook import references_allowed

    method = read_competency(db, competency_id, refresh_index=False)
    document = db.execute(
        "SELECT d.id,d.source,d.title,d.sha256 FROM documents d "
        "JOIN kb_competencies c ON c.document_id=d.id WHERE c.public_id=?",
        (competency_id,),
    ).fetchone()
    refs = [{"document_id": document["id"], "source": document["source"],
             "title": document["title"], "sha256": document["sha256"]}]
    # sync_competencies берёт границы также из _neighbor_text. Не выдавать
    # сохранённые поля, когда доступ к связанному материалу уже отозван.
    # Полей provenance у старой схемы нет: проверяем консервативно все те же
    # виды связей, не угадывая, какая строка пришла из какого соседа.
    neighbors = db.execute(
        "SELECT DISTINCT d.id,d.source,d.title,d.sha256 FROM kb_competencies c "
        "JOIN kb_links l ON l.from_id=c.article_id OR l.to_id=c.article_id "
        "JOIN kb_articles a ON a.id=CASE WHEN l.from_id=c.article_id THEN l.to_id ELSE l.from_id END "
        "JOIN documents d ON d.id=a.document_id WHERE c.public_id=? "
        "AND l.kind IN ('refines','limits','applies','repeats')", (competency_id,),
    ).fetchall()
    for neighbor in neighbors:
        ref = {"document_id": neighbor["id"], "source": neighbor["source"],
               "title": neighbor["title"], "sha256": neighbor["sha256"]}
        if ref not in refs:
            refs.append(ref)
    if not references_allowed(db, refs, {"derived"}):
        from uchenik.kb.errors import KbError
        raise KbError(403, "SOURCE_FORBIDDEN", "Источник метода или его условий больше не разрешён.")
    # Исходный span содержит и примеры: структурированные steps не заменяют его.
    # read_article здесь только читает: task уже владеет своей транзакцией.
    article = read_article(db, method["article_id"], refresh_index=False)
    audio = _method_audio_provenance(db, article)
    method.update(audio_source_refs=audio["audio_source_refs"], audio_provenance=audio)
    revisions = []
    # В старой схеме привязки уточнений общие у статьи, не у каждой версии.
    # Передаём их консервативное объединение, не выдумывая точное авторство.
    # Directed owner-revision provenance is NOT the bidirectional compiled-field graph.
    # Legacy explicit links remain readable; new binding events survive auto-link collisions.
    import json
    binding_ids = [r["public_id"] for r in db.execute(
        "SELECT a.public_id FROM kb_articles owner JOIN kb_links l ON l.from_id=owner.id "
        "JOIN kb_articles a ON a.id=l.to_id WHERE owner.public_id=? "
        "AND l.kind='related' AND l.reason='привязка заметки'", (article["id"],))]
    binding_versions = set()
    for event in db.execute("SELECT body FROM schema_events WHERE stream=? AND kind=? ORDER BY seq",
                            ("knowledge:" + article["id"], "knowledge.revision.sources")):
        binding = json.loads(event["body"])
        binding_versions.add(binding["version"])
        binding_ids.extend(binding["source_refs"])
    legacy_versions = {r["version"] for r in db.execute(
        "SELECT r.version FROM kb_revisions r JOIN kb_articles a ON a.id=r.article_id WHERE a.public_id=?",
        (article["id"],))} - binding_versions
    if legacy_versions:
        # Prior INSERT OR IGNORE could discard the only evidence of an explicit
        # binding. Do not invent exact provenance: conservatively authorize all
        # outgoing related neighbors for unjournalled legacy revisions only.
        # Incoming B->A remains unrelated to A's provenance.
        binding_ids.extend(r["public_id"] for r in db.execute(
            "SELECT a.public_id FROM kb_articles owner JOIN kb_links l ON l.from_id=owner.id "
            "JOIN kb_articles a ON a.id=l.to_id WHERE owner.public_id=? AND l.kind='related'",
            (article["id"],)))
    revision_bindings = []
    for binding_id in dict.fromkeys(binding_ids):
        linked = db.execute(
            "SELECT a.public_id,a.span_start,a.span_end,d.id,d.source,d.title,d.sha256 "
            "FROM kb_articles a JOIN documents d ON d.id=a.document_id WHERE a.public_id=?",
            (binding_id,)).fetchone()
        if linked is None:
            from uchenik.kb.errors import KbError
            raise KbError(403, "SOURCE_FORBIDDEN", "Источник уточнения недоступен.")
        revision_bindings.append({"document_id": linked["id"], "source": linked["source"],
                                  "title": linked["title"], "sha256": linked["sha256"],
                                  "article_id": linked["public_id"], "span_start": linked["span_start"],
                                  "span_end": linked["span_end"]})
    revision_origins = article["source_refs"] + revision_bindings
    if not references_allowed(db, revision_origins, {"derived"}):
        from uchenik.kb.errors import KbError
        raise KbError(403, "SOURCE_FORBIDDEN", "Источник уточнения больше не разрешён.")
    for revision in db.execute(
        "SELECT r.body,r.version FROM kb_revisions r "
        "JOIN kb_articles a ON a.id=r.article_id WHERE a.public_id=? ORDER BY r.version",
        (article["id"],),
    ).fetchall():
        revision_refs = [{**ref, "owner_article_id": article["id"], "owner_revision_version": revision["version"]}
                         for ref in revision_origins]
        revisions.append({"version": revision["version"], "body": revision["body"],
                          "body_from": "твоё уточнение", "source_refs": revision_refs,
                          "source_refs_scope": "article_origin_and_shared_revision_bindings"})
    method.update(source_body=article["source_body"], source_refs=article["source_refs"],
                  owner_revisions=revisions, current_article_version=article["current_version"],
                  revision_binding_scope=("conservative_legacy_outgoing_related" if legacy_versions
                                          else "directed_explicit_article_bindings"),
                  compiled_snapshot={
                      "state": "stale_after_owner_revision" if revisions else "stored_original_snapshot",
                      "current_article_version": article["current_version"],
                      "compiled_article_version": None, "recompiled": False,
                      "note": "Сохранённый снимок метода; уточнения владельца передаются отдельно, "
                              "не включены заново в steps/criteria/conditions/limitations. "
                              "Версия статьи при компиляции в прежней схеме не записана.",
                  })
    for ref in article["source_refs"] + [ref for revision in revisions for ref in revision["source_refs"]]:
        if ref not in refs:
            refs.append(ref)
    # MCP передаёт метод целиком: limit=8 в коротком dialogue не должен
    # незаметно выкинуть девятую независимую действующую поправку.
    count = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_knowledge'").fetchone():
        count = db.execute("SELECT COUNT(*) FROM voice_knowledge WHERE context_id=? "
                           "AND relation='correction' AND status='saved'", (context_id,)).fetchone()[0]
    corrections = [item for item in context_corrections(db, context_id, limit=max(1, count))
                   if references_allowed(db, item["sources"], {"derived"})]
    for item in corrections:
        for ref in item["sources"]:
            if ref not in refs:
                refs.append(ref)
    # Whole stored transfer, including corrections and revision bindings, must fit
    # both the selected task sources and the current named context. Empty means unbounded.
    context = db.execute("SELECT source_refs FROM contexts WHERE id=?", (context_id,)).fetchone()
    bound = json.loads(context["source_refs"]) if context else []
    local_marks = {"saved-correction:" + item["id"] for item in corrections}
    if any(scope and any(ref["source"] not in scope and ref["source"] not in local_marks for ref in refs)
           for scope in (bound, source_scope)):
        from uchenik.kb.errors import KbError
        raise KbError(403, "SOURCE_FORBIDDEN", "Метод или уточнение вне выбранных источников.")
    return {"competency": method, "corrections": corrections,
            "context_id": context_id, "source_refs": refs,
            "representation": "stored_method_with_context_corrections",
            "model_called": False, "installed_elsewhere": False}


def поиск_в_знаниях(query: str) -> dict:
    db = connect()
    try:
        hits = search(db, query)
        articles = list_articles(db, query, "", "", 8, None)["articles"]
    finally:
        db.close()
    compact = [
        {
            "id": item["id"],
            "title": item["title"],
            "kind": item["kind_label"],
            "source": item["source_label"],
            "version": item["version"],
        }
        for item in articles
    ]
    return {"model_called": False, "hits": hits, "articles": compact}


def уроки_каталога() -> dict:
    from uchenik.program import catalog

    lessons = []
    for item in catalog().get("lessons") or []:
        if not isinstance(item, dict):
            continue
        lessons.append(
            {
                "id": item.get("id"),
                "title": item.get("title"),
                "ready": bool(item.get("ready")),
            }
        )
    return {"model_called": False, "lessons": lessons}


def опись() -> dict:
    from uchenik.kurs import view

    found = view()
    rows = [
        {
            "id": item.get("id"),
            "title": item.get("title"),
            "minute": item.get("minute"),
            "url": item.get("url"),
            "materials": item.get("materials") or [],
        }
        for item in found.get("lessons") or []
    ]
    return {"model_called": False, "summary": found.get("summary") or "", "lessons": rows}


def выжимки() -> dict:
    from uchenik.kurs import view

    found = view()
    rows = [
        {
            "title": item.get("title"),
            "minute": item.get("minute"),
            "transcript": item.get("transcript") or "",
            "url": item.get("url"),
        }
        for item in found.get("lessons") or []
    ]
    return {"model_called": False, "lessons": rows}


def предложения_агентам() -> dict:
    from uchenik.kurs import view

    found = view()
    return {"model_called": False, "offers": found.get("offers") or []}


def пройти_курс(url: str) -> dict:
    from uchenik.kurs import open_cabinet

    found = open_cabinet(url)
    return {"model_called": False, "status": found.get("status"), "summary": found.get("summary") or ""}


def вебинар_начать() -> dict:
    # MCP — машинный маршрут, не человеческое подтверждение общего system mix.
    from uchenik.kb.errors import KbError
    raise KbError(403, "PERMISSION_REQUIRED", "Системный звук включается только в окне Ученика после отдельного подтверждения. Через MCP запись не начата.")


def вебинар_закончить() -> dict:
    from uchenik.program import finish_webinar

    db = connect()
    try:
        result = finish_webinar(db, "")
    finally:
        db.close()
    return {"model_called": False, "summary": result.get("summary") or "Конспект лежит в знаниях."}


def _method_audio_provenance(db, article: dict) -> dict:
    """Only exact durable document/chunk bindings; never a method/word timestamp."""
    import hashlib
    import json
    from uchenik.coursebook import session_allowed
    from uchenik.program import _audio_source_refs
    from uchenik.kb.articles import _understanding_ranges

    unavailable = {"status": "unavailable", "audio_source_refs": [],
                   "scope": "understanding_chunk_input_not_method_or_word",
                   "verified_quote": False, "exact_method_time": False}
    def missing(reason):
        return {**unavailable, "reason": reason}
    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()
    try:
        ref, = article["source_refs"]
        source = ref["source"]
        if not source.startswith("session:"):
            return missing("local_or_unbound_source")
        session = source.removeprefix("session:")
        stream = "lesson.session:" + session
        document = db.execute("SELECT body,sha256,source FROM documents WHERE id=?", (ref["document_id"],)).fetchone()
        if (not document or document["source"] != source or document["sha256"] != ref["sha256"]
                or digest(document["body"]) != ref["sha256"]):
            return missing("document_hash_mismatch")
        body = document["body"]
        start, end = ref["span_start"], ref["span_end"]
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(body)
                or body[start:end] != article["source_body"]):
            return missing("document_span_mismatch")
        events = db.execute("SELECT seq,kind,body FROM schema_events WHERE stream=? ORDER BY seq", (stream,)).fetchall()
        bindings = [event for event in events if event["kind"] == "lesson.bound"]
        saves = [event for event in events if event["kind"] == "lesson.understanding.saved"
                 and json.loads(event["body"]).get("document_sha256") == ref["sha256"]]
        if len(bindings) != 1 or len(saves) != 1:
            return missing("missing_or_ambiguous_document_binding")
        binding_event, saved_event = bindings[0], saves[0]
        binding, saved = json.loads(binding_event["body"]), json.loads(saved_event["body"])
        if (binding.get("session_id") != session or binding.get("context_id") != session
                or saved.get("session_id") != session
                or not session_allowed(db, binding, {"read", "retain", "infer", "derived"})):
            return missing("binding_or_rights_mismatch")
        lesson = db.execute("SELECT l.state,l.origin,s.origin AS source_origin FROM learning_lessons l "
                            "JOIN learning_sources s ON s.id=? WHERE l.id=?",
                            (binding["source_id"], binding["lesson_id"])).fetchone()
        if (not lesson or lesson["state"] in {"locked", "unknown"}
                or lesson["origin"] != binding["origin"] or lesson["source_origin"] != binding["origin"]):
            return missing("lesson_source_mismatch")
        # Same input assembly as finish_webinar; no model, replay, refresh or write.
        segments = [json.loads(event["body"]) for event in events if event["kind"] == "lesson.audio.segment"]
        heard = " ".join(segment.get("text", "") for segment in segments if not segment.get("gap"))
        pages = [json.loads(event["body"]) for event in events if event["kind"] == "lesson.page.segment"]
        page_text = "\n\n".join(f"Текст страницы {item['url']} [{item['captured_utc']}]:\n{item['text']}" for item in pages)
        material = "\n\n".join(piece for piece in (heard, page_text) if piece)
        transcript_sha = digest(material)
        if saved.get("transcript_sha256") != transcript_sha or saved.get("total_chars") != len(material):
            return missing("transcript_revision_mismatch")
        # Shared index/transfer boundary; never infer output from a raw text match.
        ranges = _understanding_ranges(db, {"body": body, "source": source, "sha256": ref["sha256"]})
        candidates = []
        for answer_range in ranges:
            if not answer_range["start"] <= start < end <= answer_range["end"]:
                continue
            for event in events:
                if (event["kind"] == "lesson.understanding.chunk"
                        and event["seq"] == answer_range["seq"]
                        and binding_event["seq"] < event["seq"] < saved_event["seq"]):
                    chunk = json.loads(event["body"])
                    candidates.append((event, chunk, answer_range["start"]))
        if len(candidates) != 1:
            return missing("missing_or_ambiguous_understanding_chunk")
        event, chunk, pos = candidates[0]
        if body.count(chunk["text"]) != 1:
            return missing("ambiguous_same_text")
        begin, finish = chunk.get("start"), chunk.get("end")
        if (type(begin) is not int or type(finish) is not int or not 0 <= begin < finish <= len(material)
                or chunk.get("total_chars") != len(material) or chunk.get("sha256") != digest(material[begin:finish])
                or chunk.get("session_id") != session or chunk.get("context_id") != binding["context_id"]):
            return missing("chunk_identity_or_input_hash_mismatch")
        stored = chunk.get("audio_source_refs")
        if not isinstance(stored, list) or not stored:
            return missing("historical_or_missing_audio_refs")
        expected = [item for item in _audio_source_refs(db, binding, material)
                    if item["transcript_start"] < finish and item["transcript_end"] > begin]
        # Compare canonical JSON too: Python equality must not accept bool == 1.
        if json.dumps(stored, sort_keys=True) != json.dumps(expected, sort_keys=True) or not expected:
            return missing("audio_event_hash_or_ref_mismatch")
        if any(not binding_event["seq"] < item["seq"] < event["seq"] for item in expected):
            return missing("audio_event_sequence_mismatch")
        return {**unavailable, "status": "available", "audio_source_refs": stored,
                "binding_sha256": digest(binding_event["body"]), "document_sha256": ref["sha256"],
                "understanding_seq": event["seq"], "understanding_event_sha256": digest(event["body"]),
                "saved_event_sha256": digest(saved_event["body"]),
                "understanding_document_span": {"start": pos, "end": pos + len(chunk["text"])},
                "input_span": {"start": begin, "end": finish, "transcript_sha256": transcript_sha},
                "note": "Интервалы входа всего CHUNK, не минута метода/слова и не проверенная цитата; "
                        "часы — от начала захвата, не таймкод исходного видео. Не относятся к уточнениям владельца."}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return missing("invalid_durable_provenance")
