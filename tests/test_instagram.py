import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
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


def http_error(status, body):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return urllib.error.HTTPError('https://graph.facebook.com/v24.0/x', status, 'error', {}, io.BytesIO(data))


def meta_error(status, body):
    """The MetaError the real send() raises for this HTTP error response."""
    with mock.patch.object(instagram.urllib.request, 'urlopen', side_effect=http_error(status, body)):
        try:
            instagram.request('POST', 'ig-1/media_publish', {'creation_id': 'c'}, TOKEN)
        except instagram.MetaError as error:
            return error
    raise AssertionError('no MetaError')


class Response:
    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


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


class FixRoundTest(InstagramTestCase):
    def failed_publish(self, error):
        self.link()
        self.patched()
        manifest = self.manifest()
        self.meta.statuses = ['FINISHED']
        self.meta.fail['media_publish'] = error
        with self.assertRaises(SystemExit):
            self.publish(manifest)
        return manifest

    def test_definite_publish_rejection_allows_retry(self):
        error = meta_error(400, {'error': {'message': 'Media ID is not available', 'code': 9007,
                                           'error_subcode': 2207027, 'fbtrace_id': 'T1'}})
        self.assertTrue(error.definite)
        manifest = self.failed_publish(error)
        saved = self.state(manifest)
        self.assertEqual(saved['status'], 'failed')
        self.assertIn('9007/2207027: Media ID is not available (fbtrace_id T1)', saved['error'])
        del self.meta.fail['media_publish']
        self.meta.calls.clear()
        self.assertEqual(self.publish(manifest)['status'], 'published')
        self.assertEqual(self.meta.names()[0], 'media')  # a fresh container, then a new publish
        self.assertIn('media_publish', self.meta.names())

    def test_server_error_on_publish_stays_publishing(self):
        error = meta_error(500, {'error': {'message': 'Internal error', 'code': 100}})
        self.assertFalse(error.definite)
        manifest = self.failed_publish(error)
        self.assertEqual(self.state(manifest)['status'], 'publishing')

    def test_uncertain_meta_errors(self):
        for status, body in ((400, {'error': {'message': 'x', 'code': 100, 'is_transient': True}}),
                             (400, {'error': {'message': 'x', 'code': 1}}),
                             (400, {'error': {'message': 'x', 'code': 2}}),
                             (400, {'error': {'message': 'x', 'code': 4}}),
                             (403, {'error': {'message': 'x', 'code': 32}}),
                             (502, b'<html>bad gateway</html>')):
            with self.subTest(status=status, body=body):
                self.assertFalse(meta_error(status, body).definite)
        with mock.patch.object(instagram.urllib.request, 'urlopen', side_effect=TimeoutError('timed out')), \
                self.assertRaises(instagram.MetaError) as raised:
            instagram.request('GET', 'x', token=TOKEN)
        self.assertFalse(raised.exception.definite)
        error = meta_error(400, {'error': {'message': 'Invalid parameter', 'code': 100}})
        self.assertTrue(error.definite)
        self.assertEqual(str(error), 'Meta error 100: Invalid parameter')

    def test_rupload_debug_message(self):
        body = {'debug_info': {'message': f'Bad file_size for token {TOKEN}', 'retriable': False}}
        video = self.root / 'v.mp4'
        video.write_bytes(b'\0' * 10)
        with mock.patch.object(instagram.urllib.request, 'urlopen', side_effect=http_error(400, body)), \
                self.assertRaises(instagram.MetaError) as raised:
            instagram.upload_video('container-1', TOKEN, video)
        self.assertIn('Bad file_size', str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_missing_id(self):
        self.link()
        self.patched()
        self.meta.request = mock.Mock(return_value={})
        instagram.request.side_effect = self.meta.request
        manifest = self.manifest()
        with self.assertRaises(SystemExit) as raised:
            self.publish(manifest)
        self.assertIn('Respons Meta tanpa id', str(raised.exception))
        self.assertEqual(self.state(manifest)['status'], 'failed')

    def test_dry_run_may_repeat(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        self.publish(manifest, dry_run=True)
        self.meta.statuses = ['FINISHED']
        self.assertEqual(self.publish(manifest, dry_run=True)['status'], 'ready')
        self.assertEqual(self.meta.names().count('media'), 2)

    def test_corrupt_state(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        manifest.with_name(instagram.STATE_FILE).write_text('{"status": "publ')
        with self.assertRaises(SystemExit) as raised:
            self.publish(manifest)
        self.assertEqual(str(raised.exception), f'File status Instagram rusak; periksa {instagram.STATE_FILE}')
        self.assertEqual(self.meta.calls, [])

    def test_invalid_redirect_port(self):
        store.save_settings({'INSTAGRAM_REDIRECT_PORT': 'abc'})
        with self.assertRaises(ValueError) as raised:
            instagram.redirect_uri()
        self.assertIn('INSTAGRAM_REDIRECT_PORT', str(raised.exception))
        store.save_settings({'INSTAGRAM_REDIRECT_PORT': '4000'})
        self.assertEqual(instagram.redirect_uri(), 'http://localhost:4000/callback/')

    def test_config_id_replaces_scope(self):
        store.save_settings({'INSTAGRAM_CONFIG_ID': 'cfg-42'})
        mocks = self.patched()
        self.login()
        url = mocks['receive_code'].call_args.args[0]
        query = instagram.urllib.parse.parse_qs(instagram.urllib.parse.urlparse(url).query)
        self.assertEqual(query['config_id'], ['cfg-42'])
        self.assertNotIn('scope', query)
        self.assertIn('me/permissions', self.meta.names())  # the scope check still runs

    def test_config_id_login_without_publish_permission(self):
        store.save_settings({'INSTAGRAM_CONFIG_ID': 'cfg-42'})
        self.meta.permissions = [{'permission': 'instagram_basic', 'status': 'granted'}]
        self.patched()
        with self.assertRaises(SystemExit):
            self.login()
        self.assertFalse(instagram.token_path(profiles.load('p')).exists())

    def test_scope_from_token_response(self):
        self.patched()
        real = self.meta.request

        def with_scope(method, path, params=None, token=None):
            result = real(method, path, params, token)
            return {**result, 'scope': 'instagram_basic'} if path == 'oauth/access_token' and 'code' in params else result
        instagram.request.side_effect = with_scope
        with self.assertRaises(SystemExit):
            self.login()
        self.assertNotIn('me/permissions', self.meta.names())
        self.assertFalse(instagram.token_path(profiles.load('p')).exists())


class WireTest(InstagramTestCase):
    """Only urlopen is mocked: the real Request objects sent to Meta are inspected."""

    def fake_urlopen(self, req, timeout=None):
        self.sent.append(req)
        url = urllib.parse.urlparse(req.full_url)
        query = urllib.parse.parse_qs(url.query)
        path = url.path.removeprefix('/v24.0/')
        if url.netloc == 'rupload.facebook.com':
            return Response({'success': True})
        if path == 'oauth/access_token':
            return Response({'access_token': 'SHORT-TOKEN'} if 'code' in query else
                            {'access_token': TOKEN, 'token_type': 'bearer', 'expires_in': 5184000})
        routes = {'me/permissions': {'data': [PUBLISH_SCOPE]},
                  'me/accounts': {'data': [page('One', 'ig-1', 'one')]},
                  'ig-1/media': {'id': 'container-1'},
                  'container-1': {'status_code': 'FINISHED'},
                  'ig-1/media_publish': {'id': 'media-1'},
                  'media-1': {'permalink': 'https://www.instagram.com/reel/abc/'}}
        return Response(routes[path])

    def test_requests_on_the_wire(self):
        self.sent = []
        manifest = self.manifest(size=1234)
        with mock.patch.object(instagram.urllib.request, 'urlopen', side_effect=self.fake_urlopen), \
                mock.patch.object(instagram, 'receive_code', return_value='auth-code'), \
                mock.patch.object(instagram, 'validate', lambda m: json.loads(Path(m).read_text())), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            instagram.authorize(profiles.load('p'))
            instagram.publish(profiles.load('p'), manifest)
        self.assertNotIn(TOKEN, out.getvalue())
        self.assertNotIn('SHORT-TOKEN', out.getvalue())
        self.assertNotIn('app-secret', out.getvalue())
        self.assertEqual(self.state(manifest)['status'], 'published')

        def params(req):
            raw = req.data if req.get_method() == 'POST' else urllib.parse.urlparse(req.full_url).query
            return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode() if isinstance(raw, bytes) else raw).items()}

        for req in self.sent:
            if req.get_method() == 'GET':
                self.assertIsNone(req.data)
            elif 'rupload' not in req.full_url:
                self.assertEqual(urllib.parse.urlparse(req.full_url).query, '')  # POST: token only in the body
                self.assertNotIn(TOKEN, req.full_url)
        exchange = [params(r) for r in self.sent if r.full_url.startswith(instagram.API + '/oauth/access_token')]
        self.assertEqual(exchange[0], {'client_id': 'app-id', 'client_secret': 'app-secret',
                                       'redirect_uri': 'http://localhost:3456/callback/', 'code': 'auth-code'})
        self.assertEqual(exchange[1], {'grant_type': 'fb_exchange_token', 'client_id': 'app-id',
                                       'client_secret': 'app-secret', 'fb_exchange_token': 'SHORT-TOKEN'})
        media = next(r for r in self.sent if r.full_url == instagram.API + '/ig-1/media')
        self.assertEqual(media.get_method(), 'POST')
        self.assertEqual(params(media), {'media_type': 'REELS', 'upload_type': 'resumable', 'access_token': TOKEN,
                                         'caption': 'Judul\n\nDeskripsi https://a.example https://b.example'})
        upload = next(r for r in self.sent if 'rupload' in r.full_url)
        self.assertEqual(upload.full_url, 'https://rupload.facebook.com/ig-api-upload/v24.0/container-1')
        self.assertEqual(upload.get_method(), 'POST')
        headers = {k.lower(): v for k, v in upload.header_items()}
        self.assertEqual(headers['authorization'], 'OAuth ' + TOKEN)
        self.assertEqual(headers['offset'], '0')
        self.assertEqual(headers['file_size'], '1234')
        self.assertNotIn(TOKEN, upload.full_url)
        publish = next(r for r in self.sent if r.full_url.endswith('/ig-1/media_publish'))
        self.assertEqual(params(publish), {'creation_id': 'container-1', 'access_token': TOKEN})
        status = next(r for r in self.sent if '/container-1?' in r.full_url)
        self.assertEqual(params(status)['fields'], 'status_code,status')


class CheckTest(InstagramTestCase):
    """publish --check only reads the container status of a lost publish response; never media_publish."""

    lost_response = PublishTest.lost_response

    def check(self, manifest, name='p'):
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            return instagram.check(profiles.load(name), manifest)

    def test_check_recovers_published(self):
        manifest = self.lost_response('PUBLISHED')
        self.assertEqual(self.check(manifest)['status'], 'published')
        self.assertEqual(self.state(manifest)['status'], 'published')
        self.assertEqual(self.meta.names(), ['container-1'])

    def test_check_still_uncertain(self):
        manifest = self.lost_response('IN_PROGRESS')
        with self.assertRaises(SystemExit):
            self.check(manifest)
        self.assertEqual(self.state(manifest)['status'], 'publishing')
        self.assertNotIn('media_publish', self.meta.names())

    def test_check_refuses_other_states(self):
        self.link()
        self.patched()
        manifest = self.manifest()
        with self.assertRaises(SystemExit):
            self.check(manifest)  # no state at all
        state = manifest.with_name(instagram.STATE_FILE)
        for record in ({'status': 'started'}, {'status': 'processing', 'container_id': 'container-1'},
                       {'status': 'failed', 'container_id': 'container-1'},
                       {'status': 'published', 'container_id': 'container-1', 'media_id': 'media-1'},
                       {'status': 'publishing', 'container_id': 'container-1', 'media_id': 'media-1'},
                       {'status': 'publishing', 'container_id': None}):
            state.write_text(json.dumps(record))
            with self.assertRaises(SystemExit):
                self.check(manifest)
            self.assertEqual(self.state(manifest), record)
        self.assertEqual(self.meta.calls, [])

    def test_check_flag_on_cli(self):
        manifest = self.lost_response('PUBLISHED')
        argv = ['instagram.py', 'publish', '--profile', 'p', '--check', str(manifest)]
        with mock.patch('sys.argv', argv), mock.patch('sys.stdout', new_callable=io.StringIO):
            instagram.main()
        self.assertEqual(self.state(manifest)['status'], 'published')
        self.assertNotIn('media_publish', self.meta.names())

    def test_malformed_token_is_not_logged_in(self):
        path = instagram.token_path(profiles.load('p'))
        path.parent.mkdir(parents=True, exist_ok=True)
        for text in ('{"access_token": "x"}', '[1, 2]', '{"expires_at": "soon"}', '"text"'):
            path.write_text(text)
            self.assertIsNone(instagram.token_info(profiles.load('p')), text)


if __name__ == '__main__':
    unittest.main()
