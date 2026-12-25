import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import accounts  # noqa: E402
import store  # noqa: E402


class AccountsTestCase(unittest.TestCase):
    """Temp database and codex dir; a developer shell token must not add the implicit env account."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for patcher in (mock.patch.object(store, 'DB', root / 'studio.db'),
                        mock.patch.object(store, '_ready', False),
                        mock.patch.object(accounts, 'CODEX_DIR', root / 'codex'),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
        os.environ.pop('ANTHROPIC_API_KEY', None)
        self.now = datetime.now(accounts.ZONE)


class StorageTest(AccountsTestCase):
    def names(self, agent='claude'):
        return [a['name'] for a in accounts.list_accounts(agent)]

    def test_order_and_pick(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        accounts.save_account('claude', 'b', token='tok-bbbbbbbb')
        self.assertEqual(accounts.pick('claude')['name'], 'a')
        accounts.mark_limited('claude', 'a', self.now + timedelta(hours=1), 'x')
        self.assertEqual(accounts.pick('claude')['name'], 'b')
        self.assertEqual(accounts.pick('claude', exclude={'b'}), None)
        self.assertEqual(accounts.pick('claude', now=self.now + timedelta(hours=2))['name'], 'a')

    def test_reorder(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        accounts.save_account('claude', 'b', token='tok-bbbbbbbb')
        accounts.reorder('claude', ['b', 'a'])
        self.assertEqual(self.names(), ['b', 'a'])
        with self.assertRaises(ValueError):
            accounts.reorder('claude', ['a'])

    def test_env_account_last(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        self.assertEqual(self.names(), ['a'])
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_OAUTH_TOKEN': 'envtoken123'}):
            last = accounts.list_accounts('claude')[-1]
            self.assertEqual(last['name'], 'env')
            self.assertIs(last['implicit'], True)
        with self.assertRaises(ValueError):
            accounts.save_account('claude', 'env', token='t' * 10)

    def test_delete_clears_limit(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        accounts.mark_limited('claude', 'a', self.now + timedelta(hours=1), 'x')
        accounts.delete_account('claude', 'a')
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        self.assertIsNone(accounts.list_accounts('claude')[0]['limited_until'])

    def test_codex_requires_auth_file(self):
        with self.assertRaises(ValueError):
            accounts.save_account('codex', 'one')
        home = accounts.codex_home('one')
        home.mkdir(parents=True)
        (home / 'auth.json').write_text('{}')
        accounts.save_account('codex', 'one')
        self.assertEqual(self.names('codex'), ['one'])
        accounts.delete_account('codex', 'one')
        self.assertFalse(home.exists())

    def test_claude_env_strips_api_keys(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        saved = accounts.list_accounts('claude')[0]
        self.assertEqual(accounts.account_env('claude', saved), {
            'CLAUDE_CODE_OAUTH_TOKEN': 'tok-aaaaaaaa', 'ANTHROPIC_API_KEY': None,
            'ANTHROPIC_AUTH_TOKEN': None, 'ANTHROPIC_BASE_URL': None})
        with mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-envkey123'}):
            env = accounts.list_accounts('claude')[-1]
            self.assertEqual(accounts.account_env('claude', env), {})
        self.assertEqual(accounts.account_env('codex', {'name': 'one'}),
                         {'CODEX_HOME': str(accounts.codex_home('one'))})

    def test_describe_hides_token(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        out = accounts.describe()
        self.assertTrue(all('token' not in a for rows in out.values() for a in rows))
        self.assertEqual(out['claude'][0]['hint'], '••••aaaa')
        self.assertIsNone(out['claude'][0]['limited_until'])
        self.assertEqual(out['codex'], [])

    def test_earliest_reset_and_update_keeps_token(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        accounts.save_account('claude', 'a', label='Utama')
        saved = accounts.list_accounts('claude')[0]
        self.assertEqual((saved['label'], saved['token']), ('Utama', 'tok-aaaaaaaa'))
        self.assertIsNone(accounts.earliest_reset('claude'))
        until = self.now + timedelta(hours=3)
        accounts.mark_limited('claude', 'a', until, 'x')
        self.assertEqual(accounts.earliest_reset('claude'), until)
        accounts.clear_limit('claude', 'a')
        self.assertIsNone(accounts.earliest_reset('claude'))


if __name__ == '__main__':
    unittest.main()
