#!/usr/bin/env python3
"""Produce three news videos with Codex or Claude; validate before optional scheduling."""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo
from validate_video import validate
from add_backsound import mix, TRACK

ROOT = Path(__file__).resolve().parent.parent
ZONE = ZoneInfo('Asia/Jakarta')
AGENTS = {
    'codex': ['codex', '--search', 'exec', '--dangerously-bypass-approvals-and-sandbox',
              '--no-subagents', '--skip-git-repo-check', '-C', '/workspace'],
    'claude': ['claude', '-p', '--dangerously-skip-permissions',
               '--disallowedTools', 'Task', '--add-dir', '/opt/lemo-opuscar', '--'],
    'opencode': ['opencode', 'run', '--auto', '--archived', '--standalone'],
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', default=dt.datetime.now(ZONE).date().isoformat())
    parser.add_argument('--upload', action='store_true', help='Schedule validated videos on YouTube')
    parser.add_argument('--public-now', action='store_true', help='Publish validated videos immediately')
    parser.add_argument('--batch', help='Optional batch identifier for an additional run on the same day')
    parser.add_argument('--single', action='store_true', help='Generate one local preview')
    parser.add_argument('--agent', choices=sorted(AGENTS), default=os.environ.get('AUTOMATION_AGENT', 'codex'),
                        help='Production agent (default: AUTOMATION_AGENT or codex)')
    args = parser.parse_args()
    if args.agent not in AGENTS:
        parser.error(f'Unknown agent {args.agent!r}; choose from {", ".join(sorted(AGENTS))}')
    if args.single and (args.upload or args.public_now or not args.batch):
        parser.error('--single requires a separate --batch and local output')
    if not TRACK.is_file():
        raise SystemExit('Backsound asset missing; cannot start production')
    date = dt.date.fromisoformat(args.date)
    out = ROOT / 'outputs' / date.isoformat()
    if args.batch:
        if not args.batch.replace('-', '').isalnum():
            parser.error('Batch identifier may contain only letters, digits and hyphens')
        out = out / ('batch-' + args.batch)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.glob('story-*/upload-state.json')):
        raise SystemExit('Upload state exists for this date; inspect before retrying to prevent duplicates.')
    prompt = f'''Create three DIFFERENT recent, verified technology or AI news videos in Indonesian.
Use current web search and check important factual claims against at least two credible sources per story; never invent sources or claims. Focus on reporting original and event dates. Select an appropriate Lemo-Opuscar style for each story from /opt/lemo-opuscar/styles; follow /opt/lemo-opuscar/AGENTS.md and DIRECTOR.md, with these explicit user requirements taking precedence: choose styles and topics yourself without stopping for approval; 3 separate vertical 1080x1920 videos approximately 75 seconds each; use only ElevenLabs voice via python3 /workspace/scripts/elevenlabs_voice.py; do not generate or include any music, sound effects, or other audio. Do not access YouTube or publish anything. Do not create or reconstruct third-party music.
Work inside {out} and create separate directories story-1, story-2, story-3. Avoid duplicating any previously produced stories in /workspace/outputs. Open each video with a compelling, accurate 3–5 second hook in the narration and on-screen text, grounded in the verified story and without exaggeration. Keep the visuals engaging throughout: build a sequence of varied shots and meaningful visual changes every 2–4 seconds, timed to the narration. Use topic-specific illustrated objects, diagrams, visual comparisons, kinetic typography, animated camera moves, layered depth and purposeful transitions where the chosen style permits. Avoid static title cards or a single diagram remaining unchanged for long stretches. Show the story through changing illustrations and clear visual metaphors, not just captions on an empty background. Keep captions readable and avoid visual clutter; do not invent documentary footage or portray unverified events as real. Before final render, inspect representative frames across the whole timeline and fix sparse or repetitive sections. Render each MP4 with ElevenLabs narration and readable Indonesian captions; create script and treatment and document sources. In each story folder produce manifest.json with JSON keys title, description, video, sources and publish_at. video is a relative path to an MP4 inside that folder. sources is an array of at least two full source URLs included verbatim in description. title <=100 characters, description <=5000 characters. For publish_at use the following fallback WIB slots on {date.isoformat()}: 12:00, 16:00, 19:00 respectively, advancing to the next day if necessary; these are provisional, not proven optimal. Ensure future publication times. Check each with python3 /workspace/scripts/validate_video.py <manifest>. If verification or rendering fails, report failure; do not fabricate results. Never output credentials.'''
    if args.single:
        prompt = prompt.replace('three DIFFERENT recent, verified technology or AI news videos','ONE recent verified technology or AI news video').replace('3 separate vertical','one vertical').replace('create separate directories story-1, story-2, story-3','create ONLY story-1').replace('12:00, 16:00, 19:00 respectively','19:00')
        prompt += ' Only one film. Use richly illustrated moving scenes, layered depth and closeups, no slideshow. Avoid depicting public figures or copyrighted characters. Use the existing Python venv. No upload.'
    log = out / 'production.log'
    with log.open('w', encoding='utf-8') as f:
        f.write(f'Agent: {args.agent}\n')
        f.flush()
        command = list(AGENTS[args.agent])
        if args.agent == 'opencode' and os.environ.get('OPENCODE_MODEL'):
            command += ['--model', os.environ['OPENCODE_MODEL']]
        result = subprocess.run(command + [prompt], cwd='/workspace', stdin=subprocess.DEVNULL,
                                stdout=f, stderr=subprocess.STDOUT)
    if result.returncode:
        raise SystemExit(f'Production failed with {args.agent} (exit {result.returncode}); see {log}')
    manifests = [out / f'story-{i}' / 'manifest.json' for i in range(1, 2 if args.single else 4)]
    for manifest in manifests:
        data = validate(manifest)
        source = manifest.parent / data['video']
        mixed = manifest.parent / 'video-with-backsound.mp4'
        mix(source, mixed)
        data['video'] = mixed.name
        manifest.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        validate(manifest)
    if not args.upload and not args.public_now:
        print(f'Validated {len(manifests)} videos in {out}; no videos uploaded')
        return
    for manifest in manifests:
        command = [sys.executable, str(ROOT / 'scripts/upload_youtube.py')]
        if args.public_now:
            command.append('--public-now')
        subprocess.run(command + [str(manifest)], check=True)


if __name__ == '__main__':
    main()
