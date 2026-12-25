# Multiple Codex/Claude Accounts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Store several Codex and Claude accounts in priority order, use the first one not limited, and on a usage-limit failure mark it and rerun the batch with the next account.

**Architecture:** A new module `scripts/accounts.py` owns account storage (SQLite via `store.connect`), limit detection, the per-account environment and the fallback loop. `run_daily.py` wraps its agent call in that loop, so the UI and the scheduler both get fallback. `web_ui.py` adds account endpoints, a Codex device-login job and an "Akun agent" box in Pengaturan.

**Tech Stack:** Python 3.12 stdlib (sqlite3, zoneinfo, subprocess, unittest), vanilla JS embedded in `web_ui.py`, Codex CLI (`codex login --device-auth`, `CODEX_HOME`), Claude Code (`CLAUDE_CODE_OAUTH_TOKEN`).

**Spec:** `docs/superpowers/specs/2026-12-25-agent-accounts-design.md`

## Global Constraints

- Agents with accounts: `codex` and `claude` only. opencode and `--provider` runs are untouched.
- Codex account dir: `credentials/agents/codex/<name>/`, passed as `CODEX_HOME`. The host `~/.codex/auth.json` is never copied.
- With zero Codex accounts, a codex run is exactly today's single attempt using the mount.
- Claude implicit account name `env` (reserved): exists when the environment has `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`; always last; not reorderable or deletable; label "dari .env"; runs with environment untouched.
- Saved Claude account env: set `CLAUDE_CODE_OAUTH_TOKEN`, remove `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`.
- Fallback triggers only on a recognised limit message in the last 4000 characters of the attempt's output.
- Reset time from the message; if unparseable, now + 5 hours. Timezone `AUTOMATION_TIMEZONE` (default `Asia/Jakarta`).
- All accounts limited: run fails with `Semua akun <agent> kena limit; paling cepat reset HH:MM`. Scheduler records failure, no same-day retry.
- Account names match `store.NAME` (`^[a-z0-9][a-z0-9-]{0,39}$`).
- Token values never leave the server; UI gets `'••••' + last 4` hint, as with provider keys.
- UI strings in Indonesian; code and comments in English, matching the surrounding style.
- Tests: stdlib `unittest` in `tests/`, run with `python3 -m unittest discover -s tests -v` (repo has no test suite or pytest dependency yet).

## Review Focus

- A limit phrase quoted early in the log by a tool (not in the tail) must not switch accounts → test in Task 2.
- A reset time like "resets 3pm" already past today must mean tomorrow 15:00, not a time in the past → test in Task 2.
- A failed or cancelled Codex login must leave no directory and no account row, so the name can be reused → test in Task 4.
- Deleting a limited account and re-adding the same name must start unlimited → test in Task 1.
- A saved Claude account run must not carry `ANTHROPIC_API_KEY` from `.env` (it would override the subscription token) → test in Task 1.

---

### Task 1: Account storage and per-account environment

**Files:**
- Create: `scripts/accounts.py`
- Modify: `scripts/store.py` (table creation inside `connect`, next to `providers`)
- Test: `tests/test_accounts.py` (plus `tests/__init__.py` empty, and a helper in the test that points `store.DB` at a temp file and resets `store._ready = False`; also patch `accounts.CODEX_DIR` to a temp dir)

**Interfaces:**
- Produces (all in `scripts/accounts.py`):
  - `AGENTS = ('codex', 'claude')`, `ENV_ACCOUNT = 'env'`, `CODEX_DIR: Path = ROOT / 'credentials' / 'agents' / 'codex'`, `ZONE = ZoneInfo(os.environ.get('AUTOMATION_TIMEZONE', 'Asia/Jakarta'))`
  - `codex_home(name: str) -> Path`
  - `list_accounts(agent: str, now: datetime | None = None) -> list[dict]` — ordered; each `{'name', 'label', 'implicit': bool, 'limited_until': datetime | None (None when past), 'last_error': str, 'token': str (claude saved only)}`; Claude `env` appended last when the environment (via `store.environ()`) has a token.
  - `save_account(agent: str, name: str, label: str = '', token: str = '') -> None` — new accounts go last; claude requires a token on create, empty token on update keeps the old one; codex requires `codex_home(name) / 'auth.json'` to exist; rejects `env` and bad names with `ValueError` (Indonesian message).
  - `delete_account(agent, name) -> None` — removes row, limit row and (codex) the directory.
  - `reorder(agent: str, names: list[str]) -> None` — must be exactly the saved names.
  - `mark_limited(agent, name, until: datetime, error: str) -> None`, `clear_limit(agent, name) -> None`
  - `pick(agent: str, exclude: set[str] = frozenset(), now=None) -> dict | None`
  - `earliest_reset(agent: str, now=None) -> datetime | None`
  - `account_env(agent: str, account: dict) -> dict[str, str | None]` — `None` means remove the key.
  - `describe(now=None) -> dict[str, list[dict]]` — per agent, accounts without `token`, plus `'hint'` and `'limited_until'` as `HH:MM` string or `None`.
