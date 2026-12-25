import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import elevenlabs_voice  # noqa: E402


class VoiceContextTest(unittest.TestCase):
    def test_neighboring_text_and_delivery_are_sent_with_current_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = [root / f'{i}.txt' for i in range(3)]
            for path, text in zip(paths, ('Kalimat sebelumnya.', 'Berita hari ini.', 'Kalimat berikutnya.')):
                path.write_text(text, encoding='utf-8')
            out = root / 'voice.mp3'
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = b'audio'
            argv = ['voice', str(paths[1]), str(out), '--delivery', 'news',
                    '--previous-text', str(paths[0]), '--next-text', str(paths[2])]
            env = {'ELEVENLABS_API_KEY': 'test', 'ELEVENLABS_VOICE_ID': 'voice',
                   'ELEVENLABS_MODEL_ID': 'eleven_multilingual_v2'}
            with mock.patch.object(sys, 'argv', argv), mock.patch.dict(os.environ, env), \
                 mock.patch('urllib.request.urlopen', return_value=response) as request:
                self.assertEqual(elevenlabs_voice.main(), 0)
            payload = json.loads(request.call_args.args[0].data)
            self.assertEqual(payload['text'], 'Berita hari ini.')
            self.assertEqual(payload['previous_text'], 'Kalimat sebelumnya.')
            self.assertEqual(payload['next_text'], 'Kalimat berikutnya.')
            self.assertEqual(payload['voice_settings'], elevenlabs_voice.DELIVERY_SETTINGS['news'])
            self.assertEqual(out.read_bytes(), b'audio')

    def test_other_models_without_context_remain_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = Path(tmp) / 'text.txt'
            text.write_text('Berita.', encoding='utf-8')
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = b'audio'
            with mock.patch.object(sys, 'argv', ['voice', str(text), str(Path(tmp) / 'out.mp3')]), \
                 mock.patch.dict(os.environ, {'ELEVENLABS_API_KEY': 'test', 'ELEVENLABS_VOICE_ID': 'voice',
                                              'ELEVENLABS_MODEL_ID': 'another_model'}), \
                 mock.patch('urllib.request.urlopen', return_value=response) as request:
                self.assertEqual(elevenlabs_voice.main(), 0)
            self.assertEqual(json.loads(request.call_args.args[0].data),
                             {'text': 'Berita.', 'model_id': 'another_model'})


if __name__ == '__main__':
    unittest.main()
