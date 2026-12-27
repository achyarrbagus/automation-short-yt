import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import tiktok_browser  # noqa: E402

# A stand-in for TikTok's upload page with the same selectors: the post button only enables
# once the "upload" (a timer) finishes, like the real page after processing.
UPLOAD_PAGE = '''<!doctype html><html><body>
<input type="file" accept="video/mp4,video/*" id="file">
<div contenteditable="true" id="other">not the caption</div>
<div data-e2e="caption_container"><div contenteditable="true" id="caption">old-name.mp4</div></div>
<div role="progressbar" id="progress" hidden></div>
<button data-e2e="post_video_button" id="post" disabled>Post</button>
<script>
document.getElementById('file').addEventListener('change', () => {
  const bar = document.getElementById('progress'); bar.hidden = false;
  setTimeout(() => { bar.hidden = true; document.getElementById('post').disabled = false; }, 300);
});
document.getElementById('post').addEventListener('click', () => { window.posted = true; });
</script></body></html>'''
# Seen on TikTok Studio after selecting a file: an account-setting dialog covering the form.
DIALOG = '''<script>
document.getElementById('file').addEventListener('change', () => {
  const o = document.createElement('div'); o.className = 'TUXModal-overlay'; o.id = 'modal';
  o.style = 'position:fixed;inset:0;background:rgba(0,0,0,.5)';
  o.innerHTML = '<div role="dialog"><button id="turnon" onclick="window.choice=1">Turn on</button></div>';
  document.body.appendChild(o);
  if (CLOSE_AFTER) setTimeout(() => { window.ownerClosed = true; o.remove(); }, CLOSE_AFTER);
});
</script>'''
# TikTok's feature tour (react-joyride) covers the page until dismissed; Escape closes it.
TOUR = '''<div id="react-joyride-portal"><div class="react-joyride__overlay" style="position:fixed;inset:0;z-index:1001"></div></div>
<script>document.addEventListener('keydown', e => { if (e.key === 'Escape') document.getElementById('react-joyride-portal').remove(); });</script>'''
# The "Who can see this post" select as seen on TikTok Studio; a private account has no Everyone option.
VISIBILITY = '''<div data-e2e="video_visibility_container"><button role="combobox" id="vis"><div>Followers</div></button></div>
<div id="pop" role="dialog" hidden><div role="listbox">OPTIONS</div></div>
<script>
const vis = document.getElementById('vis'), pop = document.getElementById('pop');
vis.addEventListener('click', () => { pop.hidden = false; });
document.addEventListener('keydown', e => { if (e.key === 'Escape') pop.hidden = true; });
pop.addEventListener('click', e => { const o = e.target.closest('[role=option]'); if (!o) return;
  vis.firstChild.textContent = o.firstChild.textContent; pop.hidden = true; });
</script>'''
PUBLIC = '<div role="option"><span>Everyone</span></div><div role="option"><span>Followers</span></div>'
PRIVATE = '<div role="option"><span>Followers</span></div><div role="option"><span>Only you</span></div>'
# After Post, TikTok may ask to continue while its copyright check runs; then it opens the content list.
CONFIRM = '''<script>
document.getElementById('post').addEventListener('click', () => {
  const o = document.createElement('div'); o.className = 'TUXModal-overlay';
  o.innerHTML = '<div role="dialog">Continue to post?<button id="cancel">Cancel</button><button id="now">Post now</button></div>';
  document.body.appendChild(o);
  o.querySelector('#now').onclick = () => { window.confirmed = true; o.remove(); location.hash = '/tiktokstudio/content'; };
});
</script>'''
CAPTCHA_PAGE = '<!doctype html><html><body><div id="captcha-verify-container">verify</div></body></html>'


def playwright_ready():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:
        return False


