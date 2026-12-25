import os
import sys
import tempfile
import threading
import time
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
                        mock.patch.object(accounts, 'DEVIN_DIR', root / 'devin'),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
        os.environ.pop('ANTHROPIC_API_KEY', None)
        os.environ.pop('ANTHROPIC_AUTH_TOKEN', None)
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
        gateway = {'ANTHROPIC_BASE_URL': 'https://gw.example', 'ANTHROPIC_AUTH_TOKEN': 'gw-token123'}
        with mock.patch.dict(os.environ, gateway):
            self.assertEqual(self.names(), ['a', 'env'])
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
            'ANTHROPIC_AUTH_TOKEN': None, 'ANTHROPIC_BASE_URL': None,
            'ANTHROPIC_DEFAULT_OPUS_MODEL': None, 'ANTHROPIC_DEFAULT_SONNET_MODEL': None,
            'ANTHROPIC_DEFAULT_HAIKU_MODEL': None, 'ANTHROPIC_MODEL': None,
            'ANTHROPIC_SMALL_FAST_MODEL': None, 'CLAUDE_CODE_SUBAGENT_MODEL': None})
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
        self.assertIsNone(out['claude'][0]['limited_until_iso'])
        self.assertEqual(out['codex'], [])

    def test_describe_reset_time(self):
        now = datetime(2026, 12, 25, 10, 0, tzinfo=accounts.ZONE)
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        accounts.save_account('claude', 'b', token='tok-bbbbbbbb')
        today, tomorrow = now.replace(hour=13), now + timedelta(days=1, hours=3)
        accounts.mark_limited('claude', 'a', today, 'x')
        accounts.mark_limited('claude', 'b', tomorrow, 'x')
        a, b = accounts.describe(now)['claude']
        self.assertEqual((a['limited_until'], a['limited_until_iso']), ('13:00', today.isoformat()))
        self.assertEqual((b['limited_until'], b['limited_until_iso']), ('26 Des 13:00', tomorrow.isoformat()))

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


class DevinAccountTest(AccountsTestCase):
    def test_devin_requires_credentials(self):
        with self.assertRaises(ValueError):
            accounts.save_account('devin', 'd1')
        home = accounts.devin_home('d1')
        (home / 'devin').mkdir(parents=True)
        (home / 'devin' / 'credentials.toml').write_text('')
        accounts.save_account('devin', 'd1')
        self.assertEqual([a['name'] for a in accounts.list_accounts('devin')], ['d1'])
        accounts.delete_account('devin', 'd1')
        self.assertFalse(home.exists())

    def test_devin_env(self):
        self.assertEqual(accounts.account_env('devin', {'name': 'd1'}),
                         {'XDG_DATA_HOME': str(accounts.devin_home('d1'))})

    def test_devin_no_env_account(self):
        os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'envtoken123'
        self.assertEqual(accounts.list_accounts('devin'), [])
        self.assertEqual(accounts.describe()['devin'], [])


