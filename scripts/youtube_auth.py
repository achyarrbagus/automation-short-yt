#!/usr/bin/env python3
"""Authorize YouTube access locally and display the signed-in channel."""
import json
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / 'credentials' / 'youtube-oauth.json'
TOKEN = ROOT / 'credentials' / 'youtube-token.json'
SCOPES = ['https://www.googleapis.com/auth/youtube.upload',
          'https://www.googleapis.com/auth/youtube.readonly']


def main():
    if not CLIENT.exists():
        raise SystemExit('Missing credentials/youtube-oauth.json')
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
    credentials = flow.run_local_server(port=0, access_type='offline', prompt='consent')
    youtube = build('youtube', 'v3', credentials=credentials)
    result = youtube.channels().list(part='snippet', mine=True).execute()
    channels = result.get('items', [])
    if not channels:
        raise SystemExit('No accessible YouTube channel found; token was not saved.')
    for channel in channels:
        snippet = channel['snippet']
        print('Authorized channel:', snippet.get('title', ''), snippet.get('customUrl', ''), channel['id'])
    if len(channels) != 1 or channels[0]['snippet'].get('customUrl', '').lower() != '@clipper_kecil':
        raise SystemExit('Channel does not match @clipper_kecil; token was not saved. Try the correct account/channel.')
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    TOKEN.touch(mode=0o600, exist_ok=True)
    TOKEN.chmod(0o600)
    TOKEN.write_text(credentials.to_json(), encoding='utf-8')
    print('Token saved locally in credentials/youtube-token.json')


if __name__ == '__main__':
    main()
