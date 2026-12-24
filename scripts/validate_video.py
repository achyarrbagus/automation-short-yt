#!/usr/bin/env python3
"""Validate a produced Short and its source manifest before upload."""
import argparse
import json
import subprocess
from pathlib import Path
from urllib.parse import urlparse


def validate(manifest_path):
    manifest_path = Path(manifest_path).resolve()
    data = json.loads(manifest_path.read_text(encoding='utf-8'))
    for key in ('title', 'description', 'video', 'publish_at', 'sources'):
        if not data.get(key):
            raise ValueError(f'Missing {key}')
    if len(data['title']) > 100 or len(data['description']) > 5000:
        raise ValueError('YouTube title or description exceeds its character limit')
    sources = data['sources']
    if not isinstance(sources, list) or len(sources) < 2:
        raise ValueError('At least two source URLs are required')
    for url in sources:
        if not isinstance(url, str) or urlparse(url).scheme not in ('http', 'https') or not urlparse(url).netloc:
            raise ValueError('Invalid source URL')
        if url not in data['description']:
            raise ValueError('Every source URL must be included in the description')
    root = manifest_path.parent
    video = (root / data['video']).resolve()
    if not video.is_relative_to(root) or video.suffix.lower() != '.mp4' or not video.is_file():
        raise ValueError('Video must be an MP4 inside the manifest directory')
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(video)],
                           check=True, capture_output=True, text=True)
    info = json.loads(probe.stdout)
    videos = [s for s in info['streams'] if s['codec_type'] == 'video']
    audios = [s for s in info['streams'] if s['codec_type'] == 'audio']
    if not videos or not audios:
        raise ValueError('Video and audio streams are required')
    if videos[0]['height'] <= videos[0]['width']:
        raise ValueError('Video must be portrait')
    duration = float(info['format']['duration'])
    if not 60 <= duration <= 90:
        raise ValueError(f'Duration {duration:.1f}s is outside 60–90 seconds')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    args = parser.parse_args()
    try:
        validate(args.manifest)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, json.JSONDecodeError) as e:
        parser.exit(1, f'Validation failed: {e}\n')
    print('Validation passed')


if __name__ == '__main__':
    main()
