"""Автономная выдача производных документов через существующий /v1/materials.

Адаптация универсального md_v_html.py первоначального Ученика: заголовки,
таблицы, списки, цитаты и код. Без произвольных путей, скриптов, внешних
шрифтов и загрузки ссылок. Форматирование не доказывает качество результата.
"""
from __future__ import annotations

import hashlib
import html
import re

from uchenik.coursebook import document_allowed
from uchenik.kb.errors import KbError

_EXPORT_ID = re.compile(r"document-([1-9][0-9]{0,15})-([0-9a-f]{64})\.(md|html)")
_LIST = re.compile(r"^( *)([-*]|\d+\.)\s+(.*)$")
_INLINE = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*|\[([^\[\]\n]+)\]\((https?://[^)\s]+)\)")
_MAX_BYTES = 1_000_000
_STYLE = """
:root{color-scheme:light dark;--accent:#b3312c}
body{margin:0;font:16px/1.55 'Segoe UI',system-ui,sans-serif;overflow-wrap:anywhere}
main{max-width:900px;margin:auto;padding:28px 20px 64px}
h1,h2,h3,h4,h5,h6{line-height:1.25} h2{border-top:3px solid var(--accent);padding-top:12px}
p,blockquote,pre,ul,ol,.tw{margin:16px 0} blockquote{border-left:3px solid var(--accent);padding-left:16px}
pre,.tw{overflow-x:auto} pre{padding:12px;border:1px solid #888} code{font-size:.9em}
table{border-collapse:collapse;width:100%} th,td{padding:8px;text-align:left;border-bottom:1px solid #888;vertical-align:top}
@media print{body{color:#111;background:white}main{max-width:none;padding:0}pre{white-space:pre-wrap}tr{break-inside:avoid}}
"""
_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def _inline(text: str) -> str:
    # Размечаем только исходный текст: пользовательские теги/атрибуты не исполняются.
    chunks, end = [], 0
    for match in _INLINE.finditer(text):
        chunks.append(html.escape(text[end:match.start()]))
        code, bold, label, url = match.groups()
        if code is not None:
            chunks.append('<code>' + html.escape(code) + '</code>')
        elif bold is not None:
            chunks.append('<b>' + html.escape(bold) + '</b>')
        else:
            # Ссылка остаётся текстом: даже открытие страницы не загружает её адрес.
            chunks.append(html.escape(label) + ' (' + html.escape(url) + ')')
        end = match.end()
    chunks.append(html.escape(text[end:]))
    return ''.join(chunks)


def _list(lines: list[str], start: int, indent: int, depth: int = 0):
    output, i = [], start
    while i < len(lines):
        first = _LIST.match(lines[i])
        if not first or len(first[1]) != indent:
            break
        tag = 'ol' if first[2].endswith('.') else 'ul'
        output.append('<' + tag + '>')
        while i < len(lines):
            item = _LIST.match(lines[i])
            if not item or len(item[1]) != indent or ('ol' if item[2].endswith('.') else 'ul') != tag:
                break
            output.append('<li>' + _inline(item[3]))
            i += 1
            while i < len(lines):
                child = _LIST.match(lines[i])
                if not child or len(child[1]) <= indent:
                    break
                if depth >= 31:
                    output.append('<br>' + _inline(lines[i].strip()))
                    i += 1
                else:
                    nested, i = _list(lines, i, len(child[1]), depth + 1)
                    output.append(nested)
            output.append('</li>')
        output.append('</' + tag + '>')
    return ''.join(output), i


def render_html(title: str, markdown: str) -> bytes:
    if len(markdown.encode('utf-8')) > _MAX_BYTES:
        raise KbError(413, 'VALIDATION_REQUIRED', 'Документ слишком большой для выдачи.')
    output, lines, i = [], markdown.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        i += 1  # Любая неизвестная разметка потребляется как текст, не зацикливается.
        if not line.strip():
            continue
        if line.startswith('```'):
            block = []
            while i < len(lines) and not lines[i].startswith('```'):
                block.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            output.append('<pre><code>' + html.escape('\n'.join(block)) + '</code></pre>')
            continue
        heading = re.match(r'^(#{1,6})\s+(.*)$', line)
        if heading:
            level = len(heading[1])
            output.append(f'<h{level}>' + _inline(heading[2]) + f'</h{level}>')
        elif line.strip() == '---':
            output.append('<hr>')
        elif line.startswith('>'):
            block = [line[1:].strip()]
            while i < len(lines) and lines[i].startswith('>'):
                block.append(lines[i][1:].strip())
                i += 1
            output.append('<blockquote>' + '<br>'.join(_inline(s) for s in block) + '</blockquote>')
        elif line.lstrip().startswith('|'):
            rows = [line]
            while i < len(lines) and lines[i].lstrip().startswith('|'):
                rows.append(lines[i])
                i += 1
            cells = [[s.strip() for s in row.strip().strip('|').split('|')] for row in rows]
            head = '<thead><tr>' + ''.join('<th>' + _inline(s) + '</th>' for s in cells[0]) + '</tr></thead>'
            body = ''.join('<tr>' + ''.join('<td>' + _inline(s) + '</td>' for s in row) + '</tr>'
                           for row in cells[1:] if not all(re.fullmatch(r':?-+:?', s) for s in row))
            output.append('<div class="tw"><table>' + head + '<tbody>' + body + '</tbody></table></div>')
        elif _LIST.match(line):
            block, i = _list(lines, i - 1, len(_LIST.match(line)[1]))
            output.append(block)
        else:
            output.append('<p>' + _inline(line) + '</p>')
    page = ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="' + html.escape(_CSP, quote=True) + '">'
            '<title>' + html.escape(title) + '</title><style>' + _STYLE + '</style></head><body><main>'
            + '\n'.join(output) + '</main></body></html>')
    return page.encode('utf-8')


def _derived(db, identity: int):
    return db.execute("SELECT d.* FROM documents d WHERE d.id=? AND EXISTS "
                      "(SELECT 1 FROM schema_events e WHERE e.stream='agent.derived:' || d.id "
                      "AND e.kind='agent.derived.saved')", (identity,)).fetchone()


def document_bytes(db, public_id: str) -> tuple[str, bytes]:
    match = _EXPORT_ID.fullmatch(public_id)
    if not match:
        raise KbError(404, 'NOT_FOUND', 'Такого рабочего документа нет.')
    identity, digest, extension = int(match[1]), match[2], match[3]
    row = _derived(db, identity)
    if row is None:
        raise KbError(404, 'NOT_FOUND', 'Такого рабочего документа нет.')
    if row['sha256'] != digest or hashlib.sha256(row['body'].encode('utf-8')).hexdigest() != digest:
        raise KbError(409, 'CONFLICT', 'Документ изменился. Обнови список; прежнюю версию не выдаю.')
    if not document_allowed(db, identity, {'read', 'retain', 'derived'}):
        raise KbError(403, 'SOURCE_FORBIDDEN', 'Источник изменился или его разрешение отозвано. Документ не выдаю.')
    if len(row['body'].encode('utf-8')) > _MAX_BYTES:
        raise KbError(413, 'VALIDATION_REQUIRED', 'Документ слишком большой для выдачи.')
    raw = render_html(row['title'], row['body']) if extension == 'html' else row['body'].encode('utf-8')
    # Имя строит приложение, не модель; нет доступа к файловой системе по payload.
    return f'Рабочий-документ-{identity}.{extension}', raw


def list_documents(db) -> list[dict]:
    exports = []
    for row in db.execute("SELECT id,sha256,title FROM documents d WHERE EXISTS "
                          "(SELECT 1 FROM schema_events e WHERE e.stream='agent.derived:' || d.id "
                          "AND e.kind='agent.derived.saved') ORDER BY id DESC"):
        for extension in ('md', 'html'):
            public_id = f'document-{row["id"]}-{row["sha256"]}.{extension}'
            try:
                name, raw = document_bytes(db, public_id)
            except KbError:
                continue
            exports.append({'id': public_id, 'name': name, 'title': row['title'],
                            'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
                            'kind': 'working_document', 'format': extension,
                            'independently_verified': False})
    return exports
