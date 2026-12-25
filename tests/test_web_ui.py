import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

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


if __name__ == '__main__':
    unittest.main()
