import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import accounts  # noqa: E402
import order  # noqa: E402
import profiles  # noqa: E402
import run_daily  # noqa: E402
import store  # noqa: E402

# Fake agent CLI: records its call, then runs the behaviour in $FAKE_DIR/<name>.py, or succeeds with story-1.
FAKE = '''#!{python}
import json, os, pathlib, sys
d = pathlib.Path(os.environ['FAKE_DIR'])
name = pathlib.Path(sys.argv[0]).name
with (d / 'calls.jsonl').open('a') as f:
    f.write(json.dumps({{'agent': name, 'args': sys.argv[1:-1],
                         'env': {{k: os.environ.get(k) for k in ('OPENCODE_CONFIG_CONTENT', 'CUSTOM_PROVIDER_API_KEY',
                                                               'CLAUDE_CODE_OAUTH_TOKEN')}}}}) + '\\n')
behaviour = d / (name + '.py')
if behaviour.exists():
    exec(behaviour.read_text())
(pathlib.Path(os.environ['FAKE_OUT']) / 'story-1').mkdir(parents=True, exist_ok=True)
(pathlib.Path(os.environ['FAKE_OUT']) / 'story-1' / 'manifest.json').write_text('{{}}')
print(name + ' done')
'''
CODEX_LIMIT = '''print("You've hit your usage limit. Try again in 2 hours."); sys.exit(1)'''