class LimitTest(unittest.TestCase):
    now = datetime(2026, 12, 25, 14, 0, tzinfo=accounts.ZONE)

    def test_codex_try_again_in(self):
        text = "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), or try again in 2 hours 13 minutes."
        self.assertEqual(accounts.detect_limit('codex', text, self.now), self.now + timedelta(hours=2, minutes=13))

    def test_codex_try_again_in_days(self):
        text = "You've hit your usage limit. Upgrade to Pro, or try again in 1 day 3 hours."
        self.assertEqual(accounts.detect_limit('codex', text, self.now), self.now + timedelta(hours=27))

    def test_claude_resets_pm(self):
        got = accounts.detect_limit('claude', "You've hit your limit \u00b7 resets 5pm (Asia/Jakarta)", self.now)
        self.assertEqual(got, datetime(2026, 12, 25, 17, 0, tzinfo=accounts.ZONE))

    def test_claude_reset_past_means_tomorrow(self):
        got = accounts.detect_limit('claude', 'Claude usage limit reached. Your limit will reset at 9am', self.now)
        self.assertEqual(got, datetime(2026, 12, 26, 9, 0, tzinfo=accounts.ZONE))

    def test_claude_epoch(self):
        got = accounts.detect_limit('claude', 'Claude AI usage limit reached|1767240000', self.now)
        self.assertEqual(got, datetime.fromtimestamp(1767240000, accounts.ZONE))

    def test_unparsed_reset_defaults_5h(self):
        got = accounts.detect_limit('codex', "You've hit your usage limit.", self.now)
        self.assertEqual(got, self.now + timedelta(hours=5))

    def test_only_tail_counts(self):
        text = "You've hit your usage limit. Try again in 2 hours." + 'x' * 5000
        self.assertIsNone(accounts.detect_limit('codex', text, self.now))

    def test_codex_last_try_again_wins(self):
        text = ("You've hit your usage limit. Try again in 2 hours.\n"
                "You've hit your usage limit. Try again in 45 minutes.")
        self.assertEqual(accounts.detect_limit('codex', text, self.now), self.now + timedelta(minutes=45))

    def test_claude_limit_variants(self):
        for text in ("You've hit your weekly limit", '5-hour limit reached \u2219 resets 3pm',
                     'limit reached \u00b7 resets 5pm', "You've hit your limit \u00b7 resets 5pm (Asia/Jakarta)",
                     'Claude usage limit reached. Your limit will reset at 9am',
                     'Claude AI usage limit reached|1767240000'):
            with self.subTest(text=text):
                self.assertIsNotNone(accounts.detect_limit('claude', text, self.now))
        self.assertEqual(accounts.detect_limit('claude', '5-hour limit reached \u2219 resets 3pm', self.now),
                         datetime(2026, 12, 25, 15, 0, tzinfo=accounts.ZONE))
        for text in ('Hit the rate limit for tool calls, retrying', 'Error: render failed'):
            with self.subTest(text=text):
                self.assertIsNone(accounts.detect_limit('claude', text, self.now))

    def test_other_failure(self):
        self.assertIsNone(accounts.detect_limit('codex', 'Error: render failed', self.now))
        self.assertIsNone(accounts.detect_limit('codex', "You've hit your limit \u00b7 resets 5pm", self.now))

    def test_devin_limit_patterns(self):
        for text in ('You are out of ACUs', 'Error: out of credits for this billing period',
                     'Usage limit reached for your plan', 'quota exceeded'):
            with self.subTest(text=text):
                self.assertEqual(accounts.detect_limit('devin', text, self.now), self.now + timedelta(hours=5))
        self.assertIsNone(accounts.detect_limit('devin', 'Error: render failed', self.now))

    def test_devin_message_not_codex_limit(self):
        self.assertIsNone(accounts.detect_limit('codex', 'You are out of ACUs', self.now))

    def test_malformed_reset_defaults_5h(self):
        got = accounts.detect_limit('claude', "You've hit your limit \u00b7 resets 5:99pm", self.now)
        self.assertEqual(got, self.now + timedelta(hours=5))


