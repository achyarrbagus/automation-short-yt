# Multiple Codex/Claude accounts with automatic fallback

## Intent

Production stops when the single Codex or Claude account runs out of quota. The daily scheduler runs
unattended, so a quota hit means a missed day until someone notices. The owner wants several accounts per
agent, and when one hits its usage limit the app should switch to the next one and carry on by itself. A
manual switch in the UI stays available.

## Today

- Codex: one account. `compose.yaml` mounts the host's `~/.codex/auth.json` read-only into
  `/root/.codex/auth.json` (services `automation` and `app`). Token refreshes cannot be written back.
- Claude: one token, `CLAUDE_CODE_OAUTH_TOKEN`, from `.env` or the process environment.
- `scripts/run_daily.py` builds the agent command (`AGENTS`), runs it once with `store.environ()` and writes
  its output to `<batch>/production.log`. The UI (`scripts/web_ui.py` `generate`) and the scheduler
  (`scripts/scheduler.py` `run`) both go through `run_daily.py`.
- `scripts/store.py` keeps profiles, settings and custom providers in SQLite (`credentials/studio.db`).
  Custom providers are the closest existing pattern (table + describe-for-UI without secrets).
- The UI already runs login jobs (`start_auth`, `auth_status`) and shows the login link from the log.

## Goals

- Store several accounts for `codex` and for `claude`, in a priority order.
- Every run (UI or scheduler) uses the first account of the chosen agent that is not marked limited.
- When a run fails because the account hit its usage limit, mark the account limited until its reset time
  and rerun the batch with the next available account, until one succeeds or none are left.
- Settings page: list accounts per agent with status (siap / limit sampai HH:MM), reorder, clear the limit
  mark, delete, add.
- Add a Codex account from the UI via device login; add a Claude account by pasting a token from
  `claude setup-token`.
- Existing setups keep working with no action.

## Non-goals

- opencode and custom providers: unchanged (custom providers already carry their own key).
- Picking an account per run in the generate form; the order decides. Reordering is the manual switch.
- Resuming a half-finished production; a fallback rerun starts the batch over.
- Retrying a scheduled run later the same day when every account is limited.
- Locking an account to one run at a time.
- Balancing load across accounts; accounts are used in order, not round-robin.

## Anti-goals

- Falling back on failures that are not quota limits (a broken render, bad prompt). That would burn through
  every account on one bug. Only a recognised limit message triggers the switch.
- Secrets reaching the browser or logs. Token values never leave the server; the UI gets a hint only, as with
  provider keys.
- Two concurrent runs corrupting each other's credentials.

## Approaches

1. **Per-account config directory (chosen).** Each Codex account gets its own `CODEX_HOME`
   (`credentials/agents/codex/<name>/`); each Claude account is a token passed as `CLAUDE_CODE_OAUTH_TOKEN`.
   The run picks the account by setting the environment. Concurrent runs with different accounts are safe,
   and Codex token refreshes land in that account's own writable directory.
2. **Swap a single auth.json.** Copy the active account's file into `~/.codex` on switch. Less code, but
   concurrent runs clash and a refreshed token can be overwritten. Rejected.

The owner picked 1.

## Design

### Storage (`store.py`)

New table `accounts (agent TEXT, name TEXT, data TEXT, PRIMARY KEY (agent, name))`. `data` holds:
`label`, `position` (int, order within the agent), `limited_until` (ISO timestamp or empty), `last_error`
(short text), and for claude `token`. Codex credentials live on disk in the account's `CODEX_HOME`, not in
the table. Names follow the existing `NAME` regex.

Functions mirroring providers: `accounts(agent)`, `save_account`, `delete_account` (also removes the
Codex directory), `reorder_accounts(agent, names)`, `mark_limited(agent, name, until, error)`,
`clear_limit`, `describe_accounts()` (no token values, a hint only), and `pick_account(agent, exclude)`
returning the first account in order whose `limited_until` is empty or past.

### Existing credentials

