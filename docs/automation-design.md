# Daily technology news Shorts

## Goal

Every day, produce three separate vertical videos in Indonesian, each approximately 1 minute 15 seconds, based on three distinct recent technology or AI stories. Research current sources, verify major claims, select a suitable Lemo-Opuscar visual style, generate narration using the user's ElevenLabs account, render, prepare captions and metadata, and schedule each video on the user's YouTube channel.

## Operational requirements

- Run inside Docker on a computer that is powered on, with persistent storage for generated material and state. Support restart and migration to another device.
- Keep API keys and OAuth tokens out of source control and container images. Use separate local configuration and a persistent credentials volume.
- Store sources, article and event dates, scripts, style choices, narration, final videos, subtitles, publishing metadata, job state and external video IDs for each run.
- Check that each story is adequately supported; skip and report stories that cannot be verified. Avoid repeating previously produced stories.
- Generate each video independently; failed stages must be retriable without re-uploading an already uploaded video. Preserve diagnostics and surface failures.
- Render portrait video, validate video/audio, duration and caption timing, then schedule using channel-specific audience data when available. Clearly label initial times as estimates when analytics are insufficient.
- The user has requested automatic publishing. Authenticate to the intended channel before enabling it. Respect API quotas and publishing restrictions.
- Keep ElevenLabs voice generation explicit and user-configured. Do not generate music in code; use an authorized music service or omit music.

## Configuration still needed

- YouTube channel and OAuth credentials, including consent to upload and schedule.
- ElevenLabs API key and voice ID, entered locally, and applicable credit/budget limits.
- A supported agent runtime and credentials available within the container for autonomous research and Lemo-Opuscar production.
- A concrete daily execution time, publishing time zone and initial fallback slots if channel audience analytics are unavailable.
- Hosting choice and persistence/backup details for switching devices.

## Readiness

The Docker pipeline generated three test videos and uploaded one private test. The scheduler is active; an unattended scheduled run and public scheduling remain unverified. Caption accuracy and news facts require review; see README.md.

Target channel: https://www.youtube.com/@shorttku (formerly @clipper_kecil), channel ID UCObelJAp5scW9P6Iey80H3A. The local OAuth helper and the uploader verify the channel ID, which survives handle changes. OAuth authorization has been performed and the channel identity was verified.
