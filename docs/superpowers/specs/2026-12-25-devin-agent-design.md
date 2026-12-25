# Devin CLI as a production agent and last-resort fallback

## Intent

The owner has a Devin subscription and wants its quota as extra capacity for video production, on top of the
Codex and Claude accounts (see `2026-12-25-agent-accounts-design.md`). When every account of the chosen agent
is limited, production should move to Devin automatically, so the unattended scheduler does not miss a day.

## Today

- `run_daily.py` runs one agent CLI (`AGENTS`: codex, claude, opencode) in the container with `/workspace`,
  wrapped in `accounts.run_with_fallback(agent, attempt, note)`. That loop tries each account of one agent and
  raises `AllLimited` when none is left; `run_daily` turns it into `SystemExit`.
- `accounts.py` keeps accounts per agent (`AGENTS = ('codex', 'claude')`), limit marks, `account_env`,
  `detect_limit` with per-agent patterns, `login_codex` (device login job), and `describe()` for the UI.
- `web_ui.py` shows accounts per agent in Pengaturan → Akun agent and runs login jobs (`agent-login`).
- Devin CLI (checked locally, v3000.18.2): `devin -p --prompt-file F --permission-mode dangerous
  --respect-workspace-trust false --process-model in-process [--model M]`. Install:
  `curl -fsSL https://cli.devin.ai/install.sh | bash`. Credentials: `$XDG_DATA_HOME/devin/credentials.toml`
  (persistent API token, does not rotate; safe to share between machines). Login without a browser:
  `devin auth login --force-manual-token-flow` prints
  `Visit https://app.devin.ai/auth/cli/continue?... to sign in, then copy the code and paste it below.` and
  reads the code from stdin.

## Goals

- `devin` is a fourth agent: selectable in the generate form and as the default agent, running the same
  production prompt in the container.
- Devin accounts work like Codex accounts: several, ordered, limit marks, fallback between them. Each account
  has its own `XDG_DATA_HOME` directory under `credentials/agents/devin/<name>/`.
- Last resort: when a codex or claude run raises `AllLimited` (every account of that agent limited) and at
  least one Devin account is available, the same batch reruns with Devin's accounts. Logged as
  `Semua akun <agent> kena limit, pindah ke Devin`. Applies to UI runs and the scheduler.
- Add a Devin account from the UI: name + label, then "Login akun Devin" shows the sign-in link; the owner
  opens it, copies the code, pastes it in a field in the UI, and the app passes it to the waiting login.
- Dockerfile installs Devin CLI.

## Non-goals

- Devin Cloud / the Devin REST API; production always runs locally in the container.
- Falling back from codex to claude or the other way; only Devin is the cross-agent last resort.
- Model choice for the fallback: a Devin fallback run uses Devin's default model, whatever model was chosen
  for the original agent. A run where the owner picked `devin` directly can pass `--model`.
- Using the host's `~/.local/share/devin` login in the container.

## Anti-goals

- Falling back to Devin on non-limit failures (same rule as today: only a recognised limit message).
- The Devin token or the pasted code appearing in the browser, logs, job command lines or Git.
- opencode and custom-provider runs changing behaviour; they never fall back to Devin.

## Approaches

1. **Devin CLI as a local agent (chosen).** Same container, skills, ElevenLabs script and render tools as the
   other agents; plugs into the existing account and fallback code.
2. **Devin Cloud through the REST API.** Production would run in Devin's VM, which would need lemo-opuscar,
   ElevenLabs and render tools set up there, and the results downloaded back. Larger, more fragile, and the
   docs do not show how to fetch output files. Rejected.

The owner picked automatic last-resort fallback (A) over manual-only selection.

## Design

### Agent command (`run_daily.py`)

`AGENTS['devin'] = ['devin', '-p', '--permission-mode', 'dangerous', '--respect-workspace-trust', 'false',
'--process-model', 'in-process']`, run with `cwd=/workspace`. The prompt goes through `--prompt-file` (a file
in the batch dir) or as the trailing argument, whichever the CLI accepts reliably for long prompts. `--model`
when given. The prompt itself is unchanged; it already names `/opt/lemo-opuscar` paths.

### Accounts (`accounts.py`)