class FallbackTest(AccountsTestCase):
    def run_fallback(self, agent, results):
        """Run with a fake attempt that returns scripted results per account name (None for no account)."""
        calls, notes = [], []

        def attempt(account, env):
            name = account['name'] if account else None
            calls.append((name, env))
            return results[name]

        code = accounts.run_with_fallback(agent, attempt, notes.append, now=lambda: self.now)
        return code, calls, notes

    def two_claude(self):
        accounts.save_account('claude', 'a', token='tok-aaaaaaaa')
        accounts.save_account('claude', 'b', token='tok-bbbbbbbb')

    def limited(self, name, agent='claude'):
        return next(a for a in accounts.list_accounts(agent, self.now) if a['name'] == name)['limited_until']

    def test_no_accounts_single_attempt(self):
        code, calls, _ = self.run_fallback('codex', {None: (3, 'boom')})
        self.assertEqual((code, calls), (3, [(None, {})]))

    def test_no_accounts_limit_raises(self):
        with self.assertRaises(accounts.AllLimited) as caught:
            self.run_fallback('codex', {None: (1, "You've hit your usage limit. Try again in 2 hours.")})
        until = (self.now + timedelta(hours=2)).strftime('%H:%M')
        self.assertEqual(str(caught.exception), f'Semua akun codex kena limit; paling cepat reset {until}')
        self.assertEqual(accounts.list_accounts('codex', self.now), [])

    def test_no_accounts_other_failure_returns_code(self):
        code, calls, _ = self.run_fallback('codex', {None: (1, 'render failed')})
        self.assertEqual((code, calls), (1, [(None, {})]))

    def test_switch_on_limit(self):
        self.two_claude()
        code, calls, notes = self.run_fallback('claude', {'a': (1, "You've hit your limit \u00b7 resets 5pm"),
                                                          'b': (0, '')})
        self.assertEqual(code, 0)
        self.assertEqual([name for name, _ in calls], ['a', 'b'])
        self.assertEqual(calls[1][1]['CLAUDE_CODE_OAUTH_TOKEN'], 'tok-bbbbbbbb')
        self.assertIsNotNone(self.limited('a'))
        self.assertIn('Account: b', notes)
        self.assertTrue(any(n.startswith('Akun a kena limit sampai ') for n in notes))

    def test_non_limit_failure_no_switch(self):
        self.two_claude()
        code, calls, _ = self.run_fallback('claude', {'a': (1, 'render failed'), 'b': (0, '')})
        self.assertEqual(code, 1)
        self.assertEqual([name for name, _ in calls], ['a'])
        self.assertIsNone(self.limited('a'))

    def test_all_limited(self):
        self.two_claude()
        limit = (1, "You've hit your limit \u00b7 resets 5pm")
        with self.assertRaises(accounts.AllLimited) as caught:
            self.run_fallback('claude', {'a': limit, 'b': limit})
        self.assertTrue(str(caught.exception).startswith('Semua akun claude kena limit'))

    def test_skips_already_limited(self):
        self.two_claude()
        accounts.mark_limited('claude', 'a', self.now + timedelta(hours=1), 'x')
        _, calls, _ = self.run_fallback('claude', {'a': (0, ''), 'b': (0, '')})
        self.assertEqual(calls[0][0], 'b')


class LastResortTest(AccountsTestCase):
    CODEX_LIMIT = (1, "You've hit your usage limit. Try again in 2 hours.")
    DEVIN_LIMIT = (1, 'You are out of ACUs')

    def save(self, agent, name):
        if agent == 'codex':
            home = accounts.codex_home(name)
            home.mkdir(parents=True)
            (home / 'auth.json').write_text('{}')
        else:
            (accounts.devin_home(name) / 'devin').mkdir(parents=True)
            (accounts.devin_home(name) / 'devin' / 'credentials.toml').write_text('')
        accounts.save_account(agent, name)

    def run_last_resort(self, agent, results):
        """Fake attempts per agent with scripted results per account name; returns result, calls and notes."""
        calls, notes = [], []

        def make_attempt(which):
            def attempt(account, env):
                name = account['name'] if account else None
                calls.append((which, name))
                return results[which][name]
            return attempt

        result = accounts.run_with_last_resort(agent, make_attempt, notes.append, now=lambda: self.now)
        return result, calls, notes

    def test_codex_limited_falls_to_devin(self):
        self.save('codex', 'a')
        self.save('devin', 'd1')
        result, calls, notes = self.run_last_resort('codex', {'codex': {'a': self.CODEX_LIMIT},
                                                              'devin': {'d1': (0, '')}})
        self.assertEqual(result, ('devin', 0))
        self.assertEqual(calls, [('codex', 'a'), ('devin', 'd1')])
        self.assertIn('Semua akun codex kena limit, pindah ke Devin', notes)

    def test_codex_without_accounts_limited_falls_to_devin(self):
        self.save('devin', 'd1')
        result, calls, notes = self.run_last_resort('codex', {'codex': {None: self.CODEX_LIMIT},
                                                              'devin': {'d1': (0, '')}})
        self.assertEqual(result, ('devin', 0))
        self.assertEqual(calls, [('codex', None), ('devin', 'd1')])
        self.assertIn('Semua akun codex kena limit, pindah ke Devin', notes)

    def test_no_devin_account_same_error(self):
        self.save('codex', 'a')
        with self.assertRaises(accounts.AllLimited) as caught:
            self.run_last_resort('codex', {'codex': {'a': self.CODEX_LIMIT}})
        with self.assertRaises(accounts.AllLimited) as alone:
            accounts.run_with_fallback('codex', lambda account, env: self.CODEX_LIMIT, lambda line: None,
                                       now=lambda: self.now)
        self.assertEqual(str(caught.exception), str(alone.exception))
        self.assertTrue(str(caught.exception).startswith('Semua akun codex kena limit'))

    def test_no_devin_account_no_note(self):
        self.save('codex', 'a')
        notes = []
        with self.assertRaises(accounts.AllLimited):
            accounts.run_with_last_resort('codex', lambda agent: lambda account, env: self.CODEX_LIMIT,
                                          notes.append, now=lambda: self.now)
        self.assertFalse(any('Devin' in n for n in notes))

    def test_devin_also_limited(self):
        self.save('codex', 'a')
        self.save('devin', 'd1')
        with self.assertRaises(accounts.AllLimited) as caught:
            self.run_last_resort('codex', {'codex': {'a': self.CODEX_LIMIT}, 'devin': {'d1': self.DEVIN_LIMIT}})
        self.assertIn('Semua akun codex kena limit', str(caught.exception))
        self.assertIn('Semua akun devin kena limit', str(caught.exception))

    def test_non_limit_failure_no_devin(self):
        self.save('codex', 'a')
        self.save('devin', 'd1')
        result, calls, notes = self.run_last_resort('codex', {'codex': {'a': (1, 'render failed')},
                                                              'devin': {'d1': (0, '')}})
        self.assertEqual(result, ('codex', 1))
        self.assertEqual(calls, [('codex', 'a')])
        self.assertFalse(any('Devin' in n for n in notes))

    def test_devin_run_no_further_fallback(self):
        self.save('devin', 'd1')
        with self.assertRaises(accounts.AllLimited) as caught:
            self.run_last_resort('devin', {'devin': {'d1': self.DEVIN_LIMIT}})
        self.assertTrue(str(caught.exception).startswith('Semua akun devin kena limit'))
        self.assertNotIn('codex', str(caught.exception))
        self.assertNotIn('claude', str(caught.exception))


