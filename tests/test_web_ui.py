import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import accounts  # noqa: E402
import order  # noqa: E402
import store  # noqa: E402
import web_ui  # noqa: E402

# Recorded from codex 0.180.0 `login --device-auth`, colour codes included.
CODEX_LOGIN = ('\nWelcome to Codex [v0.180.0]\n'
               '\x1b[1m1. Open this link in your browser and sign in to your account\x1b[0m\n'
               '   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n'
               '\x1b[1m2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n'
               '   \x1b[94mL1VC-INZ9M\x1b[0m\n')
# Same line as `devin auth login --force-manual-token-flow` prints, with colour codes added.
DEVIN_LOGIN = ('\x1b[1mVisit \x1b[4mhttps://app.devin.ai/auth/cli/continue?state=abc123&port=0\x1b[0m '
               'to sign in, then copy the code and paste it below.\n')


class AccountLoginStatusTest(unittest.TestCase):
    """account_login_status reads the latest agent-login job from a temp jobs file and log."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for patcher in (mock.patch.object(web_ui, 'ROOT', self.root),
                        mock.patch.object(web_ui, 'JOBS', self.root / 'jobs.json')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_job(self, log_text, agent='codex'):
        (self.root / f'{agent}-a.log').write_text(
            f'$ python3 -u scripts/accounts.py login-{agent} --name a\n' + log_text, encoding='utf-8')
        # Our own pid counts as alive, so a log without the exit mark reads as running.
        job = {'id': 'agent-login-1', 'kind': 'agent-login', 'pid': os.getpid(), 'run': web_ui.RUN_ID,
               'log': f'{agent}-a.log', 'offset': 0, 'agent': agent, 'account': 'a'}
        (self.root / 'jobs.json').write_text(json.dumps([job]), encoding='utf-8')

    def test_no_job(self):
        self.assertIsNone(web_ui.account_login_status())

    def test_running_shows_url_and_code(self):
        self.add_job(CODEX_LOGIN)
        status = web_ui.account_login_status()
        self.assertEqual(status['status'], 'running')
        self.assertEqual(status['account'], 'a')
        self.assertEqual(status['url'], 'https://auth.openai.com/codex/device')
        self.assertEqual(status['code'], 'L1VC-INZ9M')
        self.assertNotIn('\x1b', status['log'])

    def test_finished_hides_url_and_code(self):
        self.add_job(CODEX_LOGIN + f'{web_ui.EXIT_MARK} 0\n')
        status = web_ui.account_login_status()
        self.assertEqual(status['status'], 'done')
        self.assertIsNone(status['url'])
        self.assertIsNone(status['code'])

    def test_devin_login_status_url(self):
        self.add_job(DEVIN_LOGIN, agent='devin')
        status = web_ui.account_login_status()
        self.assertEqual(status['status'], 'running')
        self.assertEqual(status['agent'], 'devin')
        self.assertTrue(status['url'].startswith('https://app.devin.ai/auth/cli/continue'))
        self.assertNotIn('\x1b', status['url'])
        self.assertIsNone(status['code'])

    def test_start_login_rejects_unknown_agent(self):
        # Rejected before any account lookup or job start.
        with mock.patch.object(web_ui, 'start_job', side_effect=AssertionError('job started')), \
                mock.patch.object(web_ui.accounts, 'list_accounts', side_effect=AssertionError('accounts read')), \
                self.assertRaises(ValueError):
            web_ui.start_account_login({'agent': 'claude', 'name': 'a', 'label': ''})


class LoginCodeRouteTest(unittest.TestCase):
    def post(self):
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.error
        import urllib.request
        server = ThreadingHTTPServer(('127.0.0.1', 0), web_ui.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host = f'127.0.0.1:{server.server_address[1]}'
        req = urllib.request.Request(f'http://{host}/api/account/login-code', method='POST',
                                     data=json.dumps({'name': 'a', 'code': 'SECRET'}).encode(),
                                     headers={'X-Requested-With': 'ui', 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_oserror_becomes_error_response(self):
        with mock.patch.object(web_ui.accounts, 'submit_login_code', side_effect=OSError(5, 'SECRET boom')):
            status, body = self.post()
        self.assertEqual(status, 400)
        self.assertFalse(body['ok'])
        self.assertTrue(body['error'])
        self.assertNotIn('SECRET', body['error'])


class ListModelsTest(unittest.TestCase):
    def test_list_models_devin_empty(self):
        with mock.patch.object(web_ui.subprocess, 'run', side_effect=AssertionError('no CLI call')):
            self.assertEqual(web_ui.list_models('devin'), [])


def serve(test):
    """A Handler on a free port; returns post(path, body) -> (status, json)."""
    from http.server import ThreadingHTTPServer
    import threading
    import urllib.error
    import urllib.request
    server = ThreadingHTTPServer(('127.0.0.1', 0), web_ui.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    host = f'127.0.0.1:{server.server_address[1]}'

    def post(path, body):
        req = urllib.request.Request(f'http://{host}{path}', method='POST', data=json.dumps(body).encode(),
                                     headers={'X-Requested-With': 'ui', 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())
    return post


class TempStoreTest(unittest.TestCase):
    """Temp database, agent dirs, jobs file and ROOT; nothing from the repo's credentials/ or .env."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()  # web_ui.rel() compares resolved paths (/var -> /private/var on macOS)
        for patcher in (mock.patch.object(store, 'DB', self.root / 'studio.db'),
                        mock.patch.object(store, '_ready', False),
                        mock.patch.object(store, 'dotenv', lambda key: ''),
                        mock.patch.object(accounts, 'CODEX_DIR', self.root / 'codex'),
                        mock.patch.object(accounts, 'DEVIN_DIR', self.root / 'devin'),
                        mock.patch.object(web_ui, 'ROOT', self.root),
                        mock.patch.object(web_ui, 'JOBS', self.root / 'jobs.json'),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for key in ('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'AUTOMATION_AGENT'):
            os.environ.pop(key, None)

    def save_provider(self, name, models=('m1', 'm2')):
        store.save_provider(name, {'type': 'openai', 'base_url': 'https://api.example.com/v1',
                                   'api_key': 'sk-test-key', 'models': list(models)})


class GenerateTest(TempStoreTest):
    def run_generate(self, agent, model=''):
        profile = {'name': 'p', 'outputs': self.root / 'outputs' / 'p'}
        with mock.patch.object(web_ui, 'start_job', side_effect=lambda kind, command, log, **info:
                               {'command': command, 'log': log, **info}):
            return web_ui.generate(profile, agent, 3, '', model)

    def test_generate_auto_command(self):
        job = self.run_generate('auto')
        command = job['command']
        for flag in ('--agent', '--provider', '--model'):
            self.assertNotIn(flag, command)
        batch = command[command.index('--batch') + 1]
        self.assertTrue(batch.startswith('ui-otomatis-'), batch)
        self.assertEqual(job['agent'], 'otomatis')
        self.assertEqual(job['model'], '')
        self.assertIn('batch-ui-otomatis-', job['batch_dir'])

    def test_generate_auto_rejects_model(self):
        with self.assertRaises(ValueError):
            self.run_generate('auto', 'opus')

    def test_generate_manual_agent_unchanged(self):
        command = self.run_generate('claude', 'opus')['command']
        self.assertEqual(command[command.index('--agent') + 1], 'claude')
        self.assertEqual(command[command.index('--model') + 1], 'opus')


class OrderRouteTest(TempStoreTest):
    def test_order_save_route(self):
        post = serve(self)
        status, body = post('/api/order/save', {'rows': [{'kind': 'agent', 'name': 'nope', 'model': ''}]})
        self.assertEqual(status, 400)
        self.assertEqual(body['error'], 'Provider tidak dikenal: nope')
        status, body = post('/api/order/save', {'rows': 'x'})
        self.assertEqual(status, 400)
        self.assertEqual(body['error'], 'Urutan provider kosong')
        self.save_provider('router')
        rows = [{'kind': 'provider', 'name': 'router', 'model': 'm2'}, {'kind': 'agent', 'name': 'claude', 'model': 'opus'}]
        status, body = post('/api/order/save', {'rows': rows})
        self.assertEqual(status, 200)
        self.assertTrue(body['ok'])
        self.assertEqual(order.load(), (rows, False))
        self.assertEqual([r['label'] for r in body['order']['rows']], ['router (m2)', 'claude (opus)'])
        self.assertFalse(body['order']['default'])
        self.assertNotIn('sk-test-key', json.dumps(body))

    def test_order_clear_limit_route(self):
        post = serve(self)
        self.save_provider('router')
        row = {'kind': 'provider', 'name': 'router', 'model': ''}
        order.mark(row, web_ui.now() + web_ui.dt.timedelta(hours=2), 'rate limit')
        self.assertEqual(order.status(row, web_ui.now())['state'], order.LIMITED)
        status, body = post('/api/order/clear-limit', {'kind': 'provider', 'name': 'router'})
        self.assertEqual(status, 200)
        self.assertEqual(order.status(row, web_ui.now())['state'], order.READY)
        status, body = post('/api/order/clear-limit', {'kind': 'agent', 'name': 'codex'})
        self.assertEqual(status, 400)
        self.assertEqual(body['error'], 'Reset limit hanya untuk opencode dan provider custom')

    def test_order_info_marks_unsaved_default(self):
        info = web_ui.order_info()
        self.assertTrue(info['default'])
        self.assertEqual([r['label'] for r in info['rows']], ['codex (default)', 'devin (default)'])
        order.save([{'kind': 'agent', 'name': 'claude', 'model': ''}])
        self.assertFalse(web_ui.order_info()['default'])


    def test_scheduler_info_shows_order(self):
        order.save([{'kind': 'agent', 'name': 'claude', 'model': 'opus'}, {'kind': 'agent', 'name': 'devin', 'model': ''}])
        profile = {'outputs': self.root / 'outputs' / 'p', 'auto': False, 'hour': 8, 'minute': 0}
        with mock.patch.object(web_ui.profiles, 'all_profiles', return_value=[]):
            info = web_ui.scheduler_info(profile)
        self.assertEqual(info['order'], 'claude (opus) → devin (default)')

class BatchAgentTest(TempStoreTest):
    def write_log(self, text):
        log = self.root / 'production.log'
        log.write_text(text, encoding='utf-8')
        return log

    def test_automatic_log_shows_last_provider(self):
        log = self.write_log('Agent: otomatis\nUrutan: codex (default) → devin (default)\nProfile: p\n'
                             'Provider: codex (default)\n--- attempt 1 (account a) ---\nusage limit\n'
                             'Semua akun codex kena limit, pindah ke devin (default)\nProvider: devin (default)\nok\n')
        self.assertEqual(web_ui.agent_from_log(log), 'devin (default)')
        self.assertIsNone(web_ui.model_from_log(log))

    def test_automatic_log_before_any_provider(self):
        log = self.write_log('Agent: otomatis\nUrutan: codex (default)\nProfile: p\n')
        self.assertEqual(web_ui.agent_from_log(log), 'otomatis')
        self.assertIsNone(web_ui.model_from_log(log))

    def test_manual_log_unchanged(self):
        log = self.write_log('Agent: opencode\nModel: m2\nProvider: router\nProfile: p\n')
        self.assertEqual(web_ui.agent_from_log(log), 'opencode')
        self.assertEqual(web_ui.model_from_log(log), 'm2')

    def test_batch_badge_for_ui_automatic_job(self):
        outputs = self.root / 'outputs' / 'p'
        batch = outputs / '2026-12-25' / 'batch-ui-otomatis-100000'
        batch.mkdir(parents=True)
        (batch / 'production.log').write_text('Agent: otomatis\nUrutan: claude (opus)\nProfile: p\n'
                                              'Provider: claude (opus)\n', encoding='utf-8')
        (batch / 'ui-run.log').write_text('$ run\n', encoding='utf-8')
        job = {'id': 'generate-1', 'kind': 'generate', 'pid': os.getpid(), 'run': web_ui.RUN_ID,
               'log': 'outputs/p/2026-12-25/batch-ui-otomatis-100000/ui-run.log', 'offset': 0, 'agent': 'otomatis',
               'model': '', 'batch_dir': 'outputs/p/2026-12-25/batch-ui-otomatis-100000', 'started': 'x'}
        (self.root / 'jobs.json').write_text(json.dumps([job]), encoding='utf-8')
        found = web_ui.batches({'outputs': outputs})
        self.assertEqual(found[0]['agent'], 'claude (opus)')
        self.assertIsNone(found[0]['model'])


if __name__ == '__main__':
    unittest.main()
