import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / 'vendor' / 'youtube-agent-skill' / 'skills' / 'yt-viral'


class ViralResearchTest(unittest.TestCase):
    def test_ranks_against_channel_median_and_skips_small_samples(self):
        rows = [{'channel': 'news', 'title': f'Story {n}', 'views': views,
                 'url': f'https://example.com/{n}', 'duration': 60}
                for n, views in enumerate((100, 100, 100, 400))]
        rows += [{'channel': 'small', 'title': 'Not enough data', 'views': 99999,
                  'url': 'https://example.com/small', 'duration': 60}]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'collected.json'
            source.write_text(json.dumps(rows), encoding='utf-8')
            result = subprocess.run([sys.executable, str(SKILL / 'swipe.py'), str(source), '--json'],
                                    capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertEqual(data['outliers'][0]['channel'], 'news')
        self.assertEqual(data['outliers'][0]['multiple'], 4.0)
        self.assertEqual(data['skipped_thin_channels'], [['small', 1]])


if __name__ == '__main__':
    unittest.main()
