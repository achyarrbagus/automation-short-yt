import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import instagram  # noqa: E402
import profiles  # noqa: E402
import store  # noqa: E402

TOKEN = 'LONG-LIVED-SECRET-TOKEN'
PUBLISH_SCOPE = {'permission': 'instagram_content_publish', 'status': 'granted'}


def page(name, account_id=None, username=None):
    item = {'id': 'page-' + name, 'name': name}
    if account_id:
        item['instagram_business_account'] = {'id': account_id, 'username': username}
    return item


class FakeMeta:
    """Stands in for instagram.request and instagram.upload_video; records every call in order."""

    def __init__(self, pages=(), permissions=(PUBLISH_SCOPE,), statuses=('IN_PROGRESS', 'FINISHED')):
        self.pages = list(pages)
        self.permissions = list(permissions)
        self.statuses = list(statuses)
        self.calls = []
        self.fail = {}

    def request(self, method, path, params=None, token=None):
        params = params or {}
        key = path.split('/')[-1] if path.startswith('ig-') else path
        self.calls.append((method, key, params))
        if key in self.fail:
            raise self.fail[key]
        if path == 'oauth/access_token':
            if 'code' in params:
                return {'access_token': 'SHORT-TOKEN', 'expires_in': 3600}
            return {'access_token': TOKEN, 'token_type': 'bearer', 'expires_in': 60 * 86400}
        if path == 'me/permissions':
            return {'data': self.permissions}
        if path == 'me/accounts':
            return {'data': self.pages}
        if path == 'ig-1/media' and method == 'POST':
            return {'id': 'container-1'}
        if path == 'container-1':
            if 'status_code' in params.get('fields', ''):
                status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
                return {'status_code': status, 'status': 'Error: video codec unsupported' if status == 'ERROR' else ''}
        if path == 'ig-1/media_publish':
            return {'id': 'media-1'}
        if path == 'media-1':
            return {'permalink': 'https://www.instagram.com/reel/abc/'}
        raise AssertionError(f'unexpected call {method} {path}')

    def upload(self, container_id, token, video):
        self.calls.append(('POST', 'UPLOAD', {'container_id': container_id}))
        if 'upload' in self.fail:
            raise self.fail['upload']

    def names(self):
        return [c[1] for c in self.calls]


