"""Вход Desktop: только вымышленные аккаунты и файлы, без сети и настоящей tdata."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from analytics import Invalid
from desktop_login import login_desktop
from personal import login, read_credentials


class Dialogs:
    def __init__(self, folder, allow=True, selected=True, index=0):
        self.folder, self.allow, self.selected, self.index = folder, allow, selected, index
    def desktop_setup(self):
        if not self.allow or not self.selected or self.folder is None:
            raise Invalid('Подключение отменено. Данные Telegram Desktop не открывались.')
        return {'folder': self.folder, 'passcode': None, 'password': None}
    def desktop_account(self, count): return self.index
    def application_credentials(self): raise AssertionError('Регистрация API запрещена')
    def secret(self, *args): raise AssertionError('Номер и код не нужны для Desktop')


class Backend:
    def __init__(self, count=1, error=None, authorized=True):
        self.count, self.error, self.authorized = count, error, authorized
        self.calls = []
        self.client = SimpleNamespace(session=SimpleNamespace(save=lambda: 'fictional-new-session'),
                                      is_user_authorized=self.is_authorized, disconnect=self.disconnect)
    def accounts(self, folder, passcode):
        self.calls.append('local_read')
        return list(range(self.count))
    async def create(self, account, password):
        self.calls.append(('new_session', account))
        if self.error: raise self.error
        return self.client, SimpleNamespace(api_id=12345, api_hash='a' * 32)
    async def is_authorized(self): return self.authorized
    async def disconnect(self): self.calls.append('disconnect')


class DesktopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'source' / 'tdata'; self.source.mkdir(parents=True)
        (self.source / 'key_datas').write_bytes(b'fictional-not-a-telegram-key')
        self.vault = self.root / 'private' / 'telegram.dpapi'
    def tearDown(self): self.temp.cleanup()
    async def test_real_entrypoint_uses_desktop_no_application_registration(self):
        backend = Backend()
        before = (self.source / 'key_datas').read_bytes()
        result = await login(Dialogs(self.source), path=self.vault, backend=backend)
        self.assertEqual(result['login_method'], 'telegram_desktop_new_session')
        self.assertEqual(result['channels_read'], 0)
        self.assertEqual(result['personal_chats_read'], 0)
        self.assertFalse(result['messages_sent'])
        self.assertFalse(result['source_copied'])
        self.assertEqual(read_credentials(self.vault)['session'], 'fictional-new-session')
        self.assertNotIn(b'fictional-new-session', self.vault.read_bytes())
        self.assertFalse(self.vault.with_name('telegram-app.dpapi').exists())
        self.assertEqual((self.source / 'key_datas').read_bytes(), before)
        self.assertEqual(backend.calls, ['local_read', ('new_session', 0), 'disconnect'])
        self.assertNotIn('api_hash', json.dumps(result))
    async def test_no_consent_no_tdata_read_or_network(self):
        for dialogs in (Dialogs(self.source, allow=False), Dialogs(None), Dialogs(self.source, selected=False)):
            backend = Backend()
            with self.assertRaises(Invalid): await login_desktop(dialogs, path=self.vault, backend=backend)
            self.assertEqual(backend.calls, [])
            self.assertFalse(self.vault.exists())
    async def test_cancel_password_prevents_local_read(self):
        dialogs = Dialogs(self.source)
        def cancel(*args): raise Invalid('Отмена')
        dialogs.desktop_setup = cancel
        backend = Backend()
        with self.assertRaises(Invalid): await login(dialogs, path=self.vault, backend=backend)
        self.assertEqual(backend.calls, [])
    async def test_existing_connection_not_overwritten(self):
        self.vault.parent.mkdir(); self.vault.write_bytes(b'fictional-existing')
        backend = Backend()
        with self.assertRaises(Invalid): await login(Dialogs(self.source), path=self.vault, backend=backend)
        self.assertEqual(backend.calls, [])
        self.assertEqual(self.vault.read_bytes(), b'fictional-existing')
    async def test_multiple_accounts_require_selection(self):
        for index in (None, -1, 2, True):
            backend = Backend(count=2)
            with self.assertRaises(Invalid): await login(Dialogs(self.source, index=index), path=self.vault, backend=backend)
            self.assertEqual(backend.calls, ['local_read'])
        backend = Backend(count=2)
        await login(Dialogs(self.source, index=1), path=self.vault, backend=backend)
        self.assertIn(('new_session', 1), backend.calls)
    async def test_exception_never_echoes_password_path_or_session(self):
        backend = Backend(error=RuntimeError('fictional-secret-session'))
        with self.assertRaises(Invalid) as error: await login(Dialogs(self.source), path=self.vault, backend=backend)
        self.assertNotIn('fictional-secret-session', str(error.exception))
        self.assertFalse(self.vault.exists())
    async def test_failed_authorization_disconnects_and_does_not_save(self):
        backend = Backend(authorized=False)
        with self.assertRaises(Invalid): await login(Dialogs(self.source), path=self.vault, backend=backend)
        self.assertEqual(backend.calls[-1], 'disconnect')
        self.assertFalse(self.vault.exists())
    async def test_invalid_source_not_opened(self):
        backend = Backend()
        with self.assertRaises(Invalid): await login(Dialogs(self.root), path=self.vault, backend=backend)
        self.assertEqual(backend.calls, [])
    def test_create_new_session_and_no_post_login_in_actual_adapter(self):
        from desktop_login import DesktopBackend
        import inspect
        source = inspect.getsource(DesktopBackend.create)
        self.assertIn('flag=self.CreateNewSession', source)
        self.assertIn('session=self.StringSession()', source)
        self.assertIn('auto_post_login=False', source)
        self.assertIn('receive_updates=True', source)
        self.assertNotIn('UseCurrentSession', source)


if __name__ == '__main__': unittest.main()