- `AGENTS = ('codex', 'claude', 'devin')`. Devin accounts mirror Codex: a directory per account,
  `devin_home(name)` = `credentials/agents/devin/<name>/`, saved only when
  `<dir>/devin/credentials.toml` exists. `account_env('devin', a)` = `{'XDG_DATA_HOME': dir}`.
- No implicit/`env` account for Devin. With zero Devin accounts a directly chosen devin run is a single
  attempt with the container's default environment (it will fail if not logged in, with Devin's own error).
- `detect_limit('devin', ...)`: patterns for Devin's quota/credit exhaustion. The real message is unknown;
  start with conservative patterns (for example "out of (?:ACUs?|credits)", "usage limit", "quota exceeded")
  and keep the list next to sample text, as for the other agents.

### Last resort (`run_daily.py` + `accounts.py`)

After `run_with_fallback(agent, ...)` raises `AllLimited` for codex or claude: if `accounts.pick('devin')`
returns an account, log the switch line, then run `run_with_fallback('devin', devin_attempt, note)` on the same
batch (story dirs cleared as on any retry, Devin command, Devin env). If Devin also ends in `AllLimited`, fail
with both messages. If there are no available Devin accounts, fail exactly as today. The production log header
keeps the original agent; the switch line records the change.

### Login (`accounts.py` CLI + `web_ui.py`)

- `python3 scripts/accounts.py login-devin --name N [--label L]`: creates the directory, starts
  `devin auth login --force-manual-token-flow --process-model in-process` with `XDG_DATA_HOME` set and stdin
  fed from a named pipe in the account directory; saves the account when the process exits 0 and
  `credentials.toml` exists; otherwise removes the directory (same cleanup rules as `login_codex`).
- UI: Devin section in Akun agent, same list controls as Codex. "Login akun Devin" starts the job; while it
  runs the UI shows the `https://app.devin.ai/auth/cli/continue?...` link (parsed from the log after
  stripping ANSI) and a code field. Submitting the code POSTs it to the server, which writes it to the pipe.
  The code is never logged and never echoed back. One agent-login job at a time, shared with Codex.

### Docker

Dockerfile installs Devin CLI with the official script into a directory on `PATH`. No compose change.

## Decisions made after review (controller's calls)

- The Devin fallback builds its own command from `AGENTS['devin']` without `--model`; a codex/claude model name
  never reaches Devin. A directly chosen devin run passes `--model` when one was picked.
- `devin -p` takes the prompt as the trailing argument (`devin [OPTIONS] [prompt]`, docs) and runs with
  `stdin=DEVNULL` like the other agents; `--prompt-file` only if argv length becomes a problem.
- Logs and UI: the `production.log` header and the batch's agent badge keep the original agent; the switch
  line records Devin. The final failure message names the agent that ran last (e.g. `devin`).
- Zero Devin accounts: `run_with_fallback('devin', ...)` already calls `attempt(None, {})`;
  `account_env` is not called for `None`, so no new handling is needed. The last resort never triggers.
- UI scope: Devin section in Akun agent (no token field, like Codex); `acctHint` covers devin; the model list
  for devin is `Default` only (`list_models('devin')` returns an empty list instead of raising); `devin` joins
  the agent dropdowns through `AGENTS`.
- Login job: `start_account_login` and `account_login_status` generalise over `agent` (`codex` | `devin`),
  each with its own URL pattern. Checked locally: the manual flow reads the code from stdin when stdin is not
  a TTY (with `</dev/null` it exits with "Failed to read code - user canceled"), so a pipe works. The code is
  written only to the pipe; if the CLI ever echoes it, the job log is filtered so the code never appears.
  Real login stays a manual verification step by the owner; tests use a fake `devin`.

## Left to the builder

- Exact pipe mechanics (FIFO vs. other) and timeouts for an abandoned login (the existing auth jobs time out
  after ~5 minutes; match that).
- Whether long prompts go via `--prompt-file` or argv.
- Devin limit patterns; verify against any real output that turns up and add it as a test fixture.
- Whether `devin` model listing for the generate form is worth adding (`Default` only is acceptable).
- Tests in `tests/` following the existing ones; fake `devin` executables for login and run tests.
