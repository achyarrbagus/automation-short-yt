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

    def add_job(self, log_text):
        (self.root / 'codex-a.log').write_text('$ python3 -u scripts/accounts.py login-codex --name a\n' + log_text,
                                               encoding='utf-8')
        # Our own pid counts as alive, so a log without the exit mark reads as running.
        job = {'id': 'agent-login-1', 'kind': 'agent-login', 'pid': os.getpid(), 'run': web_ui.RUN_ID,
               'log': 'codex-a.log', 'offset': 0, 'agent': 'codex', 'account': 'a'}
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


if __name__ == '__main__':
    unittest.main()
