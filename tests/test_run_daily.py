import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import run_daily  # noqa: E402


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


if __name__ == '__main__':
    unittest.main()
