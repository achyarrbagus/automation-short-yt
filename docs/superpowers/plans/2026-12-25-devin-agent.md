# Devin CLI Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add Devin CLI as a fourth production agent with multiple accounts, and fall back to it automatically when every Codex or Claude account is limited.

**Architecture:** `scripts/accounts.py` learns a third account agent, `devin` (per-account `XDG_DATA_HOME` directory, limit patterns, a piped device-code login, and a last-resort wrapper around `run_with_fallback`). `scripts/run_daily.py` gets the Devin command and calls the last-resort wrapper. `scripts/web_ui.py` generalises the account login to Codex and Devin and adds the Devin section; the Dockerfile installs the CLI.

**Tech Stack:** Python 3.12 stdlib (os.mkfifo, subprocess, threading, unittest), vanilla JS in `web_ui.py`, Devin CLI.

**Spec:** `docs/superpowers/specs/2026-12-25-devin-agent-design.md` (builds on `docs/superpowers/specs/2026-12-25-agent-accounts-design.md`)

## Global Constraints

- Devin command: `['devin', '-p', '--permission-mode', 'dangerous', '--respect-workspace-trust', 'false', '--process-model', 'in-process']`, prompt as the trailing argument, `cwd=/workspace`, `stdin=DEVNULL`.
- Devin account dir: `credentials/agents/devin/<name>/`, passed as `XDG_DATA_HOME`; an account is saved only when `<dir>/devin/credentials.toml` exists. No implicit `env` account for Devin.
- Last resort only from `codex` or `claude` runs whose accounts all end `AllLimited`, and only when `accounts.pick('devin')` returns an account. Switch line: `Semua akun <agent> kena limit, pindah ke Devin`. opencode and `--provider` runs never fall back.
- Fallback Devin run never gets `--model`; a directly chosen `devin` run passes `--model` when one was picked.
- `production.log` header keeps the original agent; final failure message names the agent that ran last.
- Login: `devin auth login --force-manual-token-flow --process-model in-process`, code fed through stdin from the app; the code never appears in logs, job command lines, responses or Git. Login URL pattern `https://app\.devin\.ai/auth/cli/\S+`. One `agent-login` job at a time across Codex and Devin; abandoned login times out after 300 s.
- Fallback still triggers only on a recognised limit message in the last 4000 characters (existing rule).
- Names match `store.NAME`; UI strings Indonesian; code English; tests stdlib `unittest`, `python3 -m unittest discover -s tests -v`; every test class clears Claude env vars (existing `AccountsTestCase`).

## Review Focus

- A Devin limit message in a codex run's output must not count as a codex limit (patterns are per agent) → test in Task 1.
- Submitting a login code when no Devin login is waiting must return a clear error, not hang the server → test in Task 2.
- An abandoned Devin login (code never sent) must end, remove its directory and free the login slot → test in Task 2.
- A codex run limited with zero Devin accounts must fail exactly as before (same `AllLimited` message, no Devin line) → test in Task 3.
- Devin itself limited during the last resort must fail with both agents' messages, not loop → test in Task 3.

---

### Task 1: Devin accounts, environment and limit patterns

**Files:**
- Modify: `scripts/accounts.py`
- Test: `tests/test_accounts.py` (new class `DevinAccountTest`, plus cases in `LimitTest`; patch `accounts.DEVIN_DIR` to a temp dir in `AccountsTestCase` next to `CODEX_DIR`)

**Interfaces:**
- Produces: `AGENTS = ('codex', 'claude', 'devin')`; `DEVIN_DIR = ROOT / 'credentials' / 'agents' / 'devin'`; `devin_home(name: str) -> Path` (validates name like `codex_home`); `save_account('devin', name, label)` requires `devin_home(name) / 'devin' / 'credentials.toml'`; `delete_account('devin', name)` removes the directory; `account_env('devin', account) -> {'XDG_DATA_HOME': str(devin_home(name))}`; `list_accounts('devin')` has no implicit account; `describe()` includes `'devin'`; `LIMIT_PATTERNS['devin']`.

- [ ] **Step 1: Write failing tests:**
  - `test_devin_requires_credentials`: `save_account('devin','d1')` raises `ValueError`; after writing `devin_home('d1')/'devin'/'credentials.toml'` it succeeds; `delete_account` removes the directory.
  - `test_devin_env`: `account_env('devin', acct) == {'XDG_DATA_HOME': str(devin_home('d1'))}`.
  - `test_devin_no_env_account`: with `CLAUDE_CODE_OAUTH_TOKEN` set, `list_accounts('devin') == []`; `describe()['devin'] == []`.
  - `test_devin_limit_patterns` (LimitTest): each of `"You are out of ACUs"`, `"Error: out of credits for this billing period"`, `"Usage limit reached for your plan"`, `"quota exceeded"` → `now + 5h` for agent `devin`; `"Error: render failed"` → `None`.
  - `test_devin_message_not_codex_limit`: `detect_limit('codex', "You are out of ACUs", now) is None`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts -v` — Expected: new tests FAIL.
- [ ] **Step 3: Implement** in `accounts.py`, reusing the Codex helpers where the logic is the same (directory accounts differ only by base dir and credential file). Devin pattern: `out of (?:acus?|credits)|insufficient (?:acus?|credits)|usage limit reached|quota exceeded`, case-insensitive, with the comment that real Devin output has not been seen yet; reset is the 5-hour default.
- [ ] **Step 4: Run** the full suite — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -am "Add Devin accounts and limit patterns"` (add tests).

