"""Выбор источников папкой Telegram, без списка личных диалогов.

Разведка: существующий obhod_papok.py использует GetDialogFiltersRequest и
include_peers. Здесь сохранён приём, добавлены pinned/exclude, устойчивый ID
папки и проверка broadcast. Нет логина, истории сообщений и отправок.
"""
from __future__ import annotations

import asyncio
from analytics import Invalid, digest, text


def peer_key(peer):
    """Тип входит в ключ: ID пользователя и канала могут совпадать."""
    for kind, attr in (('channel', 'channel_id'), ('user', 'user_id'), ('chat', 'chat_id')):
        value = getattr(peer, attr, None)
        if type(value) is int and value > 0:
            return kind, value
    raise Invalid('Неизвестный тип элемента Telegram-папки.')


def folder_title(folder):
    title = getattr(folder, 'title', None)
    title = getattr(title, 'text', title)
    return text(title, 'название папки', 160)


def members(folder):
    excluded = {peer_key(p) for p in (getattr(folder, 'exclude_peers', None) or [])}
    result, seen = [], set()
    for peer in list(getattr(folder, 'include_peers', None) or []) + list(getattr(folder, 'pinned_peers', None) or []):
        key = peer_key(peer)
        if key not in excluded and key not in seen:
            seen.add(key)
            result.append(peer)
    return result


def automatic(folder):
    return any(getattr(folder, flag, False) for flag in
               ('contacts', 'non_contacts', 'groups', 'broadcasts', 'bots',
                'exclude_muted', 'exclude_read', 'exclude_archived'))


async def filters(client, *, request_factory=None):
    if not await asyncio.wait_for(client.is_user_authorized(), timeout=30):
        raise Invalid('Сначала нужен ваш личный вход в Telegram.')
    if request_factory is None:
        from telethon.tl.functions.messages import GetDialogFiltersRequest
        request_factory = GetDialogFiltersRequest
    response = await asyncio.wait_for(client(request_factory()), timeout=30)
    values = getattr(response, 'filters', response)
    if not isinstance(values, (list, tuple)):
        raise Invalid('Telegram не вернул список папок.')
    result, ids = [], set()
    for folder in values:
        fid = getattr(folder, 'id', None)
        # Стандартная «Все чаты» не является разрешённой папкой источников.
        if type(fid) is not int or fid <= 0 or not getattr(folder, 'title', None):
            continue
        if fid in ids:
            raise Invalid('Telegram вернул повторный ID папки.')
        folder_title(folder)
        ids.add(fid)
        result.append(folder)
    return result


async def list_folders(client, *, request_factory=None):
    """Только названия и ID папок; не разрешает даже метаданные чужих peers."""
    values = await filters(client, request_factory=request_factory)
    return [{'id': f.id, 'title': folder_title(f), 'automatic_filter': automatic(f)} for f in values]


async def snapshot_folder(client, folder_id, *, request_factory=None, resolved_entities=None):
    """Читает метаданные только выбранной папки. Личные сообщения не запрашиваются.

    Динамические папки с правилами «все каналы» нельзя выдать за полностью
    перечисленные через include_peers. Для них безопасная остановка, а не
    скрытый обход всех диалогов или усечённый список под видом полного.
    """
    if type(folder_id) is not int or folder_id <= 0:
        raise Invalid('Выберите конкретную Telegram-папку.')
    values = await filters(client, request_factory=request_factory)
    selected = next((f for f in values if f.id == folder_id), None)
    if selected is None:
        raise Invalid('Выбранная папка больше не найдена по её ID. Нужен новый выбор.')
    if automatic(selected):
        raise Invalid('У папки включены автоматические правила. Для этого безопасного режима выберите папку с добавленными вручную каналами; личные диалоги не просматриваются.')
    return await _snapshot_selected(client, selected, resolved_entities=resolved_entities)


