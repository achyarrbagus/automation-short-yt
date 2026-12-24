#!/usr/bin/env python3
"""Authorize YouTube access locally for one channel profile and display the signed-in channel."""
import argparse
import os

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

import profiles

SCOPES = ['https://www.googleapis.com/auth/youtube.upload',
          'https://www.googleapis.com/auth/youtube.readonly']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, help='Channel profile name')
    profile = profiles.load(parser.parse_args().profile)
    client, token = profile['oauth_client'], profile['token']
    if not client.exists():
        raise SystemExit(f'Missing credentials/{client.name}')
    flow = InstalledAppFlow.from_client_secrets_file(str(client), SCOPES)
    # In the app container the callback port is published and the browser runs on the host.
    credentials = flow.run_local_server(port=int(os.environ.get('YOUTUBE_OAUTH_PORT', '0')),
                                        bind_addr=os.environ.get('OAUTH_BIND_ADDR') or None,
                                        open_browser=not os.environ.get('OAUTH_NO_BROWSER'),
                                        access_type='offline', prompt='consent', timeout_seconds=300)
    youtube = build('youtube', 'v3', credentials=credentials)
    result = youtube.channels().list(part='snippet', mine=True).execute()
    channels = result.get('items', [])
    if not channels:
        raise SystemExit('No accessible YouTube channel found; token was not saved.')
    for channel in channels:
        snippet = channel['snippet']
        print('Authorized channel:', snippet.get('title', ''), snippet.get('customUrl', ''), channel['id'])
    if len(channels) != 1:
        raise SystemExit('More than one channel authorized; token was not saved. Pick a single channel.')
    expected = profile['channel_id']
    if expected and channels[0]['id'] != expected:
        raise SystemExit(f'Channel does not match {expected}; token was not saved. Try the correct account/channel.')
    token.parent.mkdir(parents=True, exist_ok=True)
    token.touch(mode=0o600, exist_ok=True)
    token.chmod(0o600)
    token.write_text(credentials.to_json(), encoding='utf-8')
    if not expected:
        snippet = channels[0]['snippet']
        profiles.save_channel(profile['name'], channels[0]['id'], snippet.get('customUrl') or snippet.get('title', ''))
        print(f"Channel ID {channels[0]['id']} saved to profiles/{profile['name']}.json")
    print(f'Token saved locally in credentials/{token.name}')


if __name__ == '__main__':
    main()
