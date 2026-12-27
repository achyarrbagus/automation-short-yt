#!/usr/bin/env python3
"""Produce three videos for one channel profile with an agent; validate before optional scheduling."""
import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo
from validate_video import validate
from add_backsound import mix, TRACK
import accounts
import order
import profiles
import store
import tiktok_browser

ROOT = Path(__file__).resolve().parent.parent
ZONE = ZoneInfo('Asia/Jakarta')
WORKDIR = '/workspace'  # the agent's working directory inside the container
AGENTS = {
    'codex': ['codex', '--search', 'exec', '--dangerously-bypass-approvals-and-sandbox',
              '--no-subagents', '--skip-git-repo-check', '-C', '/workspace'],
    'claude': ['claude', '-p', '--dangerously-skip-permissions',
               '--disallowedTools', 'Task', '--add-dir', '/opt/lemo-opuscar', '--'],
    'opencode': ['opencode', 'run', '--auto', '--archived', '--standalone'],
    'devin': ['devin', '--permission-mode', 'dangerous', '--respect-workspace-trust', 'false',
              '--process-model', 'in-process'],
}
PROVIDER_AGENTS = {'anthropic': 'claude', 'openai': 'opencode'}  # agent CLI per custom provider API format
# The agent's own credentials, dropped for a custom provider so they are never sent to its endpoint.
OWN_CREDENTIALS = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'OPENCODE_CONFIG_CONTENT')


