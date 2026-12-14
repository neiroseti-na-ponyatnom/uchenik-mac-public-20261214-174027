"""Mac-only disconnect: app-owned Keychain references; never Telegram Desktop."""
from contextlib import closing
import json
from pathlib import Path
import re
from analytics import Invalid


def reference(path):
    from macos_vault import SERVICE
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise Invalid('Небезопасная ссылка Keychain. Отключение остановлено.')
    try:
        value = json.loads(path.read_bytes())
        if (not isinstance(value, dict) or set(value) != {'format','storage','service','item'}
            or type(value['format']) is not int or value['format'] != 1
            or value['storage'] != 'macos_keychain' or value['service'] != SERVICE
            or not isinstance(value['item'], str) or not re.fullmatch(r'[a-f0-9]{32}', value['item'])):
            raise ValueError()
        return value['item']
    except (ValueError,TypeError,KeyError):
        raise Invalid('Неизвестная ссылка Keychain. Ничего не удалено.') from None


def disconnect_telegram(server, expected_sha256):
    from personal import connection_fingerprint
    from scheduled_worker import worker_lock
    from scheduled_runs import ScheduledRuns
    from macos_vault import backend, SERVICE
    root = Path(server.root)
    if any(p.is_symlink() for p in (root,*root.parents)):
        raise Invalid('Небезопасный личный каталог.')
    path = root / 'telegram.keychain-ref'
    with worker_lock(root) as locked:
        if not locked:
            raise Invalid('Сейчас выполняется другая работа. Дождитесь её завершения и подтвердите отключение заново.')
        if connection_fingerprint(path) != expected_sha256:
            raise Invalid('Вход изменился. Подтвердите отключение заново.')
        if server.connection_status and server.connection_status().get('state') == 'waiting':
            raise Invalid('Сначала завершите или отмените вход в отдельном окне Mac.')
        if server.trial.status().get('state') in ('collecting','analysing','finishing'):
            raise Invalid('Дождитесь завершения текущего отчёта.')
        jobs = list(server.activities.values()) + ([server.preparation] if server.preparation else [])
        if any(j.get('thread') and j['thread'].is_alive() for j in jobs):
            raise Invalid('Дождитесь завершения текущей проверки.')
        if server.delivery.connector.status().get('state') == 'waiting':
            raise Invalid('Сначала закройте настройщик бота.')
        folder = root / 'connection-backups'
        if folder.is_symlink():
            raise Invalid('Небезопасные резервные ссылки Keychain.')
        copies = sorted(folder.glob('telegram.keychain-ref.*')) if folder.exists() else []
        if any(not re.fullmatch(r'telegram\.keychain-ref\.[a-f0-9]{32}', p.name) for p in copies):
            raise Invalid('Неизвестная резервная ссылка. Отключение остановлено.')
        owned = copies + [path]
        items = {reference(p) for p in owned}
        # No secret lookup: only identifiers validated against the fixed app service.
        vault = backend()
        task_warning = False
        db_path = root / 'scheduled-runs.sqlite3'
        if db_path.is_symlink():
            raise Invalid('Небезопасный журнал разрешений.')
        if db_path.exists():
            queue = ScheduledRuns(root)
            with closing(queue.connect()) as db:
                ids = [row['id'] for row in db.execute("SELECT id FROM recurring_consents WHERE state='active'")]
            for cid in ids:
                queue.pause_recurring(cid, 'revoked')
                try:
                    if server.recurring.scheduler is None:
                        raise Invalid('Планировщик недоступен.')
                    observed = server.recurring.scheduler.disable(cid)
                    server.recurring.task_observation = dict(observed, consent_id=cid)
                    task_warning |= observed.get('enabled') is not False
                except Exception:
                    task_warning = True
                    server.recurring.task_observation = {'state':'unknown','consent_id':cid}
        server.delivery.revoke({})
        server.invalidate_connection_preparation()
        if connection_fingerprint(path) != expected_sha256:
            raise Invalid('Вход изменился. Разрешения отозваны, удаление остановлено.')
        try:
            for identity in sorted(items):
                vault.delete_password(SERVICE, identity)
            for p in owned:
                p.unlink()
        except Exception:
            raise Invalid('Разрешения отозваны, но удаление записей Keychain или ссылок не подтверждено полностью. Отключение не объявлено завершённым. Автоматического повтора нет; нужна проверка только записей Штирлица в Keychain.') from None
        # Old LoginProcess has no reset API. Drop only its stale status callback.
        # Existing connector remains available for an explicitly requested reconnect.
        server.connection_status = None
        server.telegram_observation = None
        message = ('Telegram отключён: записи Keychain по ссылкам Штирлица и резервные ссылки удалены. '
                   'Регулярные разрешения и доставка отозваны. Отчёты и публикации сохранены. '
                   'Основной Telegram Desktop не изменён. ')
        if task_warning:
            message += 'macOS не подтвердила отключение LaunchAgent; его разрешение отозвано, новое чтение заблокировано. '
        return message + ('Серверная сессия автоматически не завершается. В Telegram → Настройки → Устройства '
                          'завершите только отдельную сессию Штирлица, не основной Telegram Desktop.')
