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

DELIVERY_SETTINGS = {
    'hook': {'stability': 0.35, 'similarity_boost': 0.75, 'style': 0.15, 'speed': 1.05},
    'news': {'stability': 0.50, 'similarity_boost': 0.75, 'style': 0.10, 'speed': 1.0},
    'serious': {'stability': 0.65, 'similarity_boost': 0.75, 'style': 0.0, 'speed': 0.95},
    'closing': {'stability': 0.45, 'similarity_boost': 0.75, 'style': 0.10, 'speed': 1.0},
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('text', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--delivery', choices=DELIVERY_SETTINGS, help='Delivery preset for eleven_multilingual_v2')
    parser.add_argument('--previous-text', type=Path, help='UTF-8 text immediately before this segment')
    parser.add_argument('--next-text', type=Path, help='UTF-8 text immediately after this segment')
    args = parser.parse_args()
    key = os.environ.get('ELEVENLABS_API_KEY', '')
    voice = os.environ.get('ELEVENLABS_VOICE_ID', '')
    if not key or not voice:
        parser.error('ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID are required')
    text = args.text.read_text(encoding='utf-8').strip()
    if not text:
        parser.error('Input text is empty')
    url = 'https://api.elevenlabs.io/v1/text-to-speech/' + urllib.parse.quote(voice, safe='')
    model = os.environ.get('ELEVENLABS_MODEL_ID', 'eleven_multilingual_v2')
    payload = {'text': text, 'model_id': model}
    for argument, field in ((args.previous_text, 'previous_text'), (args.next_text, 'next_text')):
        if argument:
            context = argument.read_text(encoding='utf-8').strip()
            if not context:
                parser.error(f'{field} input text is empty')
            payload[field] = context
    if args.delivery:
        if model != 'eleven_multilingual_v2':
            parser.error('--delivery presets currently require ELEVENLABS_MODEL_ID=eleven_multilingual_v2')
        payload['voice_settings'] = DELIVERY_SETTINGS[args.delivery]
    body = json.dumps(payload).encode()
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