class AccountAttemptTest(unittest.TestCase):
    """account_attempt with a fake run_agent that appends to the log, as the real agent run does."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.log = self.out / 'production.log'
        self.log.write_text('Agent: claude\n', encoding='utf-8')
        self.envs, self.outputs = [], []

        def run_agent(child_env):
            self.envs.append(child_env)
            with self.log.open('a', encoding='utf-8') as f:
                f.write(self.outputs.pop(0))
            return 1
        self.run_agent = run_agent

        def note(line):
            with self.log.open('a', encoding='utf-8') as f:
                f.write(line + '\n')

        self.attempt = run_daily.account_attempt(run_agent, {'KEEP': '1', 'ANTHROPIC_API_KEY': 'sk-x'},
                                                 self.out, self.log, note)

    def test_env_overrides_and_output(self):
        self.outputs = ['first run\n', 'second run\n']
        code, text = self.attempt({'name': 'a'}, {'CLAUDE_CODE_OAUTH_TOKEN': 'tok', 'ANTHROPIC_API_KEY': None,
                                                  'ANTHROPIC_BASE_URL': None})
        self.assertEqual(code, 1)
        self.assertEqual(self.envs[0], {'KEEP': '1', 'CLAUDE_CODE_OAUTH_TOKEN': 'tok'})
        self.assertEqual(text, 'first run\n')
        _, text = self.attempt({'name': 'b'}, {})
        self.assertEqual(self.envs[1], {'KEEP': '1', 'ANTHROPIC_API_KEY': 'sk-x'})
        self.assertEqual(text, 'second run\n')
        log = self.log.read_text(encoding='utf-8')
        self.assertIn('--- attempt 1 (account a) ---\nfirst run\n--- attempt 2 (account b) ---\n', log)

    def test_retry_removes_only_story_dirs(self):
        self.outputs = ['', '']
        (self.out / 'story-1').mkdir()
        (self.out / 'story-1' / 'manifest.json').write_text('{}')
        (self.out / 'story-notes').write_text('file, not a dir')
        (self.out / 'other').mkdir()
        self.attempt(None, {})
        self.assertTrue((self.out / 'story-1').is_dir())  # the first attempt leaves the batch alone
        self.attempt({'name': 'b'}, {})
        self.assertFalse((self.out / 'story-1').exists())
        self.assertTrue((self.out / 'story-notes').is_file())
        self.assertTrue((self.out / 'other').is_dir())
        self.assertTrue(self.log.is_file())


    def test_shared_attempts_clean_before_fallback_agent(self):
        """A later provider in the order is a second account_attempt; sharing the history keeps its first run clean."""
        self.outputs = ['', '']
        shared = []
        first = run_daily.account_attempt(self.run_agent, {}, self.out, self.log, lambda line: None, shared)
        first({'name': 'a'}, {})
        (self.out / 'story-1').mkdir()
        second = run_daily.account_attempt(self.run_agent, {}, self.out, self.log, lambda line: None, shared)
        second({'name': 'd1'}, {})
        self.assertFalse((self.out / 'story-1').exists())

    def test_skill_log_is_fresh_for_each_attempt(self):
        self.outputs = ['', '']
        self.attempt({'name': 'a'}, {})
        skill_log = self.out / 'skill-usage.log'
        self.assertIn('Percobaan 1', skill_log.read_text())
        with skill_log.open('a') as f:
            f.write('yt-script dibaca (laporan agent)\n')
        self.attempt({'name': 'b'}, {})
        text = skill_log.read_text()
        self.assertIn('Percobaan 2', text)
        self.assertNotIn('yt-script dibaca', text)


class AgentCommandTest(unittest.TestCase):
    def test_devin_command(self):
        base = ['devin', '--permission-mode', 'dangerous', '--respect-workspace-trust', 'false',
                '--process-model', 'in-process']
        fallback = run_daily.agent_command('devin', '')
        self.assertEqual(fallback, base + ['--print'])
        self.assertNotIn('--model', fallback)
        self.assertEqual(run_daily.agent_command('devin', 'swe-1'), base + ['--model', 'swe-1', '--print'])

    def test_model_flags(self):
        self.assertEqual(run_daily.agent_command('claude', 'opus')[-4:], ['/opt/lemo-opuscar', '--model', 'opus', '--'])
        self.assertEqual(run_daily.agent_command('codex', 'gpt-5')[-2:], ['--model', 'gpt-5'])
        self.assertEqual(run_daily.agent_command('opencode', ''), run_daily.AGENTS['opencode'])
        self.assertIsNot(run_daily.agent_command('opencode', ''), run_daily.AGENTS['opencode'])


class MainTest(unittest.TestCase):
    """run_daily.main() end to end with fake agent CLIs on PATH, a temp database, profile and outputs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.fake = root / 'fake'
        bin_dir = self.fake / 'bin'
        bin_dir.mkdir(parents=True)
        for name in ('codex', 'claude', 'devin', 'opencode'):
            (bin_dir / name).write_text(FAKE.format(python=sys.executable))
            (bin_dir / name).chmod(0o755)
        track = root / 'track.mp3'
        track.write_text('')
        (root / 'work').mkdir()
        self.out = root / 'outputs' / '2026-12-25' / 'batch-t'
        for patcher in (mock.patch.object(store, 'DB', root / 'studio.db'),
                        mock.patch.object(store, '_ready', False),
                        mock.patch.object(store, 'dotenv', lambda key: ''),
                        mock.patch.object(accounts, 'CODEX_DIR', root / 'codex'),
                        mock.patch.object(accounts, 'DEVIN_DIR', root / 'devin'),
                        mock.patch.object(run_daily, 'WORKDIR', str(root / 'work')),
                        mock.patch.object(run_daily, 'TRACK', track),
                        mock.patch.object(run_daily, 'validate', lambda manifest: {'video': 'v.mp4'}),
                        mock.patch.object(run_daily, 'mix', lambda source, mixed: None),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for key in ('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'AUTOMATION_AGENT',
                    'OPENCODE_MODEL', 'OPENCODE_CONFIG_CONTENT'):
            os.environ.pop(key, None)
        os.environ.update({'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', 'FAKE_DIR': str(self.fake),
                           'FAKE_OUT': str(self.out)})
        profiles.create('ch', {'outputs_dir': str(root / 'outputs')})

    def behave(self, agent, code):
        (self.fake / f'{agent}.py').write_text(code)

    def main(self, *flags):
        """(exit message or None, log text, stderr); a successful run prints its summary."""
        argv = ['run_daily.py', '--date', '2026-12-25', '--batch', 't', '--single', *flags]
        error, stderr = None, io.StringIO()
        with mock.patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(stderr):
            try:
                run_daily.main()
            except SystemExit as exit_:
                error = exit_.code
        log = self.out / 'production.log'
        return error, log.read_text(encoding='utf-8') if log.exists() else '', stderr.getvalue()

    def calls(self):
        file = self.fake / 'calls.jsonl'
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def save_devin(self, name):
        (accounts.devin_home(name) / 'devin').mkdir(parents=True)
        (accounts.devin_home(name) / 'devin' / 'credentials.toml').write_text('')
        accounts.save_account('devin', name)

    def save_provider(self, name, models):
        store.save_provider(name, {'type': 'openai', 'base_url': 'https://api.example.com/v1',
                                   'api_key': 'sk-test-key', 'models': list(models)})

    def test_upload_queues_tiktok_post_after_each_youtube_upload(self):
        # TikTok goes through the owner's browser: the run only queues; the host worker posts at the YouTube time.
        self.behave('codex', "for i in (2, 3):\n    (pathlib.Path(os.environ['FAKE_OUT']) / f'story-{i}').mkdir(parents=True, exist_ok=True)\n"
                             "    (pathlib.Path(os.environ['FAKE_OUT']) / f'story-{i}' / 'manifest.json').write_text('{}')\n")
        commands = []
        real_run = run_daily.subprocess.run

        def run(command, *args, **kwargs):
            if any('upload_youtube' in str(part) or 'tiktok' in str(part) for part in command):
                commands.append(' '.join(map(str, command)))
                return mock.MagicMock(returncode=0)
            return real_run(command, *args, **kwargs)
        queued = []

        def queue_upload(name, rel, now=False):
            queued.append((name, rel, now, len(commands)))
            if len(queued) == 2:
                raise ValueError('worker gone')  # one TikTok failure must not stop the others
            return 'TikTok: diantrekan'
        argv = ['run_daily.py', '--date', '2026-12-25', '--batch', 't', '--agent', 'codex', '--upload']
        out = io.StringIO()
        with mock.patch.object(run_daily.subprocess, 'run', run), mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(run_daily.tiktok_browser, 'queue_upload', queue_upload), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            run_daily.main()
        self.assertEqual(len(commands), 3)
        self.assertFalse([c for c in commands if 'tiktok' in c])
        self.assertEqual([(q[0], Path(q[1]).parent.name, q[2], q[3]) for q in queued],
                         [('ch', 'story-1', False, 1), ('ch', 'story-2', False, 2), ('ch', 'story-3', False, 3)])
        self.assertIn('worker gone', out.getvalue())

    def test_auto_mode_runs_order(self):
        os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'envtoken123'
        order.save([{'kind': 'agent', 'name': 'codex'}, {'kind': 'agent', 'name': 'claude'}])
        self.behave('codex', CODEX_LIMIT)
        error, log, _ = self.main()
        self.assertIsNone(error)
        self.assertEqual([c['agent'] for c in self.calls()], ['codex', 'claude'])
        self.assertTrue(log.startswith('Agent: otomatis\nUrutan: codex (default) → claude (default)\nProfile: ch\n'))
        self.assertIn('Provider: codex (default)\n', log)
        self.assertIn('Semua akun codex kena limit, pindah ke claude (default)\nProvider: claude (default)\n', log)
        self.assertIn('claude done', log)
        self.assertIn('Agent dijalankan: codex\nModel diminta: default (ditentukan agent; model aktual tidak diketahui)', log)
        self.assertIn('Agent dijalankan: claude\nModel diminta: default (ditentukan agent; model aktual tidak diketahui)', log)
        self.assertNotIn('Urutan provider kosong', log)
        self.assertTrue((self.out / 'story-1').is_dir())

    def test_auto_mode_story_dirs_cleared_between_rows(self):
        order.save([{'kind': 'agent', 'name': 'opencode'}, {'kind': 'agent', 'name': 'devin'}])
        self.save_devin('d1')
        self.behave('opencode', 'import pathlib; (pathlib.Path(os.environ["FAKE_OUT"]) / "story-9").mkdir()\n'
                                'print("Error: rate limit exceeded"); sys.exit(1)')
        error, log, _ = self.main()
        self.assertIsNone(error)
        self.assertIn('opencode kena limit, pindah ke devin (default)', log)
        self.assertFalse((self.out / 'story-9').exists())
        self.assertEqual(order.status({'kind': 'agent', 'name': 'opencode', 'model': ''},
                                      accounts.datetime.now(accounts.ZONE))['state'], order.LIMITED)

    def test_auto_no_saved_order_falls_to_devin(self):
        os.environ.pop('AUTOMATION_AGENT', None)
        self.save_devin('d1')
        self.behave('codex', CODEX_LIMIT)
        error, log, _ = self.main()
        self.assertIsNone(error)
        self.assertIn('Semua akun codex kena limit, pindah ke devin (default)', log)
        self.assertEqual([c['agent'] for c in self.calls()], ['codex', 'devin'])

    def test_auto_non_limit_failure_names_row(self):
        order.save([{'kind': 'agent', 'name': 'codex', 'model': 'gpt-5'}, {'kind': 'agent', 'name': 'claude'}])
        self.behave('codex', 'print("render failed"); sys.exit(3)')
        error, _, _ = self.main()
        self.assertRegex(error, r'^Production failed with codex \(gpt-5\) \(exit 3\); see .*production\.log$')
        self.assertEqual([(c['agent'], c['args'][-2:]) for c in self.calls()], [('codex', ['--model', 'gpt-5'])])

    def test_manual_agent_no_cross_fallback(self):
        order.save([{'kind': 'agent', 'name': 'codex'}, {'kind': 'agent', 'name': 'devin'}])
        self.save_devin('d1')
        self.behave('codex', CODEX_LIMIT)
        error, log, _ = self.main('--agent', 'codex')
        self.assertRegex(error, r'^Semua akun codex kena limit; paling cepat reset \d\d:\d\d$')
        self.assertEqual([c['agent'] for c in self.calls()], ['codex'])
        self.assertTrue(log.startswith('Agent: codex\nModel: default\nProfile: ch\n'))
        self.assertNotIn('Provider:', log)

    def test_manual_devin_model_is_passed_and_logged(self):
        self.save_devin('d1')
        error, log, _ = self.main('--agent', 'devin', '--model', 'opus')
        self.assertIsNone(error)
        self.assertEqual([c['agent'] for c in self.calls()], ['devin'])
        self.assertIn('Agent dijalankan: devin\nModel diminta: opus\n', log)
        self.assertIn('--model opus --print', log)

    def test_skill_log_instructions_reach_agent(self):
        self.behave('codex', 'assert "skill-usage.log" in sys.argv[-1]\n'
                             'assert "Never claim you read a file" in sys.argv[-1]')
        error, _, _ = self.main('--agent', 'codex')
        self.assertIsNone(error)
        self.assertIn('menunggu laporan agent', (self.out / 'skill-usage.log').read_text())

    def test_zero_exit_without_manifest_reports_agent_output(self):
        self.behave('codex', 'print("Unable to complete production")\nsys.exit(0)')
        error, _, _ = self.main('--agent', 'codex')
        self.assertIn('agent tidak membuat story-1/manifest.json', error)
        self.assertIn('Unable to complete production', error)

    def test_manual_runs_limited_row(self):
        """A manual pick is not skipped for an earlier limit mark."""
        opencode = {'kind': 'agent', 'name': 'opencode', 'model': ''}
        order.mark(opencode, accounts.datetime.now(accounts.ZONE) + accounts.DEFAULT_RESET, 'limit')
        os.environ['OPENCODE_MODEL'] = 'oc/m'
        error, log, _ = self.main('--agent', 'opencode')
        self.assertIsNone(error)
        self.assertEqual(self.calls()[0]['args'][-2:], ['--model', 'oc/m'])
        self.assertTrue(log.startswith('Agent: opencode\nModel: oc/m\nProfile: ch\n'))

    def test_manual_provider(self):
        self.save_provider('gw', ['m1', 'm2'])
        error, log, _ = self.main('--provider', 'gw', '--model', 'm2')
        self.assertIsNone(error)
        call = self.calls()[0]
        self.assertEqual(call['args'][-2:], ['--model', 'custom-gw/m2'])
        self.assertEqual(call['env']['CUSTOM_PROVIDER_API_KEY'], 'sk-test-key')
        self.assertTrue(log.startswith('Agent: opencode\nModel: m2\nProvider: gw\nProfile: ch\n'))
        error, _, stderr = self.main('--provider', 'gw', '--model', 'm9')
        self.assertEqual(error, 2)
        self.assertIn("Model 'm9' is not listed for provider gw", stderr)

    def test_custom_row_missing_model_uses_first(self):
        os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'envtoken123'
        self.save_provider('gw', ['m1', 'm2'])
        order.save([{'kind': 'provider', 'name': 'gw', 'model': 'm2'}])
        self.save_provider('gw', ['m1'])  # m2 removed after the order was saved
        error, log, _ = self.main()
        self.assertIsNone(error)
        self.assertIn('Provider: gw (m2)\nModel m2 tidak ada lagi di provider gw, pakai m1\n', log)
        call = self.calls()[0]
        self.assertEqual((call['agent'], call['args'][-2:]), ('opencode', ['--model', 'custom-gw/m1']))
        self.assertIsNone(call['env']['CLAUDE_CODE_OAUTH_TOKEN'])  # the agent's own credentials stay home
        self.assertIn('custom-gw', call['env']['OPENCODE_CONFIG_CONTENT'])

    def test_model_without_agent_errors(self):
        error, _, stderr = self.main('--model', 'opus')
        self.assertEqual(error, 2)
        self.assertIn('--model perlu --agent atau --provider', stderr)
        self.assertEqual(self.calls(), [])

    def test_auto_all_limited_message(self):
        self.save_provider('gw', ['m1'])
        order.save([{'kind': 'provider', 'name': 'gw'}])
        store.delete_provider('gw')  # nothing left: the default order codex → devin runs
        self.behave('codex', CODEX_LIMIT)
        error, log, _ = self.main()
        self.assertRegex(error, r'^Semua provider kena limit; paling cepat reset (\d+ \w+ )?\d\d:\d\d$')
        self.assertIn('Urutan: codex (default) → devin (default)\nProfile: ch\n'
                      'Urutan provider kosong, pakai urutan bawaan\n', log)
        self.assertIn('Lewati devin (default): belum ada akun Devin', log)
        self.assertEqual([c['agent'] for c in self.calls()], ['codex'])
        error, _, _ = self.main()  # codex now skipped on its host mark, devin unusable
        self.assertRegex(error, r'^Semua provider kena limit; paling cepat reset ')
        self.assertEqual(len(self.calls()), 1)

    def test_auto_nothing_usable(self):
        order.save([{'kind': 'agent', 'name': 'devin'}])
        error, _, _ = self.main()
        self.assertEqual(error, 'Tidak ada provider yang bisa dipakai')


if __name__ == '__main__':
    unittest.main()
