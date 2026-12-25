import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import accounts  # noqa: E402
import order  # noqa: E402
import store  # noqa: E402


def row(name, kind='agent', model=''):
    return {'kind': kind, 'name': name, 'model': model}


class OrderTestCase(unittest.TestCase):
    """Temp database and agent dirs; no developer shell token or .env value leaks in."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for patcher in (mock.patch.object(store, 'DB', root / 'studio.db'),
                        mock.patch.object(store, '_ready', False),
                        mock.patch.object(store, 'dotenv', lambda key: ''),
                        mock.patch.object(accounts, 'CODEX_DIR', root / 'codex'),
                        mock.patch.object(accounts, 'DEVIN_DIR', root / 'devin'),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for key in ('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'AUTOMATION_AGENT'):
            os.environ.pop(key, None)
        self.now = datetime(2026, 12, 25, 10, 0, tzinfo=accounts.ZONE)

    def save_account(self, agent, name):
        if agent == 'codex':
            home = accounts.codex_home(name)
            home.mkdir(parents=True)
            (home / 'auth.json').write_text('{}')
            accounts.save_account('codex', name)
        elif agent == 'devin':
            (accounts.devin_home(name) / 'devin').mkdir(parents=True)
            (accounts.devin_home(name) / 'devin' / 'credentials.toml').write_text('')
            accounts.save_account('devin', name)
        else:
            accounts.save_account('claude', name, token='tok-' + name * 8)

    def save_provider(self, name, models=('m1', 'm2')):
        store.save_provider(name, {'type': 'openai', 'base_url': 'https://api.example.com/v1',
                                   'api_key': 'sk-test-key', 'models': list(models)})

    def mark_own(self, r, hours):
        order.mark(r, self.now + timedelta(hours=hours), 'limit')


class StorageTest(OrderTestCase):
    def test_default_order(self):
        self.assertEqual(order.default_order(), [row('codex'), row('devin')])
        os.environ['AUTOMATION_AGENT'] = 'claude'
        self.assertEqual(order.default_order(), [row('claude'), row('devin')])
        os.environ['AUTOMATION_AGENT'] = 'opencode'
        self.assertEqual(order.default_order(), [row('opencode')])
        self.assertEqual(order.load(), ([row('opencode')], False))

    def test_save_validates(self):
        self.save_provider('gw')
        cases = [([], 'Urutan provider kosong'),
                 ([row('gpt')], 'Provider tidak dikenal: gpt'),
                 ([row('gone', 'provider')], 'Provider tidak dikenal: gone'),
                 ([row('codex'), row('codex', model='o3')], 'Provider ganda: codex'),
                 ([row('codex', model='bad model')], 'Nama model tidak valid'),
                 ([row('gw', 'provider', 'm9')], 'Model tidak terdaftar di provider gw')]
        for rows, message in cases:
            with self.subTest(message=message), self.assertRaises(ValueError) as caught:
                order.save(rows)
            self.assertEqual(str(caught.exception), message)
        saved = order.save([{'kind': 'agent', 'name': 'claude', 'model': ' opus ', 'extra': 1},
                            row('gw', 'provider', 'm2'), row('codex', model='any-model.5')])
        expected = [row('claude', model='opus'), row('gw', 'provider', 'm2'), row('codex', model='any-model.5')]
        self.assertEqual(saved, expected)
        self.assertEqual(order.load(), (expected, False))

    def test_kind_separates_same_name(self):
        self.save_provider('claude')
        rows = [row('claude', 'provider'), row('claude')]
        self.assertEqual(order.save(rows), rows)
        self.assertEqual([order.label(r) for r in order.load()[0]], ['claude (default)', 'claude (default)'])

    def test_deleted_provider_dropped_then_default(self):
        self.save_provider('gw')
        self.save_provider('other')
        order.save([row('gw', 'provider'), row('other', 'provider', 'm1')])
        store.delete_provider('gw')
        self.assertEqual(order.load(), ([row('other', 'provider', 'm1')], False))
        store.delete_provider('other')
        self.assertEqual(order.load(), ([row('codex'), row('devin')], True))
        self.assertIs(order.describe(self.now)['default'], True)

    def test_saved_not_a_list_is_nothing_saved(self):
        for text in ('5', 'null', '{"kind": "agent"}', '"codex"'):
            with self.subTest(text=text):
                with store.connect(write=True) as con:
                    con.execute('INSERT INTO settings (key, value) VALUES (?, ?) '
                                'ON CONFLICT(key) DO UPDATE SET value = excluded.value', (order.KEY, text))
                self.assertEqual(order.load(), ([row('codex'), row('devin')], False))

    def test_label(self):
        self.assertEqual(order.label(row('claude', model='opus')), 'claude (opus)')
        self.assertEqual(order.label(row('gw', 'provider')), 'gw (default)')


class StatusTest(OrderTestCase):
    def test_expired_mark_usable(self):
        self.save_provider('gw')
        gw = row('gw', 'provider')
        self.mark_own(gw, 1)
        limited = order.status(gw, self.now)
        self.assertEqual((limited['state'], limited['until']), ('limit', '11:00'))
        self.assertEqual(limited['until_iso'], (self.now + timedelta(hours=1)).isoformat())
        later = order.status(gw, self.now + timedelta(hours=2))
        self.assertEqual(later, {'state': 'siap', 'reason': '', 'until': None, 'until_iso': None})

    def test_status_unusable(self):
        devin = order.status(row('devin'), self.now)
        self.assertEqual((devin['state'], devin['reason']), ('tidak bisa dipakai', 'belum ada akun Devin'))
        claude = order.status(row('claude'), self.now)
        self.assertEqual((claude['state'], claude['reason']), ('tidak bisa dipakai', 'belum ada akun Claude'))
        os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'envtoken123'
        self.assertEqual(order.status(row('claude'), self.now)['state'], 'siap')
        self.assertEqual(order.status(row('opencode'), self.now)['state'], 'siap')
        self.assertEqual(order.status(row('codex'), self.now)['state'], 'siap')

    def test_agent_limited_when_every_account_limited(self):
        self.save_account('claude', 'a')
        self.save_account('claude', 'b')
        accounts.mark_limited('claude', 'a', self.now + timedelta(hours=3), 'x')
        self.assertEqual(order.status(row('claude'), self.now)['state'], 'siap')
        accounts.mark_limited('claude', 'b', self.now + timedelta(hours=2), 'x')
        self.assertEqual(order.status(row('claude'), self.now)['until'], '12:00')

    def test_codex_host_mark(self):
        codex = row('codex')
        self.assertEqual(order.limit_key(codex), ('codex', 'host'))
        self.mark_own(codex, 1)
        self.assertEqual(order.status(codex, self.now)['state'], 'limit')
        self.save_account('codex', 'one')
        self.assertIsNone(order.limit_key(codex))
        self.assertEqual(order.status(codex, self.now)['state'], 'siap')
        self.assertEqual(order.limit_key(row('opencode')), ('opencode', 'default'))
        self.assertEqual(order.limit_key(row('gw', 'provider')), ('provider', 'gw'))
        self.assertIsNone(order.limit_key(row('claude')))

    def test_clear(self):
        self.save_provider('gw')
        gw, opencode = row('gw', 'provider'), row('opencode')
        self.mark_own(gw, 1)
        self.mark_own(opencode, 1)
        order.clear('provider', 'gw')
        order.clear('agent', 'opencode')
        self.assertEqual(order.status(gw, self.now)['state'], 'siap')
        self.assertEqual(order.status(opencode, self.now)['state'], 'siap')
        with self.assertRaises(ValueError):
            order.clear('agent', 'codex')

    def test_describe(self):
        self.save_provider('gw')
        order.save([row('devin'), row('gw', 'provider', 'm2'), row('codex')])
        self.mark_own(row('gw', 'provider'), 1)
        out = order.describe(self.now)
        self.assertEqual([(r['label'], r['state']) for r in out['rows']],
                         [('devin (default)', 'tidak bisa dipakai'), ('gw (m2)', 'limit'), ('codex (default)', 'siap')])
        self.assertEqual((out['first'], out['default']), ('codex (default)', False))
        self.assertNotIn('api_key', str(out))


class DetectTest(OrderTestCase):
    def test_generic_limit_only_in_tail(self):
        gw = row('gw', 'provider')
        self.assertIsNone(order.detect(gw, 'opencode', '429 Too Many Requests\n' + 'x' * 5000, self.now))
        self.assertEqual(order.detect(gw, 'opencode', 'x' * 5000 + '\nError: rate limit exceeded', self.now),
                         self.now + accounts.DEFAULT_RESET)
        self.assertIsNotNone(order.detect(row('opencode'), 'opencode', 'HTTP 429', self.now))
        self.assertIsNotNone(order.detect(gw, 'claude', 'Credit balance is too low', self.now))

    def test_bare_429_is_not_a_limit(self):
        gw = row('gw', 'provider')
        self.assertIsNone(order.detect(gw, 'opencode', 'rendered 429 frames', self.now))
        for text in ('HTTP 429 Too Many Requests', 'Error code: 429'):
            self.assertIsNotNone(order.detect(gw, 'opencode', text, self.now), text)

    def test_delete_provider_clears_its_limit_mark(self):
        self.save_provider('gw')
        order.mark(row('gw', 'provider'), self.now + accounts.DEFAULT_RESET, 'limit')
        with store.connect() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM account_limits').fetchone()[0], 1)
        store.delete_provider('gw')
        with store.connect() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM account_limits').fetchone()[0], 0)

    def test_generic_limit_not_for_subscription_agents(self):
        self.assertIsNone(order.detect(row('codex'), 'codex', 'rate limit exceeded', self.now))
        self.assertIsNotNone(order.detect(row('codex'), 'codex', "You've hit your usage limit", self.now))

    def test_generic_limit_reset_from_message(self):
        until = order.detect(row('gw', 'provider'), 'claude', 'rate limit reached, resets 5pm', self.now)
        self.assertEqual(until, self.now.replace(hour=17))


class RunSingleTest(OrderTestCase):
    def test_run_single_marks_custom(self):
        self.save_provider('gw')
        gw = row('gw', 'provider')
        calls = []

        def attempt(result):
            def run(account, env):
                calls.append((account, env))
                return result
            return run

        with self.assertRaises(accounts.AllLimited) as caught:
            order.run_single(gw, 'opencode', attempt((1, 'Error: insufficient credits')), now=lambda: self.now)
        self.assertEqual(str(caught.exception), 'gw kena limit')
        self.assertEqual(calls, [(None, {})])
        self.assertEqual(order.status(gw, self.now)['until'], '15:00')
        order.clear('provider', 'gw')
        self.assertEqual(order.run_single(gw, 'opencode', attempt((1, 'render failed')), now=lambda: self.now), 1)
        self.assertEqual(order.status(gw, self.now)['state'], 'siap')
        self.assertEqual(order.run_single(gw, 'opencode', attempt((0, '429')), now=lambda: self.now), 0)


class RunOrderTest(OrderTestCase):
    def run_order(self, rows, results):
        """results: row name -> exit code, or an exception to raise. Returns result, called names and notes."""
        calls, notes = [], []

        def run_row(r):
            calls.append(r['name'])
            outcome = results[r['name']]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        result = order.run_order(rows, run_row, notes.append, now=lambda: self.now)
        return result, calls, notes

    def test_run_order_moves_on_limit(self):
        self.save_account('claude', 'a')
        rows = [row('codex'), row('claude')]
        result, calls, notes = self.run_order(rows, {'codex': accounts.AllLimited('x'), 'claude': 0})
        self.assertEqual(result, (rows[1], 0))
        self.assertEqual(calls, ['codex', 'claude'])
        self.assertIn('Semua akun codex kena limit, pindah ke claude (default)', notes)

    def test_custom_switch_line(self):
        self.save_provider('gw')
        rows = [row('gw', 'provider'), row('opencode', model='x/y')]
        result, _, notes = self.run_order(rows, {'gw': accounts.AllLimited('x'), 'opencode': 0})
        self.assertEqual(result, (rows[1], 0))
        self.assertEqual(notes, ['gw kena limit, pindah ke opencode (x/y)'])

    def test_non_limit_failure_stops(self):
        rows = [row('codex'), row('opencode')]
        result, calls, _ = self.run_order(rows, {'codex': 1, 'opencode': 0})
        self.assertEqual(result, (rows[0], 1))
        self.assertEqual(calls, ['codex'])

    def test_skip_limited_row(self):
        rows = [row('opencode'), row('devin'), row('codex')]
        self.mark_own(rows[0], 1)
        result, calls, notes = self.run_order(rows, {'opencode': 0, 'codex': 0})
        self.assertEqual(result, (rows[2], 0))
        self.assertEqual(calls, ['codex'])
        self.assertEqual(notes, ['Lewati opencode (default): limit sampai 11:00',
                                 'Lewati devin (default): belum ada akun Devin'])

    def test_all_limited_message(self):
        with self.assertRaises(accounts.AllLimited) as caught:
            self.run_order([row('devin')], {})
        self.assertEqual(str(caught.exception), 'Tidak ada provider yang bisa dipakai')
        self.save_provider('gw')
        rows = [row('opencode'), row('gw', 'provider'), row('devin')]
        self.mark_own(rows[0], 3)

        def gw_limited():
            self.mark_own(rows[1], 1)  # as run_single does
            raise accounts.AllLimited('gw kena limit')

        with self.assertRaises(accounts.AllLimited) as caught:
            order.run_order(rows, lambda r: gw_limited(), lambda line: None, now=lambda: self.now)
        self.assertEqual(str(caught.exception), 'Semua provider kena limit; paling cepat reset 11:00')

    def test_all_limited_message_other_day(self):
        rows = [row('opencode')]
        self.mark_own(rows[0], 20)  # 06:00 tomorrow
        with self.assertRaises(accounts.AllLimited) as caught:
            order.run_order(rows, lambda r: 0, lambda line: None, now=lambda: self.now)
        self.assertEqual(str(caught.exception), 'Semua provider kena limit; paling cepat reset 26 Des 06:00')


if __name__ == '__main__':
    unittest.main()