### Task 2: Devin device-code login

**Files:**
- Modify: `scripts/accounts.py` (function + `login-devin` subcommand in `main()`)
- Test: `tests/test_accounts.py` (class `DevinLoginTest`)

**Interfaces:**
- Consumes: `devin_home`, `save_account` (Task 1).
- Produces:
  - `login_code_pipe(name: str) -> Path` = `devin_home(name) / 'login-code.fifo'`.
  - `login_devin(name: str, label: str = '', devin: str = 'devin', timeout: float = 300) -> int` — validates the name and that it is not saved; clears a leftover unsaved directory; creates the directory and the FIFO; starts `[devin, 'auth', 'login', '--force-manual-token-flow', '--process-model', 'in-process']` with `XDG_DATA_HOME` set, `stdin=PIPE`, stdout/stderr inherited; a thread opens the FIFO for reading, reads one line and writes it plus `\n` to the process stdin; after exit 0 with credentials present → remove FIFO, `save_account('devin', name, label)`, return 0; otherwise (non-zero, no credentials, timeout → kill) remove the directory and return non-zero. Never prints the code.
  - `submit_login_code(name: str, code: str) -> None` — `code` stripped, 1–200 chars, no whitespace inside, else `ValueError('Kode tidak valid')`; opens the FIFO with `os.O_WRONLY | os.O_NONBLOCK` and writes `code + '\n'`; if the FIFO is missing or has no reader (`FileNotFoundError`/`ENXIO`) raise `ValueError('Tidak ada login Devin yang menunggu kode')`.
  - CLI: `python3 scripts/accounts.py login-devin --name N [--label L]`.

- [ ] **Step 1: Write failing tests** with a fake `devin` (temp shell script: prints `Visit https://app.devin.ai/auth/cli/continue?state=x to sign in, then copy the code and paste it below.`, `read code`, writes `$XDG_DATA_HOME/devin/credentials.toml` only if `$code` is `GOOD`, exits 0 or 1):
  - `test_devin_login_success`: run `login_devin('d1', devin=fake)` in a thread; wait for the FIFO to exist; `submit_login_code('d1', 'GOOD')`; thread returns 0; account saved; FIFO gone; the captured output does not contain `GOOD` (fake must not echo it).
  - `test_devin_login_bad_code_cleans_up`: submit `'BAD'` → non-zero, directory gone, no row.
  - `test_devin_login_timeout`: `timeout=1`, no code → non-zero within a few seconds, directory gone.
  - `test_submit_without_waiting_login`: `submit_login_code('nobody', 'X')` raises `ValueError` with `Tidak ada login Devin yang menunggu kode`.
  - `test_submit_rejects_bad_code`: `'a b'` and `''` raise `ValueError('Kode tidak valid')`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_accounts.DevinLoginTest -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `login_code_pipe`, `login_devin`, `submit_login_code`, the CLI subcommand.
- [ ] **Step 4: Run** the full suite — Expected: PASS, no hang.
- [ ] **Step 5: Commit** `git commit -am "Add Devin device-code login"` (add tests).

### Task 3: Devin agent command and last-resort fallback

**Files:**
- Modify: `scripts/accounts.py`, `scripts/run_daily.py` (`AGENTS`, `--agent` choices, model flag, the block around `run_with_fallback` at ~150-181)
- Test: `tests/test_accounts.py` (class `LastResortTest`), `tests/test_run_daily.py`

**Interfaces:**
- Consumes: `run_with_fallback`, `pick`, `AllLimited` (existing); Devin accounts (Task 1).
- Produces:
  - `LAST_RESORT = 'devin'`.
  - `run_with_last_resort(agent: str, make_attempt: Callable[[str], Callable], note: Callable[[str], None], now=...) -> tuple[str, int]` — runs `run_with_fallback(agent, make_attempt(agent), note, now)`; on `AllLimited` from `codex`/`claude`, if `pick('devin', now=now())` is not None: `note(f'Semua akun {agent} kena limit, pindah ke Devin')` and run `run_with_fallback('devin', make_attempt('devin'), note, now)`; returns `(agent_that_ran_last, returncode)`. If Devin also raises `AllLimited`, raise `AllLimited(f'{first}; {second}')`. No available Devin account → re-raise the original error unchanged.
  - `run_daily.py`: `AGENTS['devin']` per Global Constraints; `--agent` accepts `devin`; for a direct devin run `--model` is appended before the prompt; `make_attempt(agent)` builds that agent's command (devin fallback without `--model`) and returns `account_attempt(...)`; the failure message uses the returned agent.

