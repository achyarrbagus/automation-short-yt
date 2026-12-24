#!/usr/bin/env python3
"""Mix the supplied Sound soundtrack beneath narration, keeping video unchanged."""
import argparse
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACK = ROOT / 'assets/audio/music-80s-5dc99d45ee88.wav'


def mix(source, output):
    source, output = Path(source).resolve(), Path(output).resolve()
    if not TRACK.is_file():
        raise FileNotFoundError('Backsound asset is missing')
    if not source.is_file() or source == output:
        raise ValueError('Source must exist and output must differ')
    output.parent.mkdir(parents=True, exist_ok=True)
    duration = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(source)], text=True))
    fade = max(0, duration - 2)
    temporary = output.with_name(output.stem + '.mix-tmp.mp4')
    if temporary.exists():
        raise FileExistsError(f'Unfinished mix exists: {temporary}')
    try:
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-n', '-i', str(source), '-stream_loop', '-1', '-i', str(TRACK),
            '-filter_complex', f'[1:a]volume=0.25,afade=t=in:st=0:d=1,afade=t=out:st={fade}:d=2[bg];[0:a][bg]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[mix]',
            '-map', '0:v:0', '-map', '[mix]', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', str(temporary)], check=True)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('source')
    p.add_argument('output')
    a = p.parse_args()
    mix(a.source, a.output)
    print(f'Mixed: {a.output}')


if __name__ == '__main__':
    main()