- Tables (created in `store.connect`): `accounts (agent TEXT, name TEXT, data TEXT NOT NULL, PRIMARY KEY (agent, name))` with `data = {'label', 'position', 'token'?}`; `account_limits (agent TEXT, name TEXT, until TEXT NOT NULL, error TEXT NOT NULL, PRIMARY KEY (agent, name))`. Limits live in their own table so the implicit `env` account can be limited.

- [ ] **Step 1: Write failing tests** in `tests/test_accounts.py`, class `StorageTest`:
  - `test_order_and_pick`: save claude `a` (token `tok-aaaaaaaa`), `b`; `pick('claude')['name'] == 'a'`; `mark_limited('claude','a', now+1h, 'x')` → `pick` gives `b`; `pick(..., now=now+2h)` gives `a` again.
  - `test_reorder`: `reorder('claude', ['b','a'])` → names `['b','a']`; `reorder('claude', ['a'])` raises `ValueError`.
  - `test_env_account_last`: with `CLAUDE_CODE_OAUTH_TOKEN` patched into `os.environ`, `list_accounts('claude')[-1]` has `name == 'env'`, `implicit is True`; without it and without `ANTHROPIC_API_KEY`, no `env` entry; `save_account('claude','env', token='t'*10)` raises `ValueError`.
  - `test_delete_clears_limit`: mark `a` limited, delete, re-save `a` → `list_accounts` shows `limited_until is None`.
  - `test_codex_requires_auth_file`: `save_account('codex','one')` raises; after writing `codex_home('one')/'auth.json'` it succeeds; `delete_account` removes the directory.
  - `test_claude_env_strips_api_keys`: `account_env('claude', saved)` == `{'CLAUDE_CODE_OAUTH_TOKEN': token, 'ANTHROPIC_API_KEY': None, 'ANTHROPIC_AUTH_TOKEN': None, 'ANTHROPIC_BASE_URL': None}`; for the `env` account `== {}`; codex → `{'CODEX_HOME': str(codex_home(name))}`.
  - `test_describe_hides_token`: no `'token'` key anywhere in `describe()`; claude `a` hint `'••••aaaa'`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts -v` — Expected: FAIL (`ModuleNotFoundError: accounts`).
- [ ] **Step 3: Implement** the tables in `store.connect` and the interface above in `scripts/accounts.py`, using `store.connect(write=True)` for writes and `store.NAME` for validation. Module docstring in the style of `store.py`.
- [ ] **Step 4: Run** the same command — Expected: all PASS.
- [ ] **Step 5: Commit** `git add scripts/accounts.py scripts/store.py tests/ && git commit -m "Add agent account storage"`

### Task 2: Usage-limit detection

**Files:**
- Modify: `scripts/accounts.py`
- Test: `tests/test_accounts.py` (class `LimitTest`)

**Interfaces:**
- Produces: `detect_limit(agent: str, text: str, now: datetime) -> datetime | None` — returns the reset time when the last 4000 characters of `text` contain a limit message for `agent`, else `None`. `LIMIT_PATTERNS: dict[str, re.Pattern]` with the sample messages each was written against in a comment beside it.

- [ ] **Step 1: Write failing tests** (`now = datetime(2026,12,25,14,0,tzinfo=ZONE)`):
  - `test_codex_try_again_in`: `"You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), or try again in 2 hours 13 minutes."` → `now + 2h13m`.
  - `test_codex_try_again_in_days`: `"... try again in 1 day 3 hours."` → `now + 27h`.
  - `test_claude_resets_pm`: `"You've hit your limit · resets 5pm (Asia/Jakarta)"` → `2026-12-25 17:00`.
  - `test_claude_reset_past_means_tomorrow`: `"Claude usage limit reached. Your limit will reset at 9am"` → `2026-12-26 09:00`.
  - `test_claude_epoch`: `"Claude AI usage limit reached|1767240000"` → `datetime.fromtimestamp(1767240000, ZONE)`.
  - `test_unparsed_reset_defaults_5h`: codex `"You've hit your usage limit."` → `now + 5h`.
  - `test_only_tail_counts`: the codex limit message followed by 5000 characters of other output → `None`.
  - `test_other_failure`: `"Error: render failed"` → `None`; a claude message checked with agent `codex` → `None`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts.LimitTest -v` — Expected: FAIL (`detect_limit` missing).
