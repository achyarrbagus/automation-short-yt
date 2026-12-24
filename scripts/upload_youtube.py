#!/usr/bin/env python3
"""Upload a validated video and schedule it once, recording its YouTube ID."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from validate_video import validate
import profiles


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('manifest', type=Path)
    p.add_argument('--profile', required=True, help='Channel profile name')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--private-test', action='store_true', help='Upload as private without a publication schedule')
    mode.add_argument('--public-now', action='store_true', help='Publish immediately')
    args = p.parse_args()
    profile = profiles.load(args.profile)
    # Channel ID, not handle: handles can be renamed (@clipper_kecil is now @shorttku).
    channel_id = profile['channel_id']
    if not channel_id:
        raise SystemExit(f'Profile {profile["name"]} has no channel_id; run youtube_auth.py --profile {profile["name"]}')
    manifest = args.manifest.resolve()
    if profiles.owner(manifest) != profile['name']:
        raise SystemExit(f'Manifest is not inside the outputs of profile {profile["name"]}')
    data = validate(manifest)
    state = manifest.with_name('private-test-state.json' if args.private_test else 'upload-state.json')
    if state.exists():
        raise SystemExit('Upload state already exists; inspect it before retrying to avoid duplicates.')
    when = dt.datetime.fromisoformat(data['publish_at'].replace('Z', '+00:00'))
    if when.tzinfo is None or (not args.private_test and not args.public_now and when <= dt.datetime.now(dt.timezone.utc)):
        raise SystemExit('publish_at must include a timezone and be in the future')
    video = (manifest.parent / data['video']).resolve()
    if not video.is_file() or video.stat().st_size == 0:
        raise SystemExit('Video missing or empty')
    creds = Credentials.from_authorized_user_file(str(profile['token']))
    youtube = build('youtube', 'v3', credentials=creds)
    channels = youtube.channels().list(part='snippet', mine=True).execute().get('items', [])
    if len(channels) != 1 or channels[0]['id'] != channel_id:
        raise SystemExit(f'Authorized channel is not {channel_id}')
    body = {'snippet': {'title': data['title'], 'description': data['description'],
                        'tags': data.get('tags', []), 'categoryId': profile['category_id'], 'defaultLanguage': profile['language_code']},
            'status': {'privacyStatus': 'private', 'publishAt': when.astimezone(dt.timezone.utc).isoformat().replace('+00:00','Z'),
                       'selfDeclaredMadeForKids': False}}
    if args.private_test or args.public_now:
        del body['status']['publishAt']
    if args.public_now:
        body['status']['privacyStatus'] = 'public'
    # A marker is created before the request; uncertain outcomes require manual reconciliation.
    try:
        with state.open('x', encoding='utf-8') as marker:
            json.dump({'status': 'upload_started', 'video_id': None}, marker)
    except FileExistsError:
        raise SystemExit('Upload already started; inspect upload state before retrying.')
    request = youtube.videos().insert(part='snippet,status', body=body,
        media_body=MediaFileUpload(str(video), mimetype='video/mp4', resumable=True))
    response = None
    while response is None:
        _, response = request.next_chunk(num_retries=3)
    tmp = state.with_suffix('.tmp')
    tmp.write_text(json.dumps({'status':'private_test' if args.private_test else 'public' if args.public_now else 'scheduled','video_id':response['id'],'publish_at':None if args.private_test or args.public_now else data['publish_at']}), encoding='utf-8')
    os.replace(tmp, state)
    print('Private test uploaded:' if args.private_test else 'Published:' if args.public_now else 'Scheduled:', response['id'], '' if args.private_test or args.public_now else data['publish_at'])


if __name__ == '__main__':
    main()