class LoginTest(AccountsTestCase):
    def fake(self, body):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'codex'
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)
        return str(path)

    def names(self):
        return [a['name'] for a in accounts.list_accounts('codex')]

    def test_login_success(self):
        fake = self.fake('echo "Open https://auth.openai.com/codex/device and enter ABCD-12345"\n'
                         'echo \'{}\' > "$CODEX_HOME/auth.json"\n')
        self.assertEqual(accounts.login_codex('main', 'Utama', codex=fake), 0)
        self.assertEqual(self.names(), ['main'])

    def test_login_failure_cleans_up(self):
        self.assertNotEqual(accounts.login_codex('main', codex=self.fake('exit 1\n')), 0)
        self.assertFalse(accounts.codex_home('main').exists())
        self.assertEqual(self.names(), [])
        ok = self.fake('echo \'{}\' > "$CODEX_HOME/auth.json"\n')
        self.assertEqual(accounts.login_codex('main', codex=ok), 0)
        self.assertEqual(self.names(), ['main'])

    def test_login_exit0_without_auth_file(self):
        self.assertNotEqual(accounts.login_codex('main', codex=self.fake('exit 0\n')), 0)
        self.assertFalse(accounts.codex_home('main').exists())
        self.assertEqual(self.names(), [])

    def test_login_existing_name(self):
        ok = self.fake('echo \'{}\' > "$CODEX_HOME/auth.json"\n')
        accounts.login_codex('main', codex=ok)
        with self.assertRaises(ValueError):
            accounts.login_codex('main', codex=ok)