- [ ] **Step 3: Implement** `detect_limit`. Before finishing, try to confirm the patterns against real CLI output if any exists in `outputs/**/production.log` (`grep -ri "limit" outputs --include=production.log`); add any real message found as an extra test case.
- [ ] **Step 4: Run** the tests — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -am "Detect agent usage-limit messages"` (add the test file).

### Task 3: Fallback loop in production

**Files:**
- Modify: `scripts/accounts.py`, `scripts/run_daily.py:115-136` (the block that opens `production.log` and runs the agent)
- Test: `tests/test_accounts.py` (class `FallbackTest`)

**Interfaces:**
- Consumes: `pick`, `mark_limited`, `account_env`, `detect_limit`, `earliest_reset`, `list_accounts` from Tasks 1–2.
- Produces:
  - `class AllLimited(Exception)` — message `Semua akun <agent> kena limit; paling cepat reset HH:MM` (or without the time part when unknown).
  - `run_with_fallback(agent: str, attempt: Callable[[dict | None, dict], tuple[int, str]], note: Callable[[str], None], now: Callable[[], datetime] = ...) -> int` — when `list_accounts(agent)` is empty, calls `attempt(None, {})` once and returns its code. Otherwise loops: pick an account not yet tried, `note(f'Account: {name}')`, call `attempt(account, account_env(...))`; exit 0 → return 0; limit detected in the returned output → `mark_limited`, `note(f'Akun {name} kena limit sampai HH:MM, ganti ke akun berikutnya')`, continue; any other failure → return the code. Nothing left → raise `AllLimited`.

- [ ] **Step 1: Write failing tests** with a fake `attempt` that records calls and returns scripted results:
  - `test_no_accounts_single_attempt`: zero codex accounts → one call with `(None, {})`, returns its code.
  - `test_switch_on_limit`: claude `a`, `b`; `a` returns `(1, "You've hit your limit · resets 5pm")`, `b` returns `(0, '')` → result 0, calls `['a','b']`, `a` now limited, notes contain `Account: b`.
  - `test_non_limit_failure_no_switch`: `a` returns `(1, 'render failed')` → result 1, `b` never called, `a` not limited.
  - `test_all_limited`: both limited by output → raises `AllLimited` whose message starts `Semua akun claude kena limit`.
  - `test_skips_already_limited`: `a` pre-marked limited → first call is `b`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts.FallbackTest -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `run_with_fallback` in `accounts.py`.
- [ ] **Step 4: Wire into `run_daily.py`.** For `codex`/`claude` without `custom`, call `accounts.run_with_fallback` with an `attempt` that: on a retry (not the first call) removes `out/story-*` directories; applies the env overrides to a copy of `env` (pop keys whose value is `None`); appends `--- attempt N (account X) ---` to `production.log`; runs the same `subprocess.run` as today writing to the log; returns `(returncode, text written by this attempt)` read from the log offset taken before the run. Open `production.log` in `'w'` once for the header, then append per attempt. Catch `AllLimited` and `raise SystemExit(str(error))`. opencode and `--provider` runs keep the current single call.
- [ ] **Step 5: Run** all tests `python3 -m unittest discover -s tests -v` — Expected: PASS. Then smoke-check the wiring without an agent: `python3 -c "import sys; sys.path.insert(0,'scripts'); import run_daily"` — Expected: no error.
- [ ] **Step 6: Commit** `git commit -am "Fall back to the next agent account on usage limits"` (add tests).

### Task 4: Codex device login command

**Files:**
- Modify: `scripts/accounts.py` (add a `main()` CLI: `python3 scripts/accounts.py login-codex --name N [--label L]`)
- Test: `tests/test_accounts.py` (class `LoginTest`)

**Interfaces:**
- Consumes: `codex_home`, `save_account`.
- Produces: `login_codex(name: str, label: str = '', codex: str = 'codex') -> int` — validates the name and that it is not saved yet; creates `codex_home(name)`; runs `[codex, 'login', '--device-auth']` with `CODEX_HOME` set, stdout/stderr inherited (the UI reads them from the job log); exit 0 and `auth.json` present → `save_account('codex', name, label)` and return 0; otherwise removes the directory and returns non-zero. CLI exit code = return value.

- [ ] **Step 1: Write failing tests** using a fake codex: a temp executable shell script passed as `codex=`:
  - `test_login_success`: fake prints `Open https://auth.openai.com/codex/device and enter ABCD-12345`, writes `$CODEX_HOME/auth.json`, exits 0 → returns 0, `list_accounts('codex')` has the name.
  - `test_login_failure_cleans_up`: fake exits 1 → returns non-zero, directory gone, no row; a second successful login with the same name works.
  - `test_login_exit0_without_auth_file`: fake exits 0 but writes nothing → non-zero, no row.
  - `test_login_existing_name`: name already saved → `ValueError`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts.LoginTest -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `login_codex` and `main()` (argparse, like other scripts).