- Codex: the owner still uses the host's Codex login on the laptop. Codex refresh tokens rotate, so a copy
  in the container refreshing alongside the laptop would log one of them out. The host `auth.json` is
  therefore **never copied** into an account. Every Codex account, including the first, is added by device
  login from the UI, which gives the container its own session. While no Codex account exists, a run uses
  the read-only mount exactly as today (one attempt, no fallback), and the UI suggests adding an account.
  Once at least one account exists, the mount is not used.
- Claude: tokens from `claude setup-token` are long-lived and do not rotate, so sharing is safe. The token
  already in the environment (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, or `ANTHROPIC_AUTH_TOKEN` for a
  gateway with `ANTHROPIC_BASE_URL`) stays in the rotation as an implicit last account, shown in the UI as
  "dari .env" (not reorderable, not deletable from the UI). It is tried after every saved account and its
  limit mark is stored under the reserved name `env`.

### Run and fallback (`run_daily.py`)

The loop lives in `run_daily.py`, so the UI and the scheduler both get it. For agent `codex` or `claude`
without `--provider`:

1. `account = store.pick_account(agent, exclude=tried)`. None left: fail with
   "Semua akun <agent> kena limit; paling cepat reset HH:MM".
2. Set the environment: codex `CODEX_HOME=<account dir>`; claude `CLAUDE_CODE_OAUTH_TOKEN=<token>` and drop
   `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_BASE_URL` and the gateway model mapping
   (`ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL`, `ANTHROPIC_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`,
   `CLAUDE_CODE_SUBAGENT_MODEL`) so the subscription token is used.
   The implicit `env` Claude account runs with the environment untouched.
3. Write `Account: <name>` into the log header, run the agent.
4. Non-zero exit: scan this attempt's output for the agent's limit patterns. On a match, `mark_limited`
   with the reset time parsed from the message (fallback: now + 5 hours), log
   "Akun <name> kena limit, ganti ke akun berikutnya", clear the batch's story directories, and go to 1.
   No match: fail as today. Scan only the tail of the attempt's output, so a
   tool error quoted earlier in the log (ElevenLabs, render) cannot trigger a switch.

Each attempt appends to `production.log` with a separator rather than overwriting, so the history of
attempts stays visible.

Two runs may use the same account at once (for example the scheduler and a UI generate); this is no
different from two Codex sessions on one laptop. If it hits its limit, each run falls back on its own.

When every account is limited, the run fails and a scheduled run gives up for the day, as with any other
failure today. A same-day retry after the earliest reset is out of scope for this version.

Reset times in the UI and log use `AUTOMATION_TIMEZONE`.

Limit patterns are a small table per agent, kept in one place with the example messages they were written
against, so updating them after a CLI change is a one-line edit.

### Login and accounts UI (`web_ui.py`)

- Settings page gets an "Akun agent" box per agent (pattern of `renderProviders`): rows with label, status,
  up/down buttons, "Reset limit", "Hapus".
- Codex "Tambah akun": name + label, then a login job runs
  `CODEX_HOME=<new dir> codex login --device-auth`. The UI shows the verification URL and the one-time code
  from the log, using the existing auth job/status pattern (its own job kind or platform, so it does not
  collide with YouTube/TikTok logins). The account is saved once login exits 0 and `auth.json` exists; a
  failed login removes the directory.
- Claude "Tambah akun": name + label + token field (password input), with a hint to run
  `claude setup-token` on the laptop.
- Endpoints: `/api/accounts` (list), `/api/account/save`, `/api/account/delete`, `/api/account/reorder`,
  `/api/account/clear-limit`, `/api/account/login` (codex), plus the login status poll.
- The generate panel shows which account will be used next for the chosen agent, or a warning when all are
  limited.

### Compose

No change. The `~/.codex/auth.json` mount stays as the zero-accounts fallback. Account directories live in
`credentials/agents/codex/`, already writable through `./:/workspace` and outside Git.

## Left to the builder

- The exact limit regexes and reset-time parsing for each CLI; verify against real output where possible
  and include the sample messages as test fixtures.
- Whether the Codex device login prints URL and code in a form that needs extra parsing.
- UI layout details within the existing settings style; Indonesian UI strings.
- Test approach, following whatever the repo already does.
