import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import accounts  # noqa: E402
import instagram  # noqa: E402
import order  # noqa: E402
import profiles  # noqa: E402
import store  # noqa: E402
import tiktok_browser  # noqa: E402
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
    def setUp(self):
        web_ui._models.clear()
        self.addCleanup(web_ui._models.clear)

    def test_list_models_devin_uses_account_and_filters_catalog(self):
        catalog = {'families': [{'variants': [{'model_uid': 'adaptive'}, {'model_uid': 'swe-2-1'},
                                             {'model_uid': 'adaptive'}, {'model_uid': 'bad model'}]}]}
        result = mock.Mock(returncode=0, stdout=json.dumps(catalog))
        with mock.patch.object(web_ui.accounts, 'list_accounts', return_value=[{'name': 'first'}]), \
             mock.patch.object(web_ui.accounts, 'account_env', return_value={'XDG_DATA_HOME': '/account'}), \
             mock.patch.object(web_ui.store, 'environ', return_value={}), \
             mock.patch.object(web_ui.subprocess, 'run', return_value=result) as run:
            self.assertEqual(web_ui.list_models('devin'), ['adaptive', 'swe-2-1'])
            self.assertEqual(web_ui.list_models('devin'), ['adaptive', 'swe-2-1'])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs['env']['XDG_DATA_HOME'], '/account')
            self.assertIn('--format', run.call_args.args[0])

    def test_devin_falls_back_to_next_account(self):
        catalog = {'families': [{'variants': [{'model_uid': 'adaptive'}]}]}
        with mock.patch.object(web_ui.accounts, 'list_accounts', return_value=[{'name': 'first'}, {'name': 'second'}]), \
             mock.patch.object(web_ui.accounts, 'account_env', side_effect=lambda agent, a: {'XDG_DATA_HOME': a['name']}), \
             mock.patch.object(web_ui.store, 'environ', return_value={}), \
             mock.patch.object(web_ui.subprocess, 'run', side_effect=[mock.Mock(returncode=1),
                                                                      mock.Mock(returncode=0, stdout=json.dumps(catalog))]):
            self.assertEqual(web_ui.list_models('devin'), ['adaptive'])

    def test_devin_without_accounts_offers_default_only(self):
        with mock.patch.object(web_ui.accounts, 'list_accounts', return_value=[]), \
             mock.patch.object(web_ui.subprocess, 'run', side_effect=AssertionError('no CLI call')):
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

    def test_model_from_last_actual_attempt(self):
        log = self.write_log('Agent: otomatis\nModel diminta: opus\nModel diminta: gpt-5\n')
        self.assertEqual(web_ui.model_from_log(log), 'gpt-5')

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


IG_TOKEN = 'IG-LONG-LIVED-SECRET-TOKEN'