class InstagramTestCase(unittest.TestCase):
    """Temp database, credentials and outputs; Meta and ffprobe are mocked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for patcher in (mock.patch.object(store, 'DB', self.root / 'credentials' / 'studio.db'),
                        mock.patch.object(store, '_ready', False),
                        mock.patch.object(store, 'dotenv', lambda key: ''),
                        mock.patch.object(store, 'LEGACY_PROFILES', self.root / 'profiles'),
                        mock.patch.object(profiles, 'ROOT', self.root),
                        mock.patch.object(profiles, 'CREDENTIALS', self.root / 'credentials'),
                        mock.patch.object(instagram.time, 'sleep', lambda s: None),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for key in ('INSTAGRAM_APP_ID', 'INSTAGRAM_APP_SECRET', 'INSTAGRAM_REDIRECT_PORT'):
            os.environ.pop(key, None)
        store.save_settings({'INSTAGRAM_APP_ID': 'app-id', 'INSTAGRAM_APP_SECRET': 'app-secret'})
        profiles.create('p', {})
        profiles.create('q', {})
        self.meta = FakeMeta(pages=[page('One', 'ig-1', 'one')])

    def patched(self):
        stack = mock.patch.multiple(instagram, request=mock.DEFAULT, upload_video=mock.DEFAULT,
                                    receive_code=mock.DEFAULT, validate=mock.DEFAULT)
        mocks = stack.start()
        self.addCleanup(stack.stop)
        mocks['request'].side_effect = self.meta.request
        mocks['upload_video'].side_effect = self.meta.upload
        mocks['receive_code'].return_value = 'auth-code'
        mocks['validate'].side_effect = lambda manifest: json.loads(Path(manifest).read_text(encoding='utf-8'))
        return mocks

    def login(self, name='p'):
        with mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            instagram.authorize(profiles.load(name))
        return out.getvalue()

    def link(self, name='p', account_id='ig-1', username='one', expires_in=60 * 86400):
        instagram.save_token(instagram.token_path(profiles.load(name)),
                             {'access_token': TOKEN, 'expires_in': expires_in})
        profiles.update(name, instagram={'account_id': account_id, 'username': username, 'candidates': []})

    def manifest(self, name='p', size=1000):
        story = self.root / 'outputs' / name / 'batch' / 'story'
        story.mkdir(parents=True)
        (story / 'video.mp4').write_bytes(b'\0' * size)
        manifest = story / 'manifest.json'
        manifest.write_text(json.dumps({'title': 'Judul', 'description': 'Deskripsi https://a.example https://b.example',
                                        'video': 'video.mp4', 'publish_at': '2026-12-25T12:00:00+07:00',
                                        'sources': ['https://a.example', 'https://b.example']}), encoding='utf-8')
        return manifest

    def publish(self, manifest, name='p', **kw):
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            return instagram.publish(profiles.load(name), manifest, **kw)

    def state(self, manifest, file=instagram.STATE_FILE):
        return json.loads(manifest.with_name(file).read_text(encoding='utf-8'))


class AuthTest(InstagramTestCase):
    def test_auth_single_account_linked(self):
        self.patched()
        self.meta.pages.append(page('No IG'))
        self.login()
        linked = profiles.raw('p')['instagram']
        self.assertEqual((linked['account_id'], linked['username']), ('ig-1', 'one'))
        self.assertFalse(linked.get('candidates'))
        self.assertTrue(instagram.token_path(profiles.load('p')).exists())
        info = instagram.token_info(profiles.load('p'))
        self.assertFalse(info['expired'])
        self.assertFalse(info['expires_soon'])
        self.assertNotIn('access_token', info)

    def test_auth_multiple_accounts_candidates(self):
        self.meta.pages.append(page('Two', 'ig-2', 'two'))
        self.patched()
        out = self.login()
        self.assertIn('Pilih akun Instagram di aplikasi', out)
        linked = profiles.raw('p')['instagram']
        self.assertFalse(linked['account_id'])
        self.assertEqual(linked['candidates'], [{'account_id': 'ig-1', 'username': 'one', 'page': 'One'},
                                                {'account_id': 'ig-2', 'username': 'two', 'page': 'Two'}])
        self.assertTrue(instagram.token_path(profiles.load('p')).exists())

    def test_auth_without_publish_scope_saves_nothing(self):
        self.meta.permissions = [{'permission': 'instagram_basic', 'status': 'granted'},
                                 {'permission': 'instagram_content_publish', 'status': 'declined'}]
        self.patched()
        with self.assertRaises(SystemExit):
            self.login()
        self.assertFalse(instagram.token_path(profiles.load('p')).exists())
        self.assertIsNone(profiles.raw('p').get('instagram'))

    def test_auth_other_account_rejected_for_linked_profile(self):
        profiles.update('p', instagram={'account_id': 'ig-9', 'username': 'old', 'candidates': []})
        self.patched()
        with self.assertRaises(SystemExit):
            self.login()
        self.assertFalse(instagram.token_path(profiles.load('p')).exists())
        self.assertEqual(profiles.raw('p')['instagram']['account_id'], 'ig-9')

    def test_auth_url_and_redirect(self):
        mocks = self.patched()
        self.login()
        url, uri, state = mocks['receive_code'].call_args.args
        self.assertTrue(url.startswith('https://www.facebook.com/v24.0/dialog/oauth?'))
        self.assertIn('instagram_content_publish', url)
        self.assertEqual(uri, 'http://localhost:3456/callback/')
        self.assertIn('state=' + state, url)
        self.assertTrue(instagram.configured())
        store.save_settings({'INSTAGRAM_APP_SECRET': ''})
        self.assertFalse(instagram.configured())

    def test_token_file_private(self):
        self.patched()
        self.login()
        path = instagram.token_path(profiles.load('p'))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text())['access_token'], TOKEN)
        with store.connect() as con:
            dump = ''.join(row[0] for row in con.execute('SELECT data FROM profiles'))
        self.assertNotIn(TOKEN, dump)
        self.assertNotIn('SHORT-TOKEN', dump)

    def test_select_account_must_be_candidate(self):
        self.meta.pages.append(page('Two', 'ig-2', 'two'))
        self.patched()
        self.login()
        with self.assertRaises(ValueError):
            instagram.select_account('p', 'ig-3')
        self.assertFalse(profiles.raw('p')['instagram']['account_id'])
        instagram.select_account('p', 'ig-2')
        linked = profiles.raw('p')['instagram']
        self.assertEqual((linked['account_id'], linked['username']), ('ig-2', 'two'))

    def test_disconnect(self):
        self.link()
        instagram.disconnect('p')
        self.assertFalse(instagram.token_path(profiles.load('p')).exists())
        self.assertIsNone(profiles.raw('p')['instagram'])
        self.assertIsNone(instagram.token_info(profiles.load('p')))

    def test_token_expires_soon(self):
        self.link(expires_in=3 * 86400)
        info = instagram.token_info(profiles.load('p'))
        self.assertTrue(info['expires_soon'])
        self.assertFalse(info['expired'])


class PublishTest(InstagramTestCase):
    def test_publish_happy_path(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        state = self.publish(manifest)
        self.assertEqual(self.meta.names(), ['media', 'UPLOAD', 'container-1', 'container-1',
                                             'media_publish', 'media-1'])
        media_params = self.meta.calls[0][2]
        self.assertEqual(media_params['media_type'], 'REELS')
        self.assertEqual(media_params['upload_type'], 'resumable')
        self.assertEqual(media_params['caption'], 'Judul\n\nDeskripsi https://a.example https://b.example')
        self.assertEqual(self.meta.calls[4][2], {'creation_id': 'container-1'})
        saved = self.state(manifest)
        self.assertEqual(state, saved)
        self.assertEqual(saved['status'], 'published')
        self.assertEqual((saved['media_id'], saved['container_id'], saved['account_id'], saved['username']),
                         ('media-1', 'container-1', 'ig-1', 'one'))
        self.assertEqual(saved['permalink'], 'https://www.instagram.com/reel/abc/')
        self.assertNotIn(TOKEN, manifest.with_name(instagram.STATE_FILE).read_text())

    def test_custom_caption(self):
        self.link()
        self.patched()
        self.publish(self.manifest(), caption_text='Caption baru')
        self.assertEqual(self.meta.calls[0][2]['caption'], 'Caption baru')

    def test_caption_truncated(self):
        text = instagram.caption({'title': 'T', 'description': 'x' * 3000})
        self.assertEqual(len(text), 2200)
        self.assertTrue(text.endswith('…'))

    def test_dry_run_stops_before_publish(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        state = self.publish(manifest, dry_run=True)
        self.assertNotIn('media_publish', self.meta.names())
        self.assertFalse(manifest.with_name(instagram.STATE_FILE).exists())
        self.assertEqual(self.state(manifest, instagram.TEST_STATE_FILE), state)
        self.assertEqual(state['container_id'], 'container-1')

    def test_processing_error_marks_failed(self):
        self.meta.statuses = ['ERROR']
        self.link()
        self.patched()
        manifest = self.manifest()
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        saved = self.state(manifest)
        self.assertEqual(saved['status'], 'failed')
        self.assertIn('ERROR', saved['error'])
        self.assertIn('codec', saved['error'])
        self.assertNotIn('media_publish', self.meta.names())
        # A failure before publishing may be retried.
        self.meta.statuses = ['FINISHED']
        self.assertEqual(self.publish(manifest)['status'], 'published')

    def test_processing_timeout_marks_failed(self):
        self.meta.statuses = ['IN_PROGRESS']
        self.link()
        self.patched()
        manifest = self.manifest()
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        self.assertEqual(self.state(manifest)['status'], 'failed')
        self.assertEqual(self.meta.names().count('container-1'), 120)

    def test_second_publish_refused(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        self.publish(manifest)
        count = len(self.meta.calls)
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        self.assertEqual(len(self.meta.calls), count)

    def test_running_publish_refused(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        manifest.with_name(instagram.STATE_FILE).write_text(json.dumps({'status': 'uploading'}))
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        self.assertEqual(self.meta.calls, [])

    def lost_response(self, container_status):
        self.link()
        self.patched()
        manifest = self.manifest()
        self.meta.statuses = ['FINISHED']
        self.meta.fail['media_publish'] = TimeoutError('timed out')
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        self.assertEqual(self.state(manifest)['status'], 'publishing')
        self.assertFalse(self.state(manifest).get('media_id'))
        self.meta.calls.clear()
        self.meta.statuses = [container_status]
        return manifest

    def test_lost_publish_response_recovery(self):
        manifest = self.lost_response('PUBLISHED')
        state = self.publish(manifest)
        self.assertEqual(state['status'], 'published')
        self.assertEqual(self.state(manifest)['status'], 'published')
        self.assertNotIn('media_publish', self.meta.names())

        self.remove_story(manifest)
        manifest = self.lost_response('IN_PROGRESS')
        with self.assertRaises(SystemExit) as raised:
            self.publish(manifest)
        self.assertIn('Status publikasi tidak pasti; periksa akun Instagram sebelum mencoba lagi', str(raised.exception))
        self.assertNotIn('media_publish', self.meta.names())
        self.assertEqual(self.state(manifest)['status'], 'publishing')

    def remove_story(self, manifest):
        for file in manifest.parent.iterdir():
            file.unlink()
        manifest.parent.rmdir()
        del self.meta.fail['media_publish']

    def test_expired_token_refuses(self):
        self.link(expires_in=-10)
        self.patched()
        manifest = self.manifest()
        self.assertTrue(instagram.token_info(profiles.load('p'))['expired'])
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        self.assertEqual(self.meta.calls, [])
        self.assertFalse(manifest.with_name(instagram.STATE_FILE).exists())

    def test_error_redacts_token(self):
        # The real request() parses Meta's error body; only urlopen is mocked.
        self.link()
        body = json.dumps({'error': {'message': f'Bad call https://x?access_token={TOKEN}&a=1 token {TOKEN}',
                                     'code': 100}}).encode()
        error = urllib.error.HTTPError('https://graph.facebook.com', 400, 'Bad Request', {}, io.BytesIO(body))
        manifest = self.manifest()
        with mock.patch.object(instagram, 'validate', lambda m: json.loads(Path(m).read_text())), \
                mock.patch.object(instagram.urllib.request, 'urlopen', side_effect=error) as urlopen, \
                mock.patch('sys.stdout', new_callable=io.StringIO) as out, \
                self.assertRaises(SystemExit) as raised:
            instagram.publish(profiles.load('p'), manifest)
        self.assertTrue(urlopen.called)
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertIn('access_token=', str(raised.exception))
        self.assertNotIn(TOKEN, out.getvalue())
        saved = self.state(manifest)
        self.assertEqual(saved['status'], 'failed')
        self.assertNotIn(TOKEN, json.dumps(saved))

    def test_manifest_of_other_profile_refused(self):
        self.link()
        self.patched()
        manifest = self.manifest('q')
        with self.assertRaises(SystemExit):
            self.publish(manifest, 'p')
        self.assertEqual(self.meta.calls, [])
        self.assertFalse(manifest.with_name(instagram.STATE_FILE).exists())

    def test_video_too_large_refused(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        with mock.patch.object(instagram, 'MAX_SIZE', 999), self.assertRaises(SystemExit):
            self.publish(manifest)
        self.assertEqual(self.meta.calls, [])
        self.assertFalse(manifest.with_name(instagram.STATE_FILE).exists())

    def test_unlinked_profile_refused(self):
        self.patched()
        with self.assertRaises(SystemExit):
            self.publish(self.manifest())
        self.assertEqual(self.meta.calls, [])


if __name__ == '__main__':
    unittest.main()