async def _snapshot_selected(client, selected, *, resolved_entities=None, cache=None):
    folder_id = selected.id
    channels, skipped, unavailable = [], 0, []
    seen = set()
    for peer in members(selected):
        kind, pid = peer_key(peer)
        if kind != 'channel':
            skipped += 1
            continue
        try:
            if cache is not None and pid in cache:
                entity = cache[pid]
            else:
                entity = await asyncio.wait_for(client.get_entity(peer), timeout=30)
                if cache is not None: cache[pid] = entity
        except Exception as exc:
            unavailable.append({'id': str(pid), 'reason': type(exc).__name__})
            continue
        if str(getattr(entity, 'id', '')) != str(pid):
            raise Invalid('Telegram разрешил элемент папки в другой ID; сбор остановлен.')
        if not getattr(entity, 'broadcast', False):
            skipped += 1
            continue
        if pid in seen:
            continue
        seen.add(pid)
        if resolved_entities is not None:
            resolved_entities[str(pid)] = entity
        username = getattr(entity, 'username', None) or None
        channels.append({'id': str(pid), 'title': text(getattr(entity, 'title', None), 'название канала', 160),
                         'username': username, 'role': 'competitor'})
    snapshot = {'format': 1, 'folder': {'id': folder_id, 'title': folder_title(selected)},
                'channels': sorted(channels, key=lambda r: r['id']),
                'skipped_non_channels': skipped, 'unavailable': unavailable,
                'complete': not unavailable}
    snapshot['snapshot_sha256'] = digest(snapshot)
    return snapshot


def checked_folder_ids(values):
    if (not isinstance(values, list) or not 1 <= len(values) <= 100
            or any(type(i) is not int or i <= 0 for i in values)
            or len(set(values)) != len(values)):
        raise Invalid('Выберите от одной до 100 разных папок Telegram.')
    return sorted(values)


def combine_snapshots(snapshots):
    """Объединение по ID канала, не по названию папки или тексту поста."""
    if not isinstance(snapshots, list) or not snapshots or any(not isinstance(s, dict) for s in snapshots):
        raise Invalid('Нет снимков выбранных папок.')
    ids = checked_folder_ids([s.get('folder', {}).get('id') for s in snapshots])
    by_id = {s['folder']['id']: s for s in snapshots}
    channels, unavailable = {}, []
    for fid in ids:
        s = by_id[fid]
        if s.get('format') != 1 or s.get('snapshot_sha256') != digest({k:v for k,v in s.items() if k != 'snapshot_sha256'}):
            raise Invalid('Снимок одной из папок повреждён.')
        for row in s['channels']:
            if row['id'] in channels and channels[row['id']] != row:
                raise Invalid('Данные одного канала в папках расходятся. Обновите план.')
            channels[row['id']] = row
        unavailable.extend(dict(row, folder_id=fid) for row in s['unavailable'])
    result = {'format': 2, 'folders': [by_id[i] for i in ids],
              'folder': {'title': ', '.join(by_id[i]['folder']['title'] for i in ids)},
              'channels': sorted(channels.values(), key=lambda r:r['id']),
              'skipped_non_channels': sum(s['skipped_non_channels'] for s in snapshots),
              'unavailable': unavailable, 'complete': all(s['complete'] for s in snapshots)}
    result['snapshot_sha256'] = digest(result)
    return result


async def snapshot_folders(client, folder_ids, *, request_factory=None, resolved_entities=None):
    """Один список папок, метаданные выбранных, общие каналы — один раз."""
    ids = checked_folder_ids(folder_ids)
    values = {f.id:f for f in await filters(client, request_factory=request_factory)}
    if any(i not in values for i in ids):
        raise Invalid('Одна из выбранных папок исчезла. Нужен новый выбор; история не читалась.')
    if any(automatic(values[i]) for i in ids):
        raise Invalid('Выберите папки с добавленными вручную каналами, без автоматических правил.')
    snapshots, cache = [], {}
    for fid in ids:
        snapshots.append(await _snapshot_selected(client, values[fid],
                         resolved_entities=resolved_entities, cache=cache))
    return combine_snapshots(snapshots)