def provider_env(name, custom, model):
    """Environment that points the agent at a custom provider; the key travels only in the environment."""
    key = custom['api_key'] or 'none'
    if custom['type'] == 'anthropic':
        base = re.sub(r'/v1$', '', custom['base_url'])
        # Anthropic itself wants x-api-key; gateways speaking its format usually want a bearer token.
        auth = 'ANTHROPIC_API_KEY' if re.match(r'^https://api\.anthropic\.com', base) else 'ANTHROPIC_AUTH_TOKEN'
        return {'ANTHROPIC_BASE_URL': base, auth: key, 'ANTHROPIC_DEFAULT_OPUS_MODEL': model,
                'ANTHROPIC_DEFAULT_SONNET_MODEL': model, 'ANTHROPIC_DEFAULT_HAIKU_MODEL': model,
                'CLAUDE_CODE_SUBAGENT_MODEL': model, 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1'}
    config = {'provider': {f'custom-{name}': {
        'npm': '@ai-sdk/openai-compatible', 'name': custom['label'],
        'options': {'baseURL': custom['base_url'], 'apiKey': '{env:CUSTOM_PROVIDER_API_KEY}'},
        'models': {m: {'name': m} for m in custom['models']}}}}
    return {'OPENCODE_CONFIG_CONTENT': json.dumps(config), 'CUSTOM_PROVIDER_API_KEY': key}


def row_setup(row, env, note):
    """(agent CLI, model, child environment) for one row of the provider order; env is not changed.

    A custom provider row whose model is no longer listed uses the provider's first model."""
    env = dict(env)
    model = row['model']
    if row['kind'] == 'agent':
        if row['name'] == 'opencode' and not model:
            model = env.get('OPENCODE_MODEL', '')
        return row['name'], model, env
    name = row['name']
    custom = store.provider(name)
    agent = PROVIDER_AGENTS[custom['type']]
    if model not in custom['models']:
        first = custom['models'][0]
        if model:
            note(f'Model {model} tidak ada lagi di provider {name}, pakai {first}')
        model = first
    for key in OWN_CREDENTIALS:
        env.pop(key, None)
    env.update(provider_env(name, custom, model))
    if agent == 'opencode':
        model = f'custom-{name}/{model}'
    return agent, model, env


def agent_command(agent, model):
    """The agent's command line without the prompt, which goes last; model may be empty for the default."""
    command = list(AGENTS[agent])
    if model:
        # claude takes the prompt after "--", so its flags go before it.
        command = command[:-1] + ['--model', model, '--'] if agent == 'claude' else command + ['--model', model]
    if agent == 'devin':
        # --print takes an optional argument; keep it immediately before the prompt appended by runner.
        command.append('--print')
    return command


def account_attempt(run_agent, env, out, log, note, attempts=None):
    """attempt(account, overrides) for accounts.run_with_fallback around run_agent(child_env), which logs to log.

    attempts is the run's attempt history; share it between agents so a fallback agent also starts clean.
    """
    attempts = [] if attempts is None else attempts

    def attempt(account, overrides):
        """One agent run with an account's environment; returns its exit code and the tail of its output."""
        if attempts:  # a retry starts from a clean batch so stale stories cannot pass validation
            for story in out.glob('story-*'):
                if story.is_dir():
                    shutil.rmtree(story)
        attempts.append(account)
        (out / 'skill-usage.log').write_text(
            f'Percobaan {len(attempts)}: menunggu laporan agent.\n'
            'Catatan berikut adalah laporan agent, bukan bukti independen bahwa file dibaca.\n', encoding='utf-8')
        if account:
            note(f'--- attempt {len(attempts)} (account {account["name"]}) ---')
        child_env = {**env, **overrides}
        for key, value in overrides.items():
            if value is None:
                child_env.pop(key)
        start = log.stat().st_size
        code = run_agent(child_env)
        with log.open('rb') as f:
            f.seek(max(start, log.stat().st_size - 4 * accounts.TAIL))  # limit detection reads only the tail
            return code, f.read().decode('utf-8', 'replace')

    return attempt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', default=dt.datetime.now(ZONE).date().isoformat())
    parser.add_argument('--profile', help='Channel profile name (optional when only one exists)')
    parser.add_argument('--upload', action='store_true', help='Schedule validated videos on YouTube')
    parser.add_argument('--public-now', action='store_true', help='Publish validated videos immediately')
    parser.add_argument('--batch', help='Optional batch identifier for an additional run on the same day')
    parser.add_argument('--single', action='store_true', help='Generate one local preview')
    parser.add_argument('--agent', choices=sorted(AGENTS),
                        help='Run only this agent (default: the saved provider order, with fallback)')
    parser.add_argument('--model', help='Model for --agent or --provider (default: the agent\'s own default)')
    parser.add_argument('--provider', help='Run only this custom provider saved in the app; selects the agent for its '
                                           'API format')
    parser.add_argument('--request-file', type=Path,
                        help='Text file with the user\'s idea or narration script for this batch')
    args = parser.parse_args()
    if args.model and not (args.agent or args.provider):
        parser.error('--model perlu --agent atau --provider')
    if args.single and (args.upload or args.public_now or not args.batch):
        parser.error('--single requires a separate --batch and local output')
    manual = None  # the one row a manual pick runs; None runs the saved provider order
    if args.provider:
        try:
            custom = store.provider(args.provider)
        except ValueError as error:
            parser.error(str(error))
        if args.model and args.model not in custom['models']:
            parser.error(f'Model {args.model!r} is not listed for provider {args.provider}')
        manual = {'kind': 'provider', 'name': args.provider, 'model': args.model or ''}
    elif args.agent:
        manual = {'kind': 'agent', 'name': args.agent, 'model': args.model or ''}
    if args.model and not store.MODEL.match(args.model):
        parser.error('Invalid model name')
    request = args.request_file.read_text(encoding='utf-8').strip() if args.request_file else ''
    if args.request_file and not request:
        parser.error('--request-file is empty')
    if not args.profile:
        available = profiles.names()
        if len(available) != 1:
            parser.error(f'--profile is required; choose from {", ".join(available) or "none (add one in the app)"}')
        args.profile = available[0]
    try:
        profile = profiles.load(args.profile)
    except ValueError as error:
        parser.error(str(error))
    if not TRACK.is_file():
        raise SystemExit('Backsound asset missing; cannot start production')
    date = dt.date.fromisoformat(args.date)
    out = profile['outputs'] / date.isoformat()
    if args.batch:
        if not args.batch.replace('-', '').isalnum():
            parser.error('Batch identifier may contain only letters, digits and hyphens')
        out = out / ('batch-' + args.batch)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.glob('story-*/upload-state.json')):
        raise SystemExit('Upload state exists for this date; inspect before retrying to prevent duplicates.')
    topic, language = profile['topic'], profile['language']
    slots = ', '.join(profile['slots'])
    prompt = f'''Create three DIFFERENT {topic} videos in {language}.
Use current web search and check important factual claims against at least two credible sources per story; never invent sources or claims. The following channel brief is background for choosing and framing the video, not a separate task: <channel_brief>{profile['brief']}</channel_brief>. Do not stop after drafting channel descriptions or research; complete the requested video and manifest, or state the specific blocking error. Select an appropriate Lemo-Opuscar style for each story from /opt/lemo-opuscar/styles; follow /opt/lemo-opuscar/AGENTS.md and DIRECTOR.md, with these explicit user requirements taking precedence: choose styles and topics yourself without stopping for approval; 3 separate vertical 1080x1920 videos approximately 75 seconds each; use only ElevenLabs voice via python3 /workspace/scripts/elevenlabs_voice.py; do not generate or include any music, sound effects, or other audio. You may read public YouTube listings for topic research only, without using account credentials; never upload or publish anything. Do not create or reconstruct third-party music.
Work inside {out} and create separate directories story-1, story-2, story-3. Avoid duplicating any previously produced stories in {profile['outputs']}. Open each video with a compelling, accurate 3–5 second hook in the narration and on-screen text, grounded in the verified story and without exaggeration. Keep the visuals engaging throughout: build a sequence of varied shots and meaningful visual changes every 2–4 seconds, timed to the narration. Use topic-specific illustrated objects, diagrams, visual comparisons, kinetic typography, animated camera moves, layered depth and purposeful transitions where the chosen style permits. Avoid static title cards or a single diagram remaining unchanged for long stretches. Show the story through changing illustrations and clear visual metaphors, not just captions on an empty background. Keep captions readable and avoid visual clutter; do not invent documentary footage or portray unverified events as real. Before final render, inspect representative frames across the whole timeline and fix sparse or repetitive sections. Render each MP4 with ElevenLabs narration and readable {language} captions; create script and treatment and document sources. In each story folder produce manifest.json with JSON keys title, description, video, sources and publish_at. video is a relative path to an MP4 inside that folder. sources is an array of at least two full source URLs included verbatim in description. title <=100 characters, description <=5000 characters. For publish_at use the following fallback WIB slots on {date.isoformat()}: {slots} respectively, advancing to the next day if necessary; these are provisional, not proven optimal. Ensure future publication times. Check each with python3 /workspace/scripts/validate_video.py <manifest>. If verification or rendering fails, report failure; do not fabricate results. Never output credentials.'''
    prompt += f'''
Topic research: use the yt-viral skill at /workspace/vendor/youtube-agent-skill/skills/yt-viral/SKILL.md for the active channel's niche ({topic}) and brief. Follow its public-data-only workflow, but the owner's instruction to choose topics and continue without approval takes precedence over its interactive gate. Collect public, verifiable YouTube video titles, URLs, view counts, and channel names relevant to the niche; use at least four comparable videos per channel, then run python3 /workspace/vendor/youtube-agent-skill/skills/yt-viral/swipe.py with --json. Record collection time, input, results, sources and selected topics under {out}/viral-research/; distinguish relative performance against that channel's sample median from evidence that a topic is currently trending. Title formulas are heuristic descriptions, not proof of why a video performed well. Base your own original angles on the research, never copy titles, scripts, or content. For news, prioritize recent verified events, not simply old high-performing videos. If public access or sufficient comparable view data is unavailable, record the limitation, do not invent counts or claim a topic is viral, and continue using recent credible sources for niche-relevant topics. User-supplied content requests still determine the topic and script; use the research only for relevant framing. YouTube research must never use logged-in sessions, tokens, or credentials.
'''
    prompt += '''
Use the bundled skills under /workspace/vendor/youtube-agent-skill/skills in these production stages. Read all eleven SKILL.md files: yt-viral, yt-script, yt-shorts, yt-edit, yt-package, yt-seo, yt-chapters, yt-retention, yt-audit, yt-comment and yt-plan. Apply each skill's relevant principles to this production, within the data available. The owner's existing instructions for unattended production, three separate original ~75-second Shorts, user-supplied scripts, and no approval pauses take precedence over conflicting skill suggestions. Use the channel's brief, language and available voice guidance; do not invent a voice profile or request prior videos during automation.
Maintain {out}/skill-usage.log as a live, append-only self-report for this attempt. Immediately after actually reading each SKILL.md, append a timestamped line naming the skill, its SKILL.md path and "dibaca (laporan agent)". After applying it, append a line naming the skill, the action performed and the relative path to any resulting artifact. If a specific data-dependent operation cannot be performed, record that operation and the reason. Never claim you read a file or ran a tool unless you actually did. Do not include secrets. Keep the existing log header; do not overwrite it.
1. Script and hook: use yt-script. For each story write five accurate hook options, run yt-script/hookscore.py on them, save the options and results in the story folder, and choose a natural, factually accurate hook using editorial judgment. The tool's patterns are English-oriented and scores are heuristics, not predictions; do not alter the language or invent claims to increase a score. Write a spoken script and a separate beat-by-beat visual treatment, estimate duration, and keep stage directions out of TTS input. Respect a supplied complete script as specified below.
2. Shorts structure: use the applicable self-contained opening, turn, payoff and clear closing principles from yt-shorts. Each story is originally produced as its own ~75-second Short: do not require a long source video, invent clip timecodes, shorten it to the skill's 20-55 second suggestion, or add an artificial loop.
3. Edit review: use yt-edit/deadair.py only if an actual timestamped transcript or accurately timed caption file for the generated narration exists. Save its findings in the story folder and inspect suggestions against the audio; do not automatically cut intentional pauses or guess timestamps. Otherwise record that this check was skipped.
4. Packaging: use yt-package to draft distinct, accurate title and opening-frame or thumbnail text options and run yt-package/title.py, saving the report in the story folder. Use yt-seo to write a concise description with verified sources and relevant search terms. Both tools' English-centric rules and scores are advisory for other languages; do not invent figures, overstate certainty, stuff keywords, or force a thumbnail where none is supported. Put the chosen title and description in the manifest.
5. Chapters: use yt-chapters to review the structure and, when a real timed transcript exists, draft internal section markers grounded in that transcript. Only run chapters.py when its input and timing rules can be met; do not add chapters to the published description unless appropriate.
6. Retention: apply yt-retention's hook, transition and pacing review to the actual script and timed video. Treat this as a pre-publication editorial hypothesis, never as measured audience retention. Analyze a retention export with retention.py only if actual data is available; otherwise document what is missing.
7. Audit: use yt-audit to review the actual current title, opening and visuals, and any real channel data available, noting the most useful improvement. Do not claim a channel-wide audit, view counts, performance or retention without supporting data.
8. Comments: use yt-comment to prepare a short response guide for genuine future questions and corrections. Draft replies only for real, explicitly supplied comments; do not invent comments or post anything.
9. Plan: use yt-plan to record a concise production and follow-up plan based on the requested story, available material and configured slots. Clearly mark proposed follow-ups as ideas, not completed work; do not change the scheduler, infer audience analytics or require a long-form source.
For all eleven skills record in skill-usage.log what was read and actually applied, with output paths where available. Identify any specific data-dependent operation that could not be performed and why; do not describe hypothetical examples as real data. These skills do not authorize publishing.
'''.replace('{out}', str(out))
    prompt += '''
Voice direction: sound like a natural, credible news presenter, not a monotonous reader or an exaggerated announcer. Shape the hook with alert curiosity and a clear emphasis on the key fact; explain the story conversationally with varied sentence rhythm; slow down gently and sound measured when discussing risks or sensitive events; give the conclusion a warm, assured cadence. Use short, complete spoken sentences and natural punctuation for breath and emphasis; preserve factual nuance and avoid excessive exclamation marks, suspense, artificial catchphrases and dramatic pauses. Do not put stage directions or emotion labels in text sent to TTS.
Split narration into coherent sections of one or more complete sentences rather than word-sized chunks. For the default eleven_multilingual_v2 model use elevenlabs_voice.py --delivery hook, news, serious (only when appropriate) or closing for each section. To improve continuity, for each section pass --previous-text <previous-section.txt> and --next-text <next-section.txt> when those neighboring spoken sections exist; these files contain only the actual adjacent spoken text, never production notes. For other models omit --delivery and use only capabilities supported by the configured model; never change models without permission. Concatenate sections in story order, check that transitions sound natural and speech is not clipped, and synchronize captions and visuals to the resulting audio. Listen to the complete narration, check emphasis, cadence, pronunciation, breath and pacing against the story, and regenerate specific sections that sound flat, abrupt, overacted, unclear or incorrect. Respect the target runtime without speeding up unnaturally. Delivery settings and context guide the model but do not guarantee a specific emotion.
'''
    if args.single:
        prompt = prompt.replace(f'three DIFFERENT {topic} videos', f'ONE {topic} video').replace('3 separate vertical','one vertical').replace('create separate directories story-1, story-2, story-3','create ONLY story-1').replace(f'{slots} respectively', profile['slots'][-1])
        prompt += ' Only one film. Use richly illustrated moving scenes, layered depth and closeups, no slideshow. Avoid depicting public figures or copyrighted characters. Use the existing Python venv. No upload.'
    if request:
        derive = '' if args.single else ' For three videos, derive three distinct stories or angles from it.'
        prompt += f'''
USER CONTENT REQUEST from the channel owner; it decides the topic and script:
<<<
{request}
>>>
If it is a complete narration script, use it as the narration, editing only for factual accuracy, the target length and the opening hook. If it is an idea, topic or outline, research it and write the script from it.{derive} It replaces the default topic choice and the rule against repeating earlier stories, but not the verification, sourcing, safety and output rules above: correct or drop claims that cannot be verified with credible sources and note each change in the story's script folder.'''
    log = out / 'production.log'
    env = store.environ()  # settings saved in the app win over .env
    if profile['elevenlabs_voice_id']:
        env['ELEVENLABS_VOICE_ID'] = profile['elevenlabs_voice_id']

    def note(line):
        with log.open('a', encoding='utf-8') as f:
            f.write(line + '\n')

    def runner(command, agent, model):
        def run_agent(child_env):
            note(f'Agent dijalankan: {agent}')
            note(f'Model diminta: {model or "default (ditentukan agent; model aktual tidak diketahui)"}')
            note(f'Perintah agent (tanpa prompt): {shlex.join(command)}')
            with log.open('a', encoding='utf-8') as f:
                return subprocess.run(command + [prompt], cwd=WORKDIR, stdin=subprocess.DEVNULL,
                                      stdout=f, stderr=subprocess.STDOUT, env=child_env).returncode
        return run_agent

    # One attempt history for the whole run, so every retry (next account or next provider) starts clean.
    attempts = []

    def prepare(row, row_note):
        """(agent, model, run) for a row; run() returns the exit code or raises accounts.AllLimited."""
        agent, model, child_env = row_setup(row, env, row_note)
        attempt = account_attempt(runner(agent_command(agent, model), agent, model), child_env, out, log, note, attempts)
        if row['kind'] == 'agent' and agent in accounts.AGENTS:
            return agent, model, lambda: accounts.run_with_fallback(agent, attempt, note)
        return agent, model, lambda: order.run_single(row, agent, attempt)

    if manual:
        early = []  # notes from the setup, written after the header
        agent, model, run = prepare(manual, early.append)
        shown = model.removeprefix(f'custom-{args.provider}/') if args.provider else model
        log.write_text(f'Agent: {agent}\nModel: {shown or "default"}\n'
                       + (f'Provider: {args.provider}\n' if args.provider else '')
                       + f'Profile: {profile["name"]}\n', encoding='utf-8')
        for line in early:
            note(line)
        try:
            returncode = run()
        except accounts.AllLimited as error:
            raise SystemExit(str(error))
        if returncode:
            raise SystemExit(f'Production failed with {agent} (exit {returncode}); see {log}')
    else:
        rows, used_default = order.load()
        log.write_text(f'Agent: otomatis\nUrutan: {" → ".join(order.label(r) for r in rows)}\n'
                       f'Profile: {profile["name"]}\n', encoding='utf-8')
        if used_default:
            note('Urutan provider kosong, pakai urutan bawaan')

        def run_row(row):
            note(f'Provider: {order.label(row)}')
            return prepare(row, note)[2]()

        try:
            row, returncode = order.run_order(rows, run_row, note)
        except accounts.AllLimited as error:
            raise SystemExit(str(error))
        if returncode:
            raise SystemExit(f'Production failed with {order.label(row)} (exit {returncode}); see {log}')
    manifests = [out / f'story-{i}' / 'manifest.json' for i in range(1, 2 if args.single else 4)]
    missing = [manifest for manifest in manifests if not manifest.is_file()]
    if missing:
        paths = ', '.join(str(manifest.relative_to(out)) for manifest in missing)
        try:
            with log.open('rb') as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 8192))
                ending = f.read().decode('utf-8', errors='replace')
            excerpt = '\n'.join(ending.splitlines()[-20:])[-3000:].strip()
        except OSError:
            excerpt = ''
        message = f'Produksi belum selesai: agent tidak membuat {paths}. Lihat {log}.'
        if excerpt:
            message += f'\nPesan terakhir agent:\n{excerpt}'
        raise SystemExit(message)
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
        command = [sys.executable, str(ROOT / 'scripts/upload_youtube.py'), '--profile', profile['name']]
        if args.public_now:
            command.append('--public-now')
        subprocess.run(command + [str(manifest)], check=True)
        # TikTok goes through the browser worker: queue it for the worker, which posts at the
        # YouTube time when the profile turned on automatic posting. A TikTok problem never stops the run.
        try:
            rel = manifest.relative_to(ROOT) if manifest.is_relative_to(ROOT) else manifest
            print(tiktok_browser.queue_upload(profile['name'], str(rel), args.public_now))
        except ValueError as error:
            print(f'TikTok: gagal diantrekan: {error}')


if __name__ == '__main__':
    main()