- [ ] **Step 1: Write failing tests** (`LastResortTest`, fake attempts as in `FallbackTest`):
  - `test_codex_limited_falls_to_devin`: codex `a` limited by output, devin `d1` returns 0 → `('devin', 0)`; notes include `Semua akun codex kena limit, pindah ke Devin`.
  - `test_no_devin_account_same_error`: codex `a` limited, no devin accounts → `AllLimited` whose message equals what `run_with_fallback('codex', ...)` alone raises; no Devin note.
  - `test_devin_also_limited`: both limited → `AllLimited` containing `Semua akun codex kena limit` and `Semua akun devin kena limit`.
  - `test_non_limit_failure_no_devin`: codex `a` returns `(1, 'render failed')` → `('codex', 1)`, devin attempt never called.
  - `test_devin_run_no_further_fallback`: agent `devin`, `d1` limited → `AllLimited` mentioning devin only.
  - In `tests/test_run_daily.py`, `test_devin_command`: the devin command built for a fallback contains no `--model`; for a direct run with model `swe-1` it contains `['--model', 'swe-1']` before the prompt (test the command-building helper you extract, e.g. `agent_command(agent: str, model: str) -> list[str]`).
- [ ] **Step 2: Run** the new tests — Expected: FAIL.
- [ ] **Step 3: Implement** `run_with_last_resort` and the `run_daily.py` wiring (opencode/custom paths untouched).
- [ ] **Step 4: Run** the full suite and `python3 -c "import sys; sys.path.insert(0,'scripts'); import run_daily"` — Expected: PASS, import OK.
- [ ] **Step 5: Commit** `git commit -am "Run Devin as an agent and as last-resort fallback"` (add tests).

### Task 4: Devin in the web UI, Dockerfile and README

**Files:**
- Modify: `scripts/web_ui.py` (`AGENTS`, `list_models`, `start_account_login`, `account_login_status`, new route, JS `renderAccounts`/`acctHint`), `Dockerfile`, `README.md`
- Test: `tests/test_web_ui.py`

**Interfaces:**
- Consumes: `accounts.devin_home`, `submit_login_code`, CLI `login-devin` (Task 2); `describe()['devin']` (Task 1).
- Produces:
  - `web_ui.AGENTS` includes `'devin'`; `list_models('devin') -> []` (form shows only `Default devin`).
  - `start_account_login(data)` takes `data['agent']` in `('codex', 'devin')` (default `'codex'`), validates via the agent's home function, refuses an existing name, runs `accounts.py login-<agent> --name N --label L` as `start_job('agent-login', ..., log=OUTPUTS/'ui-auth'/f'{agent}-{name}.log', agent=agent, account=name)`.
  - `account_login_status()` returns `{'status','agent','account','url','code','log'}`; for devin `url` matches `https://app\.devin\.ai/auth/cli/\S+` and `code` is `None` (Devin needs the code typed in).
  - POST `/api/account/login-code` `{name, code}` → `accounts.submit_login_code`; response `{'ok': True}`; the code is never logged or returned.
  - UI: Devin section in Akun agent with the same list controls as Codex (no token field), add form (Nama, Label, `Login akun Devin`); while a Devin login runs: `Buka halaman login` link, a password-type field `Kode dari halaman Devin`, button `Kirim kode`; empty-state text `Belum ada akun Devin; Devin dipakai otomatis saat semua akun Codex/Claude kena limit`. `acctHint` covers devin.
  - Dockerfile: install with `curl -fsSL https://cli.devin.ai/install.sh | bash` and put its bin dir (`/root/.local/bin`, or what the installer reports) on `PATH`; `curl` added to apt packages if missing.

- [ ] **Step 1: Write failing tests** in `tests/test_web_ui.py`: `test_devin_login_status_url` (job log with ANSI + the fake Visit line → `url` starts `https://app.devin.ai/auth/cli/continue`, `code is None`, `agent == 'devin'`); `test_start_login_rejects_unknown_agent` (`agent='claude'` → `ValueError`); `test_list_models_devin_empty`.
- [ ] **Step 2: Run** them — Expected: FAIL.
- [ ] **Step 3: Implement** server changes and route (before `profiles.load`, like the other account routes).
- [ ] **Step 4: Implement** the JS in the existing style; run `node --check` on the script extracted from `web_ui.PAGE`.
- [ ] **Step 5: Verify in the browser** on a temp copy of `scripts/` (empty `credentials/`), port 8798 (8799 is the owner's own test server — leave it running; never 8765, never the repo's `credentials/`), with a fake `devin` on `PATH` like Task 2's: start a Devin login, see the link and code field, send `GOOD`, see the account listed; send a code when no login waits and see the error toast. Stop the server and remove the temp dir.
- [ ] **Step 6: Dockerfile + README:** add the install line; README: Devin as agent, multi-account, login steps (link → copy code → paste), last-resort behaviour. Check `docker build` only if Docker is available and it finishes in reasonable time; otherwise state it was not built.
- [ ] **Step 7: Run** full suite — Expected: PASS. **Commit** `git commit -am "Add Devin accounts and login to the web UI"` (add tests).