class InstagramTest(TempStoreTest):
    """Temp profiles, outputs and credentials; instagram.py itself never runs (start_job is captured)."""

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(store, 'LEGACY_PROFILES', self.root / 'profiles'),
                        mock.patch.object(profiles, 'ROOT', self.root),
                        mock.patch.object(profiles, 'CREDENTIALS', self.root / 'credentials'),
                        mock.patch.object(web_ui, 'OUTPUTS', self.root / 'outputs')):
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / 'credentials').mkdir()
        profiles.create('p', {'label': 'P', 'topic': 't', 'channel_id': '', 'auto': False,
                              'instagram': {'account_id': 'ig-1', 'username': 'reelsp', 'candidates': []}})
        self.token = instagram.token_path(profiles.load('p'))
        self.token.write_text(json.dumps({'access_token': IG_TOKEN, 'expires_at': web_ui.time.time() + 30 * 86400}))
        story = self.root / 'outputs' / 'p' / '2026-12-25' / 'story-1'
        story.mkdir(parents=True)
        self.manifest = story / 'manifest.json'
        self.manifest.write_text(json.dumps({'title': 'Judul', 'description': 'Isi', 'video': 'final.mp4'}))
        self.manifest_rel = 'outputs/p/2026-12-25/story-1/manifest.json'

    def run_upload(self, mode, caption=None):
        with mock.patch.object(web_ui, 'start_job', side_effect=lambda kind, command, log, **info:
                               {'kind': kind, 'command': command, 'log': log, **info}):
            return web_ui.upload(profiles.load('p'), self.manifest_rel, mode, caption)

    def test_instagram_publish_command(self):
        text = 'Judul baru\n\nCaption pribadi #reels'
        job = self.run_upload('instagram', text)
        command = job['command']
        self.assertEqual(job['kind'], 'upload')
        self.assertEqual(job['mode'], 'instagram')
        self.assertEqual(job['log'].name, 'ui-instagram.log')
        self.assertEqual(command[2:6], ['scripts/instagram.py', 'publish', '--profile', 'p'])
        self.assertNotIn('--dry-run', command)
        self.assertEqual(command[-1], self.manifest_rel)
        self.assertFalse(any('Caption pribadi' in part for part in command))
        caption_file = command[command.index('--caption-file') + 1]
        self.assertEqual(caption_file, 'outputs/p/2026-12-25/story-1/instagram-caption.txt')
        self.assertEqual((self.root / caption_file).read_text(encoding='utf-8'), text)

    def test_instagram_test_mode_command(self):
        job = self.run_upload('instagram-test')
        self.assertEqual(job['mode'], 'instagram-test')
        self.assertIn('--dry-run', job['command'])
        self.assertNotIn('--caption-file', job['command'])
        # A finished dry run never blocks another one.
        (self.manifest.with_name(instagram.TEST_STATE_FILE)).write_text(json.dumps({'status': 'ready'}))
        self.assertIn('--dry-run', self.run_upload('instagram-test')['command'])

    def test_instagram_publish_refusals(self):
        state = self.manifest.with_name(instagram.STATE_FILE)
        state.write_text(json.dumps({'status': 'failed', 'error': 'x'}))
        self.assertEqual(self.run_upload('instagram')['mode'], 'instagram')  # failed: retry allowed
        for status in ('published', 'publishing', 'processing'):
            state.write_text(json.dumps({'status': status}))
            with self.assertRaises(ValueError):
                self.run_upload('instagram')
        state.unlink()
        with self.assertRaises(ValueError):
            self.run_upload('instagram', 'x' * 2201)
        self.token.unlink()
        with self.assertRaises(ValueError):
            self.run_upload('instagram')

    def test_instagram_select_route(self):
        candidates = [{'account_id': 'ig-1', 'username': 'one', 'page': 'Page 1'},
                      {'account_id': 'ig-2', 'username': 'two', 'page': 'Page 2'}]
        profiles.update('p', instagram={'account_id': None, 'username': None, 'candidates': candidates})
        post = serve(self)
        status, body = post('/api/instagram/select', {'profile': 'p', 'account_id': 'ig-9'})
        self.assertEqual(status, 400)
        status, body = post('/api/instagram/select', {'profile': 'p', 'account_id': 'ig-2'})
        self.assertEqual((status, body['ok']), (200, True))
        self.assertEqual(profiles.raw('p')['instagram'], {'account_id': 'ig-2', 'username': 'two', 'candidates': []})

    def test_instagram_disconnect_route(self):
        post = serve(self)
        status, body = post('/api/instagram/disconnect', {'profile': 'p'})
        self.assertEqual((status, body['ok']), (200, True))
        self.assertFalse(self.token.exists())
        self.assertIsNone(profiles.raw('p')['instagram'])

    def test_instagram_clear_state_route(self):
        post = serve(self)
        state = self.manifest.with_name(instagram.STATE_FILE)
        state.write_text(json.dumps({'status': 'published', 'media_id': 'm1'}))
        status, body = post('/api/instagram/clear-state', {'profile': 'p', 'manifest': self.manifest_rel})
        self.assertEqual(status, 400)
        self.assertTrue(state.exists())
        stuck = json.dumps({'status': 'publishing', 'media_id': None, 'container_id': 'c1'})
        state.write_text(stuck)
        status, body = post('/api/instagram/clear-state', {'profile': 'p', 'manifest': self.manifest_rel})
        self.assertEqual((status, body['ok']), (200, True))
        self.assertFalse(state.exists())
        # The cleared state is kept as a backup that is never read as state.
        backups = list(self.manifest.parent.glob('instagram-upload-state.cleared-*.json'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), stuck)
        story = web_ui.story_info(self.manifest.parent)
        self.assertNotIn(instagram.STATE_FILE, story['uploads'])
        # Another profile's manifest is refused.
        profiles.create('q', {'label': 'Q', 'topic': 't', 'channel_id': '', 'auto': False})
        state.write_text(json.dumps({'status': 'started'}))
        status, body = post('/api/instagram/clear-state', {'profile': 'q', 'manifest': self.manifest_rel})
        self.assertEqual(status, 400)
        self.assertTrue(state.exists())

    def fake_jobs(self, *jobs):
        return mock.patch.object(web_ui, 'running_job', lambda predicate: next((j for j in jobs if predicate(j)), None))

    def test_instagram_check_command(self):
        state = self.manifest.with_name(instagram.STATE_FILE)
        state.write_text(json.dumps({'status': 'publishing', 'media_id': None, 'container_id': 'c1'}))
        job = self.run_upload('instagram-check', 'diabaikan')
        self.assertEqual((job['kind'], job['mode'], job['log'].name), ('upload', 'instagram-check', 'ui-instagram.log'))
        self.assertEqual(job['command'][2:], ['scripts/instagram.py', 'publish', '--profile', 'p', '--check',
                                              self.manifest_rel])
        for record in ({'status': 'started'}, {'status': 'processing', 'container_id': 'c1'},
                       {'status': 'failed', 'container_id': 'c1'},
                       {'status': 'published', 'media_id': 'm1', 'container_id': 'c1'},
                       {'status': 'publishing', 'media_id': 'm1', 'container_id': 'c1'}, ['x']):
            state.write_text(json.dumps(record))
            with self.assertRaises(ValueError):
                self.run_upload('instagram-check')
        state.unlink()
        with self.assertRaises(ValueError):
            self.run_upload('instagram-check')

    def test_instagram_non_dict_state(self):
        state = self.manifest.with_name(instagram.STATE_FILE)
        state.write_text('["x"]')
        with self.assertRaises(ValueError):
            self.run_upload('instagram')
        status, body = serve(self)('/api/instagram/clear-state', {'profile': 'p', 'manifest': self.manifest_rel})
        self.assertEqual((status, body['ok']), (200, True))
        self.assertFalse(state.exists())

    def test_instagram_select_refused_during_login(self):
        candidates = [{'account_id': 'ig-2', 'username': 'two', 'page': 'Page 2'}]
        profiles.update('p', instagram={'account_id': None, 'username': None, 'candidates': candidates})
        post = serve(self)
        with self.fake_jobs({'kind': 'auth', 'platform': 'instagram', 'profile': 'p'}):
            status, body = post('/api/instagram/select', {'profile': 'p', 'account_id': 'ig-2'})
        self.assertEqual(status, 400)
        self.assertIsNone(profiles.raw('p')['instagram']['account_id'])

    def test_instagram_broken_token_is_not_linked(self):
        self.token.write_bytes(b'\xff\xfe not json')
        info = web_ui.instagram_info(profiles.load('p'))
        self.assertFalse(info['linked'])
        self.assertIsNone(info['expires_at'])

    def test_instagram_expired_token_refused(self):
        self.token.write_text(json.dumps({'access_token': IG_TOKEN, 'expires_at': web_ui.time.time() - 10}))
        with self.assertRaises(ValueError):
            self.run_upload('instagram', 'caption')

    def test_instagram_archived_video_refused(self):
        story = self.root / 'outputs' / 'p' / 'archive-2026-12-24' / 'story-1'
        story.mkdir(parents=True)
        (story / 'manifest.json').write_text(self.manifest.read_text())
        (story / instagram.STATE_FILE).write_text(json.dumps({'status': 'started'}))
        rel = 'outputs/p/archive-2026-12-24/story-1/manifest.json'
        with mock.patch.object(web_ui, 'start_job') as start, self.assertRaises(ValueError):
            web_ui.upload(profiles.load('p'), rel, 'instagram', 'caption')
        start.assert_not_called()
        with self.assertRaises(ValueError):
            web_ui.clear_instagram_state(profiles.load('p'), rel)
        self.assertTrue((story / instagram.STATE_FILE).exists())

    def test_instagram_routes_refused_while_jobs_run(self):
        post = serve(self)
        publish = {'kind': 'upload', 'mode': 'instagram', 'profile': 'p', 'manifest': self.manifest_rel}
        auth = {'kind': 'auth', 'platform': 'instagram', 'profile': 'p'}
        profiles.update('p', instagram={'account_id': None, 'username': None,
                                        'candidates': [{'account_id': 'ig-2', 'username': 'two', 'page': 'P2'}]})
        with self.fake_jobs(publish):
            self.assertEqual(post('/api/instagram/select', {'profile': 'p', 'account_id': 'ig-2'})[0], 400)
            self.assertEqual(post('/api/instagram/disconnect', {'profile': 'p'})[0], 400)
        with self.fake_jobs(auth):
            self.assertEqual(post('/api/instagram/disconnect', {'profile': 'p'})[0], 400)
        self.assertTrue(self.token.exists())
        self.assertIsNone(profiles.raw('p')['instagram']['account_id'])

    def test_instagram_clear_state_refused_while_locked(self):
        state = self.manifest.with_name(instagram.STATE_FILE)
        state.write_text(json.dumps({'status': 'uploading'}))
        with instagram.video_lock(self.manifest), self.assertRaises(ValueError):
            web_ui.clear_instagram_state(profiles.load('p'), self.manifest_rel)
        self.assertTrue(state.exists())

    def test_state_hides_tokens(self):
        store.save_settings({'INSTAGRAM_APP_ID': '1234', 'INSTAGRAM_APP_SECRET': 'APP-SECRET-VALUE-9999'})
        self.manifest.with_name(instagram.STATE_FILE).write_text(json.dumps({'status': 'publishing', 'media_id': None}))
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.request
        server = ThreadingHTTPServer(('127.0.0.1', 0), web_ui.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/state?profile=p', timeout=5) as r:
            text = r.read().decode()
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/settings', timeout=5) as r:
            settings = r.read().decode()
        self.assertNotIn(IG_TOKEN, text + settings)
        self.assertNotIn('APP-SECRET-VALUE-9999', text + settings)
        data = json.loads(text)
        ig = data['profiles'][0]['instagram']
        self.assertTrue(data['instagram_app'])
        self.assertEqual((ig['linked'], ig['username'], ig['expired'], ig['expires_soon']), (True, 'reelsp', False, False))
        story = data['batches'][0]['stories'][0]
        self.assertEqual(story['uploads'][instagram.STATE_FILE]['status'], 'publishing')
        self.assertEqual(story['ig_caption'], 'Judul\n\nIsi')
        self.assertEqual(json.loads(settings)['instagram_redirect'], 'http://localhost:3456/callback/')


class TikTokBrowserTest(TempStoreTest):
    """The TikTok card and video actions talk to the host worker; the worker itself is a fake here."""

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(store, 'LEGACY_PROFILES', self.root / 'profiles'),
                        mock.patch.object(profiles, 'ROOT', self.root),
                        mock.patch.object(profiles, 'CREDENTIALS', self.root / 'credentials'),
                        mock.patch.object(web_ui, 'OUTPUTS', self.root / 'outputs'),
                        mock.patch.object(tiktok_browser, 'call', side_effect=self.worker)):
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / 'credentials').mkdir()
        profiles.create('p', {'label': 'P', 'topic': 't', 'channel_id': '', 'auto': False,
                              'tiktok': {'open_id': 'old-api', 'label': 'Old'}})
        story = self.root / 'outputs' / 'p' / '2026-12-25' / 'story-1'
        story.mkdir(parents=True)
        self.manifest = story / 'manifest.json'
        self.manifest.write_text(json.dumps({'title': 'Judul', 'description': 'Isi', 'video': 'final.mp4'}))
        self.manifest_rel = 'outputs/p/2026-12-25/story-1/manifest.json'
        self.state = self.manifest.with_name(tiktok_browser.STATE_FILE)
        self.calls = []
        self.status = {'p': {'session': False, 'running': None, 'manifest': None, 'login': None}}

    def worker(self, path, body=None, timeout=5):
        self.calls.append((path, body))
        if self.status is None:
            raise ValueError(tiktok_browser.HINT)
        return {'ok': True, 'profiles': self.status} if path == '/status' else {'ok': True}

    def link(self):
        profiles.update('p', tiktok={'open_id': 'old-api', 'label': 'Old', 'browser_username': 'me'})

    def test_api_login_is_not_a_browser_link(self):
        info = next(p for p in web_ui.profile_list() if p['name'] == 'p')['tiktok']
        self.assertFalse(info['linked'])
        with self.assertRaisesRegex(ValueError, 'belum terhubung'):
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok')

    def test_login_needs_no_client_key(self):
        web_ui.start_auth(profiles.load('p'), 'tiktok')
        self.assertEqual(self.calls, [('/login', {'profile': 'p'})])

    def test_confirm_only_the_account_the_browser_read(self):
        post = serve(self)
        status, body = post('/api/tiktok/confirm', {'profile': 'p', 'username': 'me'})
        self.assertEqual(status, 400)
        self.status['p']['login'] = {'status': 'awaiting_confirm', 'username': 'me'}
        status, body = post('/api/tiktok/confirm', {'profile': 'p', 'username': 'someone'})
        self.assertEqual(status, 400)
        status, body = post('/api/tiktok/confirm', {'profile': 'p', 'username': 'me'})
        self.assertEqual((status, body['ok']), (200, True))
        # Old API data stays for the migration.
        self.assertEqual(profiles.raw('p')['tiktok'], {'open_id': 'old-api', 'label': 'Old', 'browser_username': 'me'})
        info = next(p for p in web_ui.profile_list() if p['name'] == 'p')['tiktok']
        self.assertEqual((info['linked'], info['username'], info['pending']), (True, 'me', None))

    def test_prepare_sends_relative_manifest_to_worker(self):
        self.link()
        web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok')
        self.assertEqual(self.calls[-1], ('/prepare', {'profile': 'p', 'manifest': self.manifest_rel}))

    def test_post_now_posts_without_waiting_for_youtube(self):
        self.link()
        # A queued automatic post can be posted early; the worker then records it, so the queue skips it.
        self.state.write_text(json.dumps({'status': 'queued', 'post_at': 9999999999}))
        web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok-post')
        self.assertEqual(self.calls[-1], ('/prepare', {'profile': 'p', 'manifest': self.manifest_rel, 'post': True}))
        self.state.write_text(json.dumps({'status': 'published'}))
        with self.assertRaises(ValueError):
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok-post')

    def test_prepare_refusals(self):
        self.link()
        for status in ('ready', 'closed', 'uncertain', 'published_by_user', 'uploading'):
            self.state.write_text(json.dumps({'status': status}))
            with self.assertRaises(ValueError):
                web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok')
        self.state.write_text(json.dumps({'status': 'captcha'}))
        self.status['p']['running'] = 'login'
        with self.assertRaisesRegex(ValueError, 'masih'):
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok')
        self.status['p']['running'] = None
        web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok')
        self.assertEqual(self.calls[-1][0], '/prepare')
        self.manifest.with_name('tiktok-upload-state.json').write_text('{"status": "sent_to_inbox"}')
        with self.assertRaisesRegex(ValueError, 'API'):
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'tiktok')

    def test_disconnect_keeps_api_data(self):
        self.link()
        post = serve(self)
        status, body = post('/api/tiktok/disconnect', {'profile': 'p'})
        self.assertEqual((status, body['ok']), (200, True))
        self.assertEqual(self.calls[-1], ('/disconnect', {'profile': 'p'}))
        self.assertEqual(profiles.raw('p')['tiktok'], {'open_id': 'old-api', 'label': 'Old'})

    def test_disconnect_fails_closed_when_worker_down(self):
        self.link()
        self.status = None
        status, body = serve(self)('/api/tiktok/disconnect', {'profile': 'p'})
        self.assertEqual(status, 400)
        self.assertIn('tiktok_browser.py serve', body['error'])
        self.assertEqual(profiles.raw('p')['tiktok']['browser_username'], 'me')

    def test_mark_published_and_clear_state(self):
        self.link()
        post = serve(self)
        body = {'profile': 'p', 'manifest': self.manifest_rel}
        self.state.write_text(json.dumps({'status': 'ready'}))
        self.status['p'].update(running='prepare', manifest=self.manifest_rel)
        self.assertEqual(post('/api/tiktok/published', body)[0], 400)
        self.assertEqual(post('/api/tiktok/clear-state', body)[0], 400)
        self.status['p'].update(running=None, manifest=None)
        self.state.write_text(json.dumps({'status': 'closed'}))
        status, _ = post('/api/tiktok/published', body)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.state.read_text())['status'], 'published_by_user')
        self.assertEqual(post('/api/tiktok/clear-state', body)[0], 400)  # a post the owner confirmed stays
        self.state.write_text(json.dumps({'status': 'uncertain'}))
        status, _ = post('/api/tiktok/clear-state', body)
        self.assertEqual(status, 200)
        self.assertFalse(self.state.exists())
        self.assertEqual(len(list(self.manifest.parent.glob('tiktok-browser-state.cleared-*.json'))), 1)

    def test_auto_post_toggle_needs_linked_account(self):
        with self.assertRaisesRegex(ValueError, 'belum terhubung'):
            web_ui.set_tiktok_auto(profiles.load('p'), True)
        self.link()
        web_ui.set_tiktok_auto(profiles.load('p'), True)
        self.assertEqual(profiles.raw('p')['tiktok'], {'open_id': 'old-api', 'label': 'Old', 'browser_username': 'me',
                                                       'auto_post': True})
        self.assertTrue(next(p for p in web_ui.profile_list() if p['name'] == 'p')['tiktok']['auto_post'])
        web_ui.set_tiktok_auto(profiles.load('p'), False)
        self.assertFalse(profiles.raw('p')['tiktok']['auto_post'])

    def test_youtube_upload_queues_tiktok_only_when_auto_post_is_on(self):
        self.link()
        profiles.update('p', channel_id='UC1')
        token = profiles.load('p')['token']
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text('{}')
        jobs = []
        with mock.patch.object(web_ui, 'start_job', side_effect=lambda kind, command, log, then=None, **info:
                               jobs.append((command, then))):
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'public')
            web_ui.set_tiktok_auto(profiles.load('p'), True)
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'public')
            web_ui.upload(profiles.load('p'), self.manifest_rel, 'private')
        self.assertIsNone(jobs[0][1])
        self.assertEqual(jobs[1][1][2:], ['scripts/tiktok_browser.py', 'queue', '--profile', 'p', '--now', self.manifest_rel])
        self.assertIsNone(jobs[2][1])

    def test_queued_and_posted_states(self):
        self.link()
        tiktok_browser.write_state(self.manifest, 'published', username='me')
        for action in ('published', 'clear-state'):
            with self.assertRaisesRegex(ValueError, 'sudah'):
                web_ui.tiktok_video_state(profiles.load('p'), self.manifest_rel, action)
        tiktok_browser.write_state(self.manifest, 'posting', username='me')  # the worker died after Post
        web_ui.tiktok_video_state(profiles.load('p'), self.manifest_rel, 'published')
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'published_by_user')

    def test_worker_down_shows_hint_on_card(self):
        self.status = None
        info = next(p for p in web_ui.profile_list() if p['name'] == 'p')['tiktok']
        self.assertIn('tiktok_browser.py serve', info['worker_error'])

    def test_story_lists_browser_state(self):
        self.state.write_text(json.dumps({'status': 'ready', 'message': 'Periksa'}))
        self.assertEqual(web_ui.story_info(self.manifest.parent)['uploads'][tiktok_browser.STATE_FILE]['status'], 'ready')


if __name__ == '__main__':
    unittest.main()