- [ ] **Step 4: Run** all tests — Expected: PASS. If the Codex CLI is available locally, run `CODEX_HOME=$(mktemp -d) codex login --device-auth` once, note the exact URL and code lines it prints, and cancel; record them in a comment next to the UI regex in Task 5.
- [ ] **Step 5: Commit** `git commit -am "Add Codex device login for agent accounts"`.

### Task 5: Accounts in the web UI

**Files:**
- Modify: `scripts/web_ui.py` — server functions near `start_auth`/`auth_status`, routes in `do_GET`/`do_POST`, JS next to `renderProviders`, generate panel near `loadModels`
- Modify: `README.md` (Pengaturan section: accounts, device login, `claude setup-token`, fallback behaviour)

**Interfaces:**
- Consumes: `accounts.describe`, `save_account`, `delete_account`, `reorder`, `clear_limit`, `ENV_ACCOUNT`; the CLI from Task 4.
- Produces (server):
  - `start_account_login(data: dict) -> dict` — refuses while a job with `kind == 'agent-login'` is running (`'Login akun lain masih berjalan'`) or the name exists; runs `[sys.executable, '-u', 'scripts/accounts.py', 'login-codex', '--name', name, '--label', label]` via `start_job('agent-login', ..., log=OUTPUTS / 'ui-auth' / f'codex-{name}.log', agent='codex', account=name)`.
  - `account_login_status() -> dict | None` — latest `agent-login` job: `{'status', 'account', 'url', 'code', 'log'}`; `url`/`code` only while running, matched from the job output (URL `https://auth.openai.com/\S+`, code per Task 4 note).
  - GET `/api/settings` adds `'accounts': accounts.describe()` and `'account_login': account_login_status()`.
  - GET `/api/state` adds `'accounts': accounts.describe()`.
  - POST `/api/account/save` `{agent, name, label, token}`; `/api/account/delete` `{agent, name}`; `/api/account/reorder` `{agent, names}`; `/api/account/clear-limit` `{agent, name}`; `/api/account/login` `{name, label}`. Place them before `profiles.load(...)` in `do_POST`, like the provider routes. All return `{'ok': True}` or the existing 400 error shape.
- Produces (UI):
  - Pengaturan: `el('fieldset',{id:'acctBox'})` after `provBox`, rendered by `renderAccounts()`. Per agent a list: label, pill `siap` / `limit sampai HH:MM`, `▲`/`▼` (disabled for `env`), `Reset limit` (when limited), `Hapus` (not for `env`, with `confirm`). Codex add form: name, label, button `Login akun Codex`; while a login runs show `Buka halaman login` link and the code, and poll `/api/settings` every 3 s until it stops. Claude add form: name, label, password token field, hint `Jalankan claude setup-token di laptop lalu tempel tokennya`. With no Codex account show `Belum ada akun; memakai ~/.codex/auth.json dari host`.
  - Generate panel: under `#agent`, a muted line `Akun: <label>` for the first available account of the chosen codex/claude agent, or a warning `Semua akun kena limit sampai HH:MM`; nothing for opencode or providers.

- [ ] **Step 1: Implement** the server functions and routes.
- [ ] **Step 2: Check** `python3 -m unittest discover -s tests -v` still passes and `python3 -c "import sys; sys.path.insert(0,'scripts'); import web_ui"` imports.
- [ ] **Step 3: Implement** the JS (`renderAccounts`, generate-panel hint) in the existing `el`/`put`/`post`/`toast` style.
- [ ] **Step 4: Verify in the browser** (use the `run` skill to start `scripts/web_ui.py` locally against a scratch `credentials/` copy or temp DB): add a Claude account with a dummy token → listed with hint, never the token (check `/api/settings` JSON); reorder; delete; with `CLAUDE_CODE_OAUTH_TOKEN` set the `env` row shows "dari .env" without delete/reorder; mark one limited via `python3 -c` and see the pill, `Reset limit`, and the generate-panel hint; start a Codex login with a fake `codex` on `PATH` and see the link and code appear, then the account after it exits.
- [ ] **Step 5: Update README.md** Pengaturan section and the agent paragraph (Codex: accounts from UI, mount used only when none exist; Claude: tokens from `claude setup-token`, `.env` token as last fallback; fallback on limits; scheduler gives up for the day when all are limited).
- [ ] **Step 6: Commit** `git commit -am "Manage agent accounts from the web UI"`.
