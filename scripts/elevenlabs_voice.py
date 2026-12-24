#!/usr/bin/env python3
"""Generate narration from a UTF-8 text file using ElevenLabs."""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('text', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    key = os.environ.get('ELEVENLABS_API_KEY', '')
    voice = os.environ.get('ELEVENLABS_VOICE_ID', '')
    if not key or not voice:
        parser.error('ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID are required')
    text = args.text.read_text(encoding='utf-8').strip()
    if not text:
        parser.error('Input text is empty')
    url = 'https://api.elevenlabs.io/v1/text-to-speech/' + urllib.parse.quote(voice, safe='')
    body = json.dumps({'text': text, 'model_id': os.environ.get('ELEVENLABS_MODEL_ID', 'eleven_multilingual_v2')}).encode()
    req = urllib.request.Request(url, data=body, headers={'xi-api-key': key, 'Content-Type': 'application/json', 'Accept': 'audio/mpeg'})
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            audio = response.read()
    except urllib.error.HTTPError as error:
        print(f'ElevenLabs request failed: HTTP {error.code}', file=sys.stderr)
        return 1
    except urllib.error.URLError as error:
        print(f'ElevenLabs connection failed: {error.reason}', file=sys.stderr)
        return 1
    if not audio:
        print('ElevenLabs returned empty audio', file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(audio)
    print(f'Saved narration: {args.output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
