# Instagram Reels Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Each channel profile can connect one Instagram Professional account and publish a validated video as a Reel manually from the web UI, with a test mode that stops before publishing.

**Architecture:** New `scripts/instagram.py`, modelled on `scripts/tiktok.py`: Facebook Login for Business OAuth with a local callback, a long-lived user token per profile in `credentials/`, account discovery through the profile's Facebook Pages, and a resumable-upload publish with a per-video state file and lock. `web_ui.py` adds an Instagram card per profile, app settings and per-video buttons. Scheduled Instagram publishing is out of scope (owner's roadmap stage 4, after the manual flow is tested with real credentials).

**Tech Stack:** Python 3 stdlib (`urllib`, `http.server`, `fcntl`), Meta Graph API `v24.0`, embedded JS in `web_ui.PAGE`, stdlib `unittest` with mocked Meta responses.

**Spec:** the owner's roadmap (draft in worktree `sixgill`: `docs/superpowers/plans/2026-12-25-instagram-reels.md`, stages 2, 3 and 5) plus the decisions in Global Constraints below; the owner asked to build now and fill in Meta credentials later. Starting material: draft `sixgill/scripts/instagram.py` (container → resumable upload → poll → `media_publish`).

## Global Constraints

- Settings (Pengaturan, group `Instagram`, like TikTok): `INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET` (secret), `INSTAGRAM_REDIRECT_PORT` (default `3456`). Redirect URI `http://localhost:<port>/callback/`. Bind address and no-browser follow `OAUTH_BIND_ADDR` / `OAUTH_NO_BROWSER` as TikTok does. `compose.yaml` maps `127.0.0.1:${INSTAGRAM_REDIRECT_PORT:-3456}` like TikTok's port.
- Graph API base `https://graph.facebook.com/v24.0`; login dialog `https://www.facebook.com/v24.0/dialog/oauth`; upload `https://rupload.facebook.com/ig-api-upload/v24.0/<container_id>`.
- Scopes: `instagram_basic,instagram_content_publish,pages_show_list,pages_read_engagement,business_management`. A login that did not grant `instagram_content_publish` saves nothing.
- Token: code → short-lived user token → long-lived token (`grant_type=fb_exchange_token`); stored as `credentials/instagram-token-<profile>.json`, mode 0600, atomic write, with `expires_at`. No refresh token exists: within 7 days of expiry the UI says to log in again; an expired token refuses to publish.
- Account discovery: `GET /me/accounts?fields=name,instagram_business_account{id,username}`. Pages without an IG account are ignored. One account → linked. Several → stored as candidates and the owner picks one in the UI. A profile already linked to account X rejects a login that does not offer X (same rule as TikTok's open_id).
- Profile field `instagram`: `{'account_id', 'username', 'candidates': [{'account_id','username','page'}]}` (default `None`, like `tiktok`). Disconnect deletes the token file and clears the field.
- Publish: `instagram.py publish --profile P [--dry-run] [--caption-file F] <manifest>`. Manifest must belong to the profile and pass `validate_video.validate`; video ≤ 300 MB. Caption default `title\n\ndescription` truncated to 2200 chars; the UI may send an edited caption via a file (never argv).
- Flow: `POST /{ig}/media` (`media_type=REELS`, `upload_type=resumable`, `caption`) → save container id → upload with headers `Authorization: OAuth <token>`, `offset: 0`, `file_size` → poll `status_code` every 5 s up to 10 min (`FINISHED` continues; `ERROR`/`EXPIRED` fail with the reason) → dry run stops here → save `publishing` → `POST /{ig}/media_publish` (`creation_id`) → save `published` with `media_id` → `GET /{media_id}?fields=permalink` (failure here is logged, never republishes).
- State: `instagram-upload-state.json` next to the manifest (dry run: `instagram-test-state.json`), atomic writes, `fcntl` lock per video, fields `status, account_id, username, container_id, media_id, permalink, error, updated_at`. Status values `started, uploading, processing, publishing, published, failed`. Existing state blocks a new publish except `failed` before `publishing` (retry allowed). State `publishing` without `media_id` → recovery: read the container `status_code`; `PUBLISHED` → mark `published` (find media via `GET /{ig}/media?fields=id,permalink` is optional; leaving `media_id` empty is acceptable); otherwise stop with `Status publikasi tidak pasti; periksa akun Instagram sebelum mencoba lagi` and never call `media_publish` again automatically.
- Tokens never in logs, argv, manifests, state files or UI responses; error messages from Meta are passed through after removing any `access_token=` value.
- UI strings in Indonesian. Confirm dialog for publish states that it publishes a Reel publicly to `@username`. Tests never call Meta (mock `instagram.request` / `urlopen`), never touch the repo's `credentials/`, never use ports 8765/8799; browser checks on 8798 with a temp copy. No `docker build`.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Double click / two publish jobs on the same video → the second is refused by the state file and lock; only one `media_publish` call (Task 1 `test_second_publish_refused`).
2. Response of `media_publish` lost (timeout) → rerun checks the container, marks `published` on `PUBLISHED`, otherwise refuses; never publishes twice (Task 1 `test_lost_publish_response_recovery`).
3. Login offers several Instagram accounts → nothing is published to a guessed account; the owner must pick (Task 1 `test_auth_multiple_accounts_candidates`, Task 2 select route test).
4. Token expired → publish refuses before creating a container; UI shows `Login ulang` (Task 1 `test_expired_token_refuses`).
5. Meta error text containing the token in a URL → logged without it (Task 1 `test_error_redacts_token`).

---

### Task 1: `scripts/instagram.py` — login, token, publish

**Files:**
- Create: `scripts/instagram.py`, `tests/test_instagram.py`
- Modify: `scripts/profiles.py` (`instagram` default `None`), `scripts/store.py` (three settings, secret flag on the app secret)

**Interfaces (produced, used by Task 2):**
- `STATE_FILE = 'instagram-upload-state.json'`, `TEST_STATE_FILE = 'instagram-test-state.json'`.
- `configured() -> bool` (app id and secret present); `redirect_uri() -> str`; `token_path(profile) -> Path`.
- `token_info(profile) -> dict | None` → `{'expires_at': float, 'expires_soon': bool, 'expired': bool}` without the token.
- `authorize(profile)` — CLI `auth`; prints `Please visit this URL to authorize Instagram: <url>`; ends by linking one account or saving candidates (`Pilih akun Instagram di aplikasi` printed).
- `select_account(profile_name, account_id)` — must be one of the candidates; sets `account_id`/`username`.
- `disconnect(profile_name)`.
- `caption(data, limit=2200) -> str`.
- `publish(profile, manifest, caption_text=None, dry_run=False) -> dict` (final state); CLI `publish`.

- [ ] **Step 1: Write failing tests** in `tests/test_instagram.py` (temp `profiles.CREDENTIALS`, temp DB, mocked `request` and upload): `test_auth_single_account_linked`, `test_auth_multiple_accounts_candidates`, `test_auth_without_publish_scope_saves_nothing`, `test_auth_other_account_rejected_for_linked_profile`, `test_token_file_private` (mode 0600, no token in profile JSON), `test_publish_happy_path` (call order: media → upload → status → media_publish → permalink; state `published`), `test_dry_run_stops_before_publish` (no `media_publish`; test state file only), `test_processing_error_marks_failed`, `test_second_publish_refused`, `test_lost_publish_response_recovery` (both PUBLISHED and IN_PROGRESS branches), `test_expired_token_refuses`, `test_error_redacts_token`, `test_manifest_of_other_profile_refused`, `test_video_too_large_refused`, `test_select_account_must_be_candidate`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_instagram -v` — Expected: FAIL.
- [ ] **Step 3: Implement** per Global Constraints, reusing the draft's flow and `tiktok.py`'s token/lock/callback patterns.
- [ ] **Step 4: Run** full suite — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Add Instagram Reels login and publishing"`.

### Task 2: Web UI, compose, README

**Files:**
- Modify: `scripts/web_ui.py`, `compose.yaml`, `README.md`, `.env.example`
- Test: `tests/test_web_ui.py`

**Interfaces:**
- Consumes Task 1's functions.
- Produces:
  - Profile card **Instagram** next to TikTok: `Login Instagram` / `Login ulang` (auth job platform `instagram`, URL parsed from the job log like TikTok, `www.facebook.com` added to the login-URL pattern), `@username`, token expiry (`berlaku sampai <tanggal>`, warning when `expires_soon`, `kedaluwarsa` when expired), candidate picker when `candidates` is set and no `account_id`, `Putuskan` (confirm). Disabled with a link to Pengaturan when not `configured()`.
  - Routes: `POST /api/instagram/select {account_id}`, `POST /api/instagram/disconnect`; publish via the existing upload route with modes `instagram` and `instagram-test` (job kind `upload`, log `ui-instagram.log`); edited caption written to `instagram-caption.txt` next to the manifest and passed as `--caption-file`.
  - Per video: buttons `Uji Instagram` (dry run) and `Publikasikan Reel` shown when the profile is linked, the video is ready and no `instagram-upload-state.json` exists (or it is `failed` before publishing); caption textarea prefilled with `caption()`; confirm text `Publikasikan "<judul>" sebagai Reel ke @<username>? Ini langsung tayang publik.`; result shows status and permalink link; `publishing`-without-media state shows `Perlu diperiksa`.
  - Settings group `Instagram` with the three settings; redirect URI shown for copying into the Meta app.
  - `compose.yaml` port mapping; README section (Meta app setup: Facebook Login for Business, IG Professional linked to a Page, permissions, redirect URI, app roles/App Review, 60-day token, test mode, recovery); `.env.example` keys.
- [ ] **Step 1: Write failing tests:** `test_instagram_publish_command` (no caption in argv, caption file written), `test_instagram_test_mode_command`, `test_instagram_select_route`, `test_instagram_disconnect_route`, `test_state_hides_tokens` (`/api/state` JSON has no token value).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement**; `node --check` on the JS from `web_ui.PAGE`.
- [ ] **Step 4: Browser check** on port 8798 with a temp copy, fake profile and a stubbed `instagram.py` (or patched functions): card states (not configured / not linked / candidates / linked), caption edit, confirm dialog text. Stop server, remove temp dir.
- [ ] **Step 5: Run** full suite — Expected: PASS. **Commit** `git commit -m "Add Instagram Reels to the web UI"`.
