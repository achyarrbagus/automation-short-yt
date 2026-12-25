# Provider Order Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A saved, owner-ordered list of providers (agents and custom providers, each with a model) that automatic production walks through, moving to the next row only when the current one ends limited.

**Architecture:** New module `scripts/order.py` owns the order (storage, validation, default, status, limit marks for rows without accounts, the loop). `run_daily.py` gets an automatic mode (no `--agent`/`--provider`) that runs the order; a manual pick runs one provider with no cross-provider move, replacing `accounts.run_with_last_resort`. `web_ui.py` gets the Urutan provider box, two endpoints and an "Otomatis" choice in the generate form.

**Tech Stack:** Python 3 stdlib, SQLite through `store.connect`, embedded JS in `web_ui.PAGE`, stdlib `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-25-provider-order-design.md` (builds on `2026-12-25-devin-agent-design.md`, branch `achyarrbagus/devin-agent`).

## Global Constraints

- Move to the next row only on a recognised limit message, scanned in the last `accounts.TAIL` (4000) chars of the attempt's output; a non-limit failure ends the run with that row.
- Stored order: setting `PROVIDER_ORDER`, JSON list of `{"kind": "agent"|"provider", "name": ..., "model": ...}`; model empty = default.
- Default order when none saved (or the saved one is empty after dropping deleted custom providers): `[AUTOMATION_AGENT or codex]`, then `devin` when that agent is `codex` or `claude`.
- Limit marks in `account_limits`: custom provider `('provider', <name>)`, opencode `('opencode', 'default')`, Codex without saved accounts `('codex', 'host')`; Claude's `.env` account stays `('claude', 'env')`. Reset from the message, else now + 5 h.
- Generic limit regex (custom providers and opencode, in addition to the CLI's own): `\b429\b|rate limit|insufficient (?:credits|balance|quota)|quota exceeded|credit balance is too low` (case-insensitive).
- Log/messages verbatim: header `Agent: otomatis` and `Urutan: <label> → <label> ...`; switch `Semua akun <name> kena limit, pindah ke <label>` for agents, `<name> kena limit, pindah ke <label>` for opencode/custom; skip `Lewati <label>: <reason>`; failure `Semua provider kena limit; paling cepat reset HH:MM` or `Tidak ada provider yang bisa dipakai`; order fallback `Urutan provider kosong, pakai urutan bawaan`. Row label: `<name> (<model or default>)`.
- Manual pick (`--agent` / `--provider`) runs that provider only (account fallback inside it stays), no Devin last resort.
- `--model` without `--agent`/`--provider` is an error.
- Secrets (tokens, API keys, Devin codes) never in browser, logs, argv or Git. Tests never touch the repo's `credentials/` or ports 8765/8799; browser checks use port 8798 on a temp copy. No `docker build`.
- UI strings in Indonesian. Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. A custom provider in the saved order is deleted → its row drops out; if nothing is left, the default order runs and the log says `Urutan provider kosong, pakai urutan bawaan` (Task 1 test `test_deleted_provider_dropped_then_default`).
2. A custom row's saved model was removed from the provider's model list → the run uses the first listed model and logs it, not a crash (Task 2 test `test_custom_row_missing_model_uses_first`).
3. A limit mark whose time has passed → the row is usable again and shows `siap` (Task 1 test `test_expired_mark_usable`).
4. `429` or "rate limit" quoted early in a long log (e.g. an ElevenLabs retry) but not in the tail → not a limit (Task 1 test `test_generic_limit_only_in_tail`).
5. Row 1 fails with a non-limit error → row 2 never runs (Task 1 test `test_non_limit_failure_stops`).

---

### Task 1: `scripts/order.py` — order storage, status and loop

**Files:**
- Create: `scripts/order.py`
- Modify: `scripts/accounts.py` (zero-account Codex run marks `('codex', 'host')`; remove `LAST_RESORT` and `run_with_last_resort`), `scripts/run_daily.py` (call `run_with_fallback` directly)
- Test: `tests/test_order.py` (new), `tests/test_accounts.py` (move last-resort tests out; add host-mark test), `tests/test_run_daily.py` (drop last-resort expectations)

**Interfaces:**
- Consumes (existing): `store.connect`, `store.setting`, `store.save_settings` or direct `settings` write, `store.providers()/provider(name)`, `store.MODEL`; `accounts.list_accounts`, `pick`, `earliest_reset`, `detect_limit`, `_reset_time`, `_clock`, `AllLimited`, `ZONE`, `TAIL`, `DEFAULT_RESET`, `LIMIT_PATTERNS`.
- Produces:
  - `AGENT_NAMES = ('codex', 'claude', 'devin', 'opencode')`; `KEY = 'PROVIDER_ORDER'`; `GENERIC_LIMIT` (regex above).
  - `default_order() -> list[dict]`.
  - `load() -> tuple[list[dict], bool]` — rows (deleted custom providers dropped) and `True` when the default was used because the saved order is empty after dropping (not when nothing was ever saved).
  - `save(rows) -> list[dict]` — validates and stores normalised rows `{'kind','name','model'}`; `ValueError` messages: `Urutan provider kosong`, `Provider tidak dikenal: <name>`, `Provider ganda: <name>`, `Nama model tidak valid`, `Model tidak terdaftar di provider <name>`.
  - `label(row) -> str`.
  - `limit_key(row) -> tuple[str, str] | None` — `('provider', name)`, `('opencode', 'default')`, `('codex', 'host')` for Codex with no saved accounts, else `None` (accounts carry their own marks).
  - `status(row, now) -> dict` `{'state': 'siap'|'limit'|'tidak bisa dipakai', 'reason': str, 'until': str|None, 'until_iso': str|None}`. Not usable: Devin with no account (`belum ada akun Devin`), Claude with no account and no `.env` token (`belum ada akun Claude`). Limited: every account limited (until = `earliest_reset`), or own mark active.
  - `detect(row, agent, text, now) -> datetime | None` — `accounts.detect_limit(agent, text, now)` or, for opencode/custom rows, `GENERIC_LIMIT` in the tail (reset via `accounts._reset_time`, else +5 h).
  - `mark(row, until, error)`; `clear(kind, name)` (opencode/custom only, else `ValueError`).
  - `run_single(row, agent, attempt, now) -> int` — for rows without accounts: `code, output = attempt(None, {})`; on non-zero with `detect` → `mark` and raise `accounts.AllLimited(f'{row["name"]} kena limit')`.
  - `run_order(rows, run_row, note, now=lambda: datetime.now(ZONE)) -> tuple[dict, int]` — `run_row(row)` returns an exit code or raises `AllLimited`. Skips unusable/limited rows with `note('Lewati <label>: <reason or "limit sampai HH:MM">')`; on `AllLimited` notes the switch line to the next usable row; returns `(row that ran last, code)`; raises `AllLimited('Semua provider kena limit; paling cepat reset HH:MM')` (earliest reset over all rows) or `AllLimited('Tidak ada provider yang bisa dipakai')`.
  - `describe(now=None) -> dict` `{'rows': [row + status + label], 'first': label of first usable row or None, 'default': bool}` for the UI.
- `accounts.run_with_fallback`: unchanged except the zero-account branch, which for `codex` now also calls `mark_limited('codex', 'host', until, _limit_line(...))` before raising.

- [ ] **Step 1: Write failing tests** in `tests/test_order.py` (temp DB and patched `CODEX_DIR`/`DEVIN_DIR` like `AccountsTestCase`; clear Claude env vars):
  - `test_default_order` (`AUTOMATION_AGENT` unset → `[codex, devin]`; `claude` → `[claude, devin]`; `opencode` → `[opencode]`).
  - `test_save_validates` (each `ValueError` message above; custom model not in list rejected; agent model any `store.MODEL` name accepted).
  - `test_kind_separates_same_name` (custom provider named `claude` + agent `claude` both allowed in one order).
  - `test_deleted_provider_dropped_then_default` (Review Focus 1: `load()` returns `([...], True)` with the default rows).
  - `test_expired_mark_usable` (Review Focus 3).
  - `test_status_unusable` (Devin no account; Claude no account no env).
  - `test_codex_host_mark` (Codex without accounts, mark `('codex','host')` active → `limit`).
  - `test_generic_limit_only_in_tail` (Review Focus 4: `'429 Too Many Requests\n' + 'x' * 5000` → `None`; tail `rate limit exceeded` → a time).
  - `test_run_order_moves_on_limit` (row1 raises `AllLimited`, row2 returns 0 → `(row2, 0)`, note has `Semua akun codex kena limit, pindah ke claude (default)`).
  - `test_non_limit_failure_stops` (Review Focus 5: row1 returns 1 → `(row1, 1)`, row2 not called).
  - `test_skip_limited_row` (row1 mark active → not called, note `Lewati ...`).
  - `test_all_limited_message` (all rows limited → `Semua provider kena limit; paling cepat reset HH:MM` with the earliest of the marks; none with a time → `Tidak ada provider yang bisa dipakai`).
  - `test_run_single_marks_custom` (custom row, attempt returns `(1, 'insufficient credits')` → `AllLimited`, mark `('provider', name)` set; `(1, 'render failed')` → returns 1, no mark).
  - In `tests/test_accounts.py`: `test_zero_codex_limit_marks_host`; remove the `run_with_last_resort` tests (their cases are covered by the order tests).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_order -v` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `scripts/order.py` and the `accounts.py` changes. Removing `run_with_last_resort` means `run_daily.py` calls `accounts.run_with_fallback(args.agent, make_attempt(args.agent), note)` directly in this commit (manual runs: no Devin last resort); update the run_daily tests that expected the last resort. Task 2 adds automatic mode on top.
- [ ] **Step 4: Run** `python3 -m unittest discover -s tests -v` — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Add provider order storage and loop"` (add `scripts/order.py`, tests).

### Task 2: Automatic mode in `run_daily.py`

**Files:**
- Modify: `scripts/run_daily.py`
- Test: `tests/test_run_daily.py`

**Interfaces:**
- Consumes: `order.load`, `order.label`, `order.run_order`, `order.run_single`; `accounts.run_with_fallback`; existing `account_attempt`, `agent_command`, `provider_env`, `PROVIDER_AGENTS`.
- Produces:
  - `--agent` has no default; no `--agent` and no `--provider` = automatic mode; `--model` alone → `parser.error('--model perlu --agent atau --provider')`.
  - `row_setup(row, env, note) -> tuple[str, str, dict]` — `(agent, model, child_env)` for a row: agent rows use the row model (opencode empty → `OPENCODE_MODEL`); custom rows drop the agent's own credentials, add `provider_env`, use the row model if still listed else the first listed model with `note(f'Model {model} tidak ada lagi di provider {name}, pakai {first}')`, and prefix `custom-<name>/` for opencode.
  - Manual mode builds one row from the flags and runs it alone (no skipping, no order loop), so today's messages stay (`Semua akun <agent> kena limit; paling cepat reset HH:MM`).
  - Automatic mode: header `Agent: otomatis\nUrutan: ...\nProfile: ...`; `note('Urutan provider kosong, pakai urutan bawaan')` when `load()` says so; each row notes `Provider: <label>` before its attempts; failure `Production failed with <label> (exit N); see <log>`; `AllLimited` → `SystemExit(str(error))`.
  - All rows share one `attempts` list so every retry clears `story-*`.

- [ ] **Step 1: Write failing tests** (fake agent CLIs on PATH as the existing run tests do, temp profile/DB):
  - `test_auto_mode_runs_order` (order `[codex, claude]`, fake codex prints a Codex limit and exits 1, fake claude succeeds → exit 0; log has `Agent: otomatis`, `Urutan: codex (default) → claude (default)`, the switch line).
  - `test_manual_agent_no_cross_fallback` (`--agent codex`, codex limited, Devin account present → fails with `Semua akun codex kena limit`; devin never called).
  - `test_custom_row_missing_model_uses_first` (Review Focus 2).
  - `test_model_without_agent_errors`.
  - `test_auto_all_limited_message`.
  - Update existing tests that relied on the `AUTOMATION_AGENT` argparse default or on the Devin last resort.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.** Scheduler needs no change (it passes no agent).
- [ ] **Step 4: Run** full suite — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Run production through the provider order"`.

### Task 3: Web UI, README

**Files:**
- Modify: `scripts/web_ui.py`, `README.md`
- Test: `tests/test_web_ui.py`

**Interfaces:**
- Consumes: `order.describe`, `order.save`, `order.clear`, `list_models`, `store.describe_providers`.
- Produces:
  - `POST /api/order/save {rows}` → `{'ok': True, 'order': order.describe()}`; `POST /api/order/clear-limit {kind, name}`; `order` key in `/api/settings` and `/api/state`. Routes before `profiles.load`, like the account routes.
  - `generate(...)` accepts agent `auto`: no `--agent`/`--provider`/`--model` flags, batch `ui-otomatis-HHMMSS`, job `agent='otomatis'`.
  - Settings box **Urutan provider** above Akun agent: per row label, model select (`default` + `list_models(agent)`, or the custom provider's models), status text (`siap` / `limit sampai HH:MM` / `tidak bisa dipakai: <reason>`), naik/turun, hapus, `Reset limit` for limited opencode/custom rows; add control listing agents and custom providers not yet in the order; `Simpan urutan`. When `default` is true show `Urutan bawaan (belum disimpan)`.
  - `AUTOMATION_AGENT` select removed from Pengaturan → Produksi.
  - Generate form: first agent option `Otomatis (ikut urutan)` (value `auto`), selected by default; model select hidden for it; `acctHint` shows `Mulai dengan: <first>` or `Semua provider kena limit` when `first` is null.
  - README: section on Urutan provider (what moves the run on, manual vs Otomatis, custom provider cost warning, `codex/host` mark, Reset limit).
- [ ] **Step 1: Write failing tests:** `test_generate_auto_command` (command has no `--agent`/`--provider`/`--model`, batch starts `ui-otomatis-`), `test_order_save_route` (bad row → 400 with the `ValueError` text; good rows saved), `test_order_clear_limit_route`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** server and JS; `node --check` on the script extracted from `web_ui.PAGE`.
- [ ] **Step 4: Browser check** on a temp copy (empty `credentials/`), port 8798, fake CLIs: add a custom provider, build an order, change a model, reorder, save, reload and see it persist; generate form defaults to Otomatis. Stop the server, remove the temp dir. Leave 8799 alone.
- [ ] **Step 5: Run** full suite — Expected: PASS. **Commit** `git commit -m "Add provider order to the web UI"`.