class DevinLoginTest(AccountsTestCase):
    FAKE = ('#!/bin/sh\n'
            'echo "Visit https://app.devin.ai/auth/cli/continue?state=x to sign in, then copy the code and paste it below."\n'
            '[ -t 0 ] || { echo "Error: Failed to read code - user canceled"; exit 1; }\n'
            'read code\n'
            'if [ "$code" = GOOD ]; then\n'
            '  mkdir -p "$XDG_DATA_HOME/devin" && echo "token = 1" > "$XDG_DATA_HOME/devin/credentials.toml"\n'
            '  exit 0\n'
            'fi\n'
            'echo "Error: invalid code"\n'
            'exit 1\n')

    def setUp(self):
        super().setUp()
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'devin'
        path.write_text(self.FAKE)
        path.chmod(0o755)
        self.devin = str(path)
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'out.log'
        self.tmpdir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(accounts.tempfile, 'gettempdir', return_value=str(self.tmpdir)))

    def names(self):
        return [a['name'] for a in accounts.list_accounts('devin')]

    def start(self, name, **kwargs):
        """Run login_devin in a thread with stdout/stderr (ours and the child's) captured to self.out."""
        result = {}

        def run():
            result['code'] = accounts.login_devin(name, devin=self.devin, **kwargs)

        sys.stdout.flush()
        sys.stderr.flush()
        saved = os.dup(1), os.dup(2)
        with open(self.out, 'wb') as f:
            os.dup2(f.fileno(), 1)
            os.dup2(f.fileno(), 2)

        def restore():
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])

        thread = threading.Thread(target=run)
        thread.start()
        return thread, result, restore

    def finish(self, thread, restore, limit=10):
        thread.join(limit)
        restore()
        self.assertFalse(thread.is_alive(), 'login did not finish')

    def wait_for_pipe(self, name):
        pipe = accounts.login_code_pipe(name)
        for _ in range(200):
            if pipe.exists():
                return
            time.sleep(0.02)
        self.fail('login code pipe never appeared')

    def test_devin_login_success(self):
        thread, result, restore = self.start('d1', label='Devin satu')
        try:
            self.wait_for_pipe('d1')
            accounts.submit_login_code('d1', ' GOOD ')
        finally:
            self.finish(thread, restore)
        self.assertEqual(result['code'], 0)
        self.assertEqual(self.names(), ['d1'])
        self.assertFalse(accounts.login_code_pipe('d1').exists())
        self.assertTrue((accounts.devin_home('d1') / 'devin' / 'credentials.toml').is_file())
        log = self.out.read_text()
        self.assertIn('https://app.devin.ai/auth/cli/continue', log)
        self.assertNotIn('GOOD', log)

    def test_devin_login_bad_code_cleans_up(self):
        thread, result, restore = self.start('d1')
        try:
            self.wait_for_pipe('d1')
            accounts.submit_login_code('d1', 'BAD')
        finally:
            self.finish(thread, restore)
        self.assertNotEqual(result['code'], 0)
        self.assertFalse(accounts.devin_home('d1').exists())
        self.assertEqual(self.names(), [])
        self.assertNotIn('BAD', self.out.read_text().replace('Error: invalid code', ''))

    def test_devin_login_timeout(self):
        started = time.monotonic()
        thread, result, restore = self.start('d1', timeout=1)
        self.finish(thread, restore, limit=8)
        self.assertLess(time.monotonic() - started, 5)
        self.assertNotEqual(result['code'], 0)
        self.assertFalse(accounts.devin_home('d1').exists())
        self.assertEqual(self.names(), [])
        self.assertIn('Login Devin dibatalkan: waktu habis', self.out.read_text())

    def test_devin_login_existing_name(self):
        home = accounts.devin_home('d1') / 'devin'
        home.mkdir(parents=True)
        (home / 'credentials.toml').write_text('token = 1\n')
        accounts.save_account('devin', 'd1')
        with self.assertRaises(ValueError):
            accounts.login_devin('d1', devin=self.devin, timeout=1)
        self.assertTrue((home / 'credentials.toml').is_file())

    def test_login_pipe_is_container_local(self):
        pipe = accounts.login_code_pipe('d1')
        self.assertEqual(pipe, self.tmpdir / 'devin-login' / 'd1.fifo')
        self.assertFalse(str(pipe).startswith(str(accounts.DEVIN_DIR)))

    def test_login_leaves_no_fifo_and_dir_is_private(self):
        thread, result, restore = self.start('d1')
        try:
            self.wait_for_pipe('d1')
            self.assertEqual((self.tmpdir / 'devin-login').stat().st_mode & 0o777, 0o700)
            accounts.submit_login_code('d1', 'BAD')
        finally:
            self.finish(thread, restore)
        self.assertEqual(list((self.tmpdir / 'devin-login').iterdir()), [])

    def test_submit_without_waiting_login(self):
        with self.assertRaisesRegex(ValueError, 'Tidak ada login Devin yang menunggu kode'):
            accounts.submit_login_code('nobody', 'X')

    def test_submit_rejects_bad_code(self):
        for code in ('a b', '', '   ', 'x' * 201):
            with self.assertRaisesRegex(ValueError, '^Kode tidak valid$'):
                accounts.submit_login_code('nobody', code)


if __name__ == '__main__':
    unittest.main()