class BrowserSessionTest(unittest.TestCase):
    def test_separate_profiles_and_invalid_name(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(tiktok_browser.profiles, 'CREDENTIALS', Path(temp)):
            self.assertNotEqual(tiktok_browser.session_path('one'), tiktok_browser.session_path('two'))
            with self.assertRaises(ValueError):
                tiktok_browser.session_path('../escape')

    def test_lock_excludes_second_browser_for_same_profile(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(tiktok_browser.profiles, 'CREDENTIALS', Path(temp)):
            with tiktok_browser.session_lock('one'):
                with self.assertRaises(RuntimeError):
                    with tiktok_browser.session_lock('one'):
                        pass
                with tiktok_browser.session_lock('two'):
                    pass
            self.assertEqual((Path(temp) / 'tiktok-browser').stat().st_mode & 0o777, 0o700)

    def test_unknown_profile_rejected_before_browser(self):
        with mock.patch.object(tiktok_browser.profiles, 'load', side_effect=ValueError('unknown')):
            with self.assertRaises(ValueError):
                tiktok_browser.login('missing')

    def test_username_from_profile_url(self):
        self.assertEqual(tiktok_browser.username_from_url('https://www.tiktok.com/@Tech.News_1?lang=id'), 'tech.news_1')
        self.assertIsNone(tiktok_browser.username_from_url('https://www.tiktok.com/login?redirect_url=x'))
        self.assertIsNone(tiktok_browser.username_from_url('https://www.tiktok.com/foryou'))

    def test_linked_username_ignores_api_fields(self):
        # An open_id from the old API login is not a browser session.
        self.assertIsNone(tiktok_browser.linked_username({'tiktok': {'open_id': 'x', 'label': 'y'}}))
        self.assertIsNone(tiktok_browser.linked_username({'tiktok': None}))
        self.assertEqual(tiktok_browser.linked_username({'tiktok': {'browser_username': 'abc'}}), 'abc')


class ManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        story = self.root / 'outputs/one/2026-12-26/batch-a/story-1'
        story.mkdir(parents=True)
        (story / 'manifest.json').write_text('{}')
        self.rel = 'outputs/one/2026-12-26/batch-a/story-1/manifest.json'
        for patcher in (mock.patch.object(tiktok_browser, 'ROOT', self.root),
                        mock.patch.object(tiktok_browser, 'OUTPUTS', self.root / 'outputs'),
                        mock.patch.object(tiktok_browser.profiles, 'owner',
                                          side_effect=lambda f: 'one' if '/outputs/one/' in str(f) else None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_accepts_own_manifest(self):
        self.assertEqual(tiktok_browser.resolve_manifest('one', self.rel), (self.root / self.rel).resolve())

    def test_rejects_other_profile_outside_outputs_and_archive(self):
        with self.assertRaisesRegex(ValueError, 'bukan milik'):
            tiktok_browser.resolve_manifest('two', self.rel)
        for bad in ('/etc/passwd', '../x/manifest.json', 'outputs/../credentials/manifest.json', 'outputs/one/x.json'):
            with self.assertRaises(ValueError):
                tiktok_browser.resolve_manifest('one', bad)
        archived = self.root / 'outputs/one/2026-12-26/archive-a/manifest.json'
        archived.parent.mkdir(parents=True)
        archived.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'arsip'):
            tiktok_browser.resolve_manifest('one', 'outputs/one/2026-12-26/archive-a/manifest.json')

    def test_claim_blocks_repeats_and_allows_safe_retries(self):
        manifest = (self.root / self.rel).resolve()
        tiktok_browser.claim(manifest)
        self.assertEqual(tiktok_browser.read_state(manifest)['status'], 'preparing')
        # A leftover 'preparing' means the run died before a file reached TikTok: safe to retry.
        tiktok_browser.claim(manifest)
        for status in ('uploading', 'ready', 'closed', 'uncertain', 'published_by_user'):
            tiktok_browser.write_state(manifest, status)
            with self.assertRaises(ValueError):
                tiktok_browser.claim(manifest)
        for status in ('failed', 'needs_login', 'captcha'):
            tiktok_browser.write_state(manifest, status)
            tiktok_browser.claim(manifest)
        self.assertFalse(list(manifest.parent.glob('*.tmp')))

    def test_queue_waits_for_time_and_never_requeues(self):
        manifest = (self.root / self.rel).resolve()
        tiktok_browser.queue('one', self.rel, 2000)
        state = tiktok_browser.read_state(manifest)
        self.assertEqual((state['status'], state['post_at']), ('queued', 2000))
        self.assertEqual(list(tiktok_browser.due(now=1999)), [])
        self.assertEqual(list(tiktok_browser.due(now=2000)), [('one', self.rel)])
        tiktok_browser.claim(manifest)  # a queued video may still be prepared by hand
        for status in ('posting', 'published', 'uncertain'):
            tiktok_browser.write_state(manifest, status)
            with self.assertRaises(ValueError):
                tiktok_browser.queue('one', self.rel, 0)
        self.assertEqual(list(tiktok_browser.due(now=10 ** 10)), [])

    def test_queue_upload_follows_profile_and_youtube_time(self):
        manifest = (self.root / self.rel).resolve()
        manifest.write_text('{"publish_at": "2099-01-01T10:00:00+07:00"}')
        load = mock.patch.object(tiktok_browser.profiles, 'load')
        with load as loaded:
            loaded.return_value = {'name': 'one', 'tiktok': {'browser_username': 'me'}}
            self.assertIn('tidak aktif', tiktok_browser.queue_upload('one', self.rel))
            self.assertIsNone(tiktok_browser.read_state(manifest))
            loaded.return_value = {'name': 'one', 'tiktok': {'browser_username': 'me', 'auto_post': True}}
            tiktok_browser.queue_upload('one', self.rel)
            self.assertEqual(tiktok_browser.read_state(manifest)['post_at'], 4070919600)
            tiktok_browser.write_state(manifest, 'failed')
            with mock.patch.object(tiktok_browser.time, 'time', return_value=1234):
                tiktok_browser.queue_upload('one', self.rel, now=True)
            self.assertEqual(tiktok_browser.read_state(manifest)['post_at'], 1234)

    def test_due_skips_archived_and_broken_states(self):
        archived = self.root / 'outputs/one/2026-12-26/archive-a/story-1'
        archived.mkdir(parents=True)
        (archived / tiktok_browser.STATE_FILE).write_text('{"status": "queued", "post_at": 0}')
        (self.root / self.rel).with_name(tiktok_browser.STATE_FILE).write_text('{broken')
        self.assertEqual(list(tiktok_browser.due(now=10 ** 10)), [])

    def test_unreadable_state_is_never_retried(self):
        manifest = (self.root / self.rel).resolve()
        manifest.with_name(tiktok_browser.STATE_FILE).write_text('{broken')
        with self.assertRaises(ValueError):
            tiktok_browser.claim(manifest)


class PrepareTest(unittest.TestCase):
    """prepare() with the browser and checks stubbed: the identity check guards every upload."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manifest = Path(tmp.name) / 'manifest.json'
        (Path(tmp.name) / 'video.mp4').write_bytes(b'x')
        self.page = mock.MagicMock()
        context = mock.MagicMock(pages=[self.page])
        browser = mock.MagicMock()
        browser.return_value.__enter__.return_value = context
        for patcher in (
                mock.patch.object(tiktok_browser.profiles, 'load', return_value={'name': 'one', 'tiktok': {'browser_username': 'me'}}),
                mock.patch.object(tiktok_browser, 'resolve_manifest', return_value=self.manifest),
                mock.patch.object(tiktok_browser, 'validate', return_value={'title': 'T', 'description': 'D', 'video': 'video.mp4'}),
                mock.patch.object(tiktok_browser, 'session_lock', mock.MagicMock()),
                mock.patch.object(tiktok_browser, 'browser', browser),
                mock.patch.object(tiktok_browser, 'wait_closed'),
                mock.patch.object(tiktok_browser, 'fill_upload'),
                mock.patch.object(tiktok_browser, 'wait_ready')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_other_account_stops_before_upload(self):
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='someone-else'):
            with self.assertRaises(RuntimeError):
                tiktok_browser.prepare('one', 'x')
        tiktok_browser.fill_upload.assert_not_called()
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'failed')

    def test_logged_out_session_asks_for_login(self):
        with mock.patch.object(tiktok_browser, 'read_identity', return_value=None):
            with self.assertRaises(RuntimeError):
                tiktok_browser.prepare('one', 'x')
        tiktok_browser.fill_upload.assert_not_called()
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'needs_login')
        # Kept open, the owner could post by hand while the state still allowed a retry.
        tiktok_browser.wait_closed.assert_not_called()

    def test_startup_error_is_recorded(self):
        tiktok_browser.browser.side_effect = RuntimeError('Playwright belum terpasang')
        with self.assertRaises(RuntimeError):
            tiktok_browser.prepare('one', 'x')
        state = tiktok_browser.read_state(self.manifest)
        self.assertEqual((state['status'], state['message']), ('failed', 'Playwright belum terpasang'))

    def test_legacy_api_draft_blocks_prepare(self):
        self.manifest.with_name('tiktok-upload-state.json').write_text('{"status": "sent_to_inbox"}')
        with self.assertRaisesRegex(ValueError, 'API'):
            tiktok_browser.claim(self.manifest)

    def test_ready_then_closed_is_uncertain_not_success(self):
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='me'), \
                mock.patch.object(tiktok_browser, 'check_page'), \
                mock.patch.object(tiktok_browser, 'set_visibility', return_value=True):
            tiktok_browser.prepare('one', 'x')
        args = tiktok_browser.fill_upload.call_args[0]
        self.assertEqual(args[1], (self.manifest.parent / 'video.mp4').resolve())
        self.assertEqual(args[2], 'T\n\nD')
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'closed')

    def test_ready_warns_when_everyone_is_unavailable(self):
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='me'), \
                mock.patch.object(tiktok_browser, 'check_page'), \
                mock.patch.object(tiktok_browser, 'set_visibility', return_value=False), \
                mock.patch.object(tiktok_browser, 'write_state', wraps=tiktok_browser.write_state) as write:
            tiktok_browser.prepare('one', 'x')
        ready = next(c for c in write.call_args_list if c.args[1] == 'ready')
        self.assertIn('Everyone', ready.args[2])

    def test_failure_after_file_selected_is_uncertain(self):
        tiktok_browser.fill_upload.side_effect = lambda *a, **kw: kw['on_selected']()
        tiktok_browser.wait_ready.side_effect = tiktok_browser.Blocked('failed', 'timeout')
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='me'), \
                mock.patch.object(tiktok_browser, 'check_page'), \
                mock.patch.object(tiktok_browser, 'set_visibility', return_value=True):
            with self.assertRaises(RuntimeError):
                tiktok_browser.prepare('one', 'x')
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'uncertain')

    def test_post_mode_posts_and_records_published(self):
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='me'), \
                mock.patch.object(tiktok_browser, 'check_page'), \
                mock.patch.object(tiktok_browser, 'set_visibility', return_value=True), \
                mock.patch.object(tiktok_browser, 'post_video') as post:
            tiktok_browser.prepare('one', 'x', post=True)
        post.assert_called_once()
        tiktok_browser.wait_closed.assert_not_called()
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'published')

    def test_post_mode_never_posts_without_everyone(self):
        tiktok_browser.fill_upload.side_effect = lambda *a, **kw: kw['on_selected']()
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='me'), \
                mock.patch.object(tiktok_browser, 'check_page'), \
                mock.patch.object(tiktok_browser, 'set_visibility', return_value=False), \
                mock.patch.object(tiktok_browser, 'post_video') as post:
            with self.assertRaises(RuntimeError):
                tiktok_browser.prepare('one', 'x', post=True)
        post.assert_not_called()
        state = tiktok_browser.read_state(self.manifest)
        # Nothing was posted and the browser closed, so it is safe to try again.
        self.assertEqual(state['status'], 'failed')
        self.assertIn('Everyone', state['message'])

    def test_post_mode_failure_after_click_is_uncertain(self):
        tiktok_browser.fill_upload.side_effect = lambda *a, **kw: kw['on_selected']()
        with mock.patch.object(tiktok_browser, 'read_identity', return_value='me'), \
                mock.patch.object(tiktok_browser, 'check_page'), \
                mock.patch.object(tiktok_browser, 'set_visibility', return_value=True), \
                mock.patch.object(tiktok_browser, 'post_video', side_effect=tiktok_browser.Blocked('failed', 'no list')):
            with self.assertRaises(RuntimeError):
                tiktok_browser.prepare('one', 'x', post=True)
        self.assertEqual(tiktok_browser.read_state(self.manifest)['status'], 'uncertain')

    def test_unlinked_profile_rejected(self):
        tiktok_browser.profiles.load.return_value = {'name': 'one', 'tiktok': {'open_id': 'api'}}
        with self.assertRaisesRegex(ValueError, 'belum terhubung'):
            tiktok_browser.prepare('one', 'x')
        self.assertFalse(self.manifest.with_name(tiktok_browser.STATE_FILE).exists())


@unittest.skipUnless(playwright_ready(), 'Playwright Chromium not installed')
class FixturePageTest(unittest.TestCase):
    """Selectors and step order against a local page; says nothing about TikTok's real page."""

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.video = Path(tmp.name) / 'video.mp4'
        self.video.write_bytes(b'\0' * 64)

    def test_fills_file_and_caption_waits_ready_and_never_posts(self):
        self.page.set_content(UPLOAD_PAGE)
        tiktok_browser.fill_upload(self.page, self.video, 'Judul\n\nDeskripsi #ai')
        self.assertEqual(self.page.eval_on_selector('#file', 'e => e.files[0].name'), 'video.mp4')
        tiktok_browser.wait_ready(self.page, timeout=5)
        # A plain contenteditable renders the empty line as its own block; TikTok's editor is Draft.js.
        self.assertEqual(re.sub(r'\n+', '\n', self.page.inner_text('#caption').strip()), 'Judul\nDeskripsi #ai')
        self.assertFalse(self.page.evaluate('!!window.posted'))

    def test_ready_times_out_with_clear_error(self):
        self.page.set_content(UPLOAD_PAGE.replace("bar.hidden = true; document.getElementById('post').disabled = false;", ''))
        tiktok_browser.fill_upload(self.page, self.video, 'x')
        with self.assertRaisesRegex(tiktok_browser.Blocked, 'siap'):
            tiktok_browser.wait_ready(self.page, timeout=1)

    def test_waits_for_owner_to_answer_tiktok_dialog(self):
        self.page.set_content(UPLOAD_PAGE.replace('</body>', DIALOG.replace('CLOSE_AFTER', '1500') + '</body>'))
        notes = []
        tiktok_browser.fill_upload(self.page, self.video, 'Judul', on_dialog=notes.append)
        self.assertTrue(self.page.evaluate('window.ownerClosed'))
        self.assertFalse(self.page.evaluate('!!window.choice'))  # the setting is the owner's choice
        self.assertEqual(self.page.inner_text('#caption').strip(), 'Judul')
        self.assertEqual(self.page.inner_text('#other'), 'not the caption')
        self.assertEqual(len(notes), 1)

    def test_unanswered_dialog_times_out_clearly(self):
        self.page.set_content(UPLOAD_PAGE.replace('</body>', DIALOG.replace('CLOSE_AFTER', '0') + '</body>'))
        with self.assertRaisesRegex(tiktok_browser.Blocked, '(?i)dialog'):
            tiktok_browser.fill_upload(self.page, self.video, 'x', timeout=1)

    def test_dismisses_feature_tour_over_caption(self):
        self.page.set_content(UPLOAD_PAGE.replace('</body>', TOUR + '</body>'))
        tiktok_browser.fill_upload(self.page, self.video, 'Judul', timeout=2)
        self.assertEqual(self.page.inner_text('#caption').strip(), 'Judul')

    def test_sets_visibility_to_everyone(self):
        self.page.set_content(UPLOAD_PAGE.replace('</body>', VISIBILITY.replace('OPTIONS', PUBLIC) + '</body>'))
        self.assertTrue(tiktok_browser.set_visibility(self.page))
        self.assertEqual(self.page.inner_text('#vis'), 'Everyone')
        self.assertTrue(self.page.locator('#pop').is_hidden())

    def test_private_account_has_no_everyone(self):
        self.page.set_content(UPLOAD_PAGE.replace('</body>', VISIBILITY.replace('OPTIONS', PRIVATE) + '</body>'))
        self.assertFalse(tiktok_browser.set_visibility(self.page))
        self.assertEqual(self.page.inner_text('#vis'), 'Followers')
        self.assertTrue(self.page.locator('#pop').is_hidden())

    def test_marks_uploading_before_the_file_is_sent(self):
        self.page.set_content(UPLOAD_PAGE)
        seen = []
        tiktok_browser.fill_upload(self.page, self.video, 'x',
                                   on_selected=lambda: seen.append(self.page.eval_on_selector('#file', 'e => e.files.length')))
        self.assertEqual(seen, [0])

    def test_post_confirms_continue_and_waits_for_content_list(self):
        self.page.set_content(UPLOAD_PAGE.replace('</body>', CONFIRM + '</body>'))
        tiktok_browser.fill_upload(self.page, self.video, 'x')
        tiktok_browser.wait_ready(self.page, timeout=5)
        tiktok_browser.post_video(self.page, timeout=5)
        self.assertTrue(self.page.evaluate('window.posted && window.confirmed'))

    def test_post_without_content_list_is_an_error(self):
        self.page.set_content(UPLOAD_PAGE)
        tiktok_browser.fill_upload(self.page, self.video, 'x')
        tiktok_browser.wait_ready(self.page, timeout=5)
        with self.assertRaises(tiktok_browser.Blocked):
            tiktok_browser.post_video(self.page, timeout=1)

    def test_missing_upload_field_is_a_clear_error(self):
        self.page.set_content('<html><body>changed</body></html>')
        with self.assertRaisesRegex(tiktok_browser.Blocked, 'berubah'):
            tiktok_browser.fill_upload(self.page, self.video, 'x', timeout=1)

    def test_captcha_stops_automation(self):
        self.page.set_content(CAPTCHA_PAGE)
        with self.assertRaises(tiktok_browser.Blocked) as caught:
            tiktok_browser.check_page(self.page)
        self.assertEqual(caught.exception.status, 'captcha')


class WorkerTest(unittest.TestCase):
    """The HTTP worker on a random port, with child processes stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.creds = Path(tmp.name)
        self.spawned = []
        for patcher in (mock.patch.object(tiktok_browser.profiles, 'CREDENTIALS', self.creds),
                        mock.patch.object(tiktok_browser, 'TOKEN_FILE', self.creds / 'tiktok-worker.token'),
                        mock.patch.object(tiktok_browser.profiles, 'names', return_value=['one', 'two']),
                        mock.patch.object(tiktok_browser.profiles, 'load', side_effect=self.load),
                        mock.patch.object(tiktok_browser, 'resolve_manifest', side_effect=self.resolve),
                        mock.patch.object(tiktok_browser, 'spawn', side_effect=self.spawn),
                        mock.patch.dict(tiktok_browser.RUNNING, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.token = tiktok_browser.ensure_token()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), tiktok_browser.Worker)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'

    def load(self, name):
        if name not in ('one', 'two'):
            raise ValueError('not found')
        return {'name': name, 'tiktok': {'browser_username': 'me'}}

    def resolve(self, name, rel):
        if name != 'one':
            raise ValueError('bukan milik')
        return Path('/x') / rel

    def spawn(self, name, op, *extra):
        proc = mock.MagicMock()
        proc.poll.return_value = None
        self.spawned.append((name, op, extra))
        return proc

    def request(self, path, body=None, token=None, host=None):
        headers = {'Authorization': f'Bearer {self.token if token is None else token}'}
        if host:
            headers['Host'] = host
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method='POST' if data else 'GET')
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read() or b'{}')

    def test_token_file_is_private(self):
        self.assertEqual(tiktok_browser.TOKEN_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(tiktok_browser.ensure_token(), self.token)

    def test_rejects_missing_token_and_foreign_host(self):
        self.assertEqual(self.request('/status', token='wrong')[0], 401)
        self.assertEqual(self.request('/status', host='evil.example')[0], 403)
        self.assertEqual(self.request('/status', host='host.docker.internal:8767')[0], 200)

    def test_only_known_operations(self):
        self.assertEqual(self.request('/shell', {'profile': 'one'})[0], 404)
        self.assertEqual(self.request('/login', {'profile': '../x'})[0], 400)
        self.assertEqual(self.request('/login', {'profile': 'nobody'})[0], 400)
        self.assertEqual(self.spawned, [])

    def test_one_operation_per_profile(self):
        self.assertEqual(self.request('/login', {'profile': 'one'})[0], 200)
        status, body = self.request('/prepare', {'profile': 'one', 'manifest': 'outputs/one/m/manifest.json'})
        self.assertEqual(status, 409)
        self.assertEqual(self.request('/login', {'profile': 'two'})[0], 200)
        self.assertEqual([s[:2] for s in self.spawned], [('one', 'login'), ('two', 'login')])
        state = self.request('/status')[1]['profiles']
        self.assertEqual(state['one']['running'], 'login')

    def test_prepare_checks_owner_before_spawning(self):
        self.assertEqual(self.request('/prepare', {'profile': 'two', 'manifest': 'outputs/one/m/manifest.json'})[0], 400)
        status, _ = self.request('/prepare', {'profile': 'one', 'manifest': 'outputs/one/m/manifest.json'})
        self.assertEqual(status, 200)
        self.assertEqual(self.spawned, [('one', 'prepare', ('outputs/one/m/manifest.json',))])
        self.assertEqual(self.request('/status')[1]['profiles']['one']['manifest'], 'outputs/one/m/manifest.json')

    def test_prepare_can_ask_to_post(self):
        self.request('/prepare', {'profile': 'one', 'manifest': 'outputs/one/m/manifest.json', 'post': True})
        self.assertEqual(self.spawned, [('one', 'prepare', ('outputs/one/m/manifest.json', '--post'))])

    def test_due_videos_start_one_post_per_profile(self):
        rows = [('one', 'outputs/one/a/manifest.json'), ('one', 'outputs/one/b/manifest.json')]
        with mock.patch.object(tiktok_browser, 'due', return_value=rows):
            tiktok_browser.run_due()
        self.assertEqual(self.spawned, [('one', 'prepare', ('outputs/one/a/manifest.json', '--post'))])

    def test_lock_held_elsewhere_counts_as_running(self):
        # A child from an earlier worker, or a CLI run, holds the lock but is not in RUNNING.
        with tiktok_browser.session_lock('one'):
            self.assertEqual(self.request('/status')[1]['profiles']['one']['running'], 'browser')
            self.assertEqual(self.request('/login', {'profile': 'one'})[0], 409)
        self.assertIsNone(self.request('/status')[1]['profiles']['one']['running'])
        self.assertEqual(self.spawned, [])

    def test_disconnect_removes_only_that_session(self):
        for name in ('one', 'two'):
            (tiktok_browser.session_path(name) / 'Default').mkdir(parents=True)
        self.assertEqual(self.request('/disconnect', {'profile': 'one'})[0], 200)
        self.assertFalse(tiktok_browser.session_path('one').exists())
        self.assertTrue(tiktok_browser.session_path('two').exists())

    def test_status_never_contains_session_files(self):
        (tiktok_browser.session_path('one') / 'Cookies').parent.mkdir(parents=True)
        (tiktok_browser.session_path('one') / 'Cookies').write_text('sessionid=secret')
        status, body = self.request('/status')
        self.assertTrue(body['profiles']['one']['session'])
        self.assertNotIn('secret', json.dumps(body))


class ClientTest(unittest.TestCase):
    def test_worker_down_gives_instructions(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(tiktok_browser, 'TOKEN_FILE', Path(temp) / 'missing'):
            with self.assertRaisesRegex(ValueError, 'tiktok_browser.py serve'):
                tiktok_browser.call('/status')
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(tiktok_browser, 'TOKEN_FILE', Path(temp) / 'token'), \
                mock.patch.object(tiktok_browser, 'worker_url', return_value='http://127.0.0.1:9'):
            (Path(temp) / 'token').write_text('t')
            with self.assertRaisesRegex(ValueError, 'tiktok_browser.py serve'):
                tiktok_browser.call('/status')


if __name__ == '__main__':
    unittest.main()
