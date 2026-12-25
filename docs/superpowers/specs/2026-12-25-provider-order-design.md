# Provider order: priority and fallback across agents and custom providers

## Intent

The owner pays for several subscriptions (Codex, Claude, Devin) and has custom providers with API keys. They want
to decide which one production uses first and where it goes next when that one runs out of quota, so daily
production keeps going without anyone watching. Today the order is fixed in code (the default agent, then Devin
as last resort for Codex/Claude) and custom providers never take part.

## Today

Built on branch `achyarrbagus/devin-agent` (see `2026-12-25-agent-accounts-design.md` and
`2026-12-25-devin-agent-design.md`).

- `run_daily.py` runs one agent: `--agent` (default: setting `AUTOMATION_AGENT`, else `codex`) or `--provider`
  (a custom provider; its API format picks `claude` or `opencode`, `--model` must be one of its models).
- Codex, Claude and Devin runs go through `accounts.run_with_last_resort`: accounts of the agent in order, then
  Devin's accounts when every Codex/Claude account is limited. opencode and custom-provider runs are one attempt.
- Limits: `accounts.detect_limit(agent, text, now)` scans the last 4000 chars of an attempt; marks live in
  `account_limits (agent, name, until, error)`; reset time from the message, else now + 5 h.
- The scheduler calls `run_daily.py --date --profile --upload` with no agent. The UI generate form sends
  `--agent` or `--provider` and `--model`; its batch is named `ui-<agent|provider>-HHMMSS`.
- Settings page: `AUTOMATION_AGENT` select under Produksi; Akun agent box per agent; custom providers box.

## Goals

- A saved **provider order**: a list of rows, each a provider plus a model. A provider is an agent
  (`codex`, `claude`, `devin`, `opencode`) or a saved custom provider. Model: `default` or a model name; for a
  custom provider one of its listed models.
- **Automatic runs follow the order**: the scheduler always; the UI when the agent field is
  "Otomatis (ikut urutan)", which becomes the form's default. The run starts with the first row that is
  available and moves to the next row only when the current one ends limited.
- **Manual pick runs only that provider**: choosing an agent or custom provider in the form runs it alone (with
  its own account fallback for Codex/Claude/Devin), no move to other providers. This replaces today's
  Codex/Claude → Devin last resort for manual picks.
- Settings page box **Urutan provider**: rows with provider, model select, status (siap / limit sampai HH:MM /
  tidak bisa dipakai), up/down, hapus, "Reset limit" for a limited custom provider or opencode; add-row control.

## Non-goals

- Moving on for failures that are not limits (render errors, bad prompt, missing login).
- A different order per channel profile.
- Retrying later the same day after a reset; when every row is limited the run fails, as today.
- Spending caps or cost tracking for custom providers.
- The same provider twice in the order (e.g. Claude Opus, then Claude Sonnet): its accounts share one limit state,
  so the second row would never help.

## Anti-goals

- A manual pick silently producing with another provider.
- One bug walking through every provider (only recognised limit messages move the run on).
- API keys or tokens reaching the browser, logs or job command lines (unchanged rule).

## Approaches

1. **The order runs inside `run_daily.py` (chosen).** One loop over the rows replaces
   `run_with_last_resort`; one batch and one `production.log` hold every attempt with a switch line between them.
   The UI and the scheduler get it for free since both call `run_daily.py`.
2. **The caller walks the order** (scheduler and UI rerun `run_daily.py` with the next row on an "all limited"
   exit code). Order logic twice, and a separate failed batch per attempt in the UI. Rejected.

The owner chose: move on only on limits (A); "Otomatis" default in the form, manual pick = that provider only (C);
custom providers may be in the order (B); each row carries its model (A); approach 1.

## Design

### Storage

Setting `PROVIDER_ORDER` in the `settings` table (internal, not shown as a free-text setting): JSON list of
`{"kind": "agent"|"provider", "name": "<agent or custom provider name>", "model": "<model or empty for default>"}`
(`kind` keeps a custom provider named like an agent apart). Saved only through its own endpoint, which validates:
known agent or existing custom provider, no duplicate (kind, name), at least one row, model empty or matching
`store.MODEL`; for a custom provider empty or one of its listed models. Agent models are not checked against
`list_models` (it returns `[]` when the CLI call fails); the select only offers that list. *(controller's call)*

Model meaning at run time *(controller's call)*: empty = the agent's default; for opencode empty =
`OPENCODE_MODEL` as today; for a custom provider empty = its first listed model (as `--provider` does). A saved
custom model no longer in the provider's list runs with the first listed model and logs a line saying so.

**Default when nothing is saved** (keeps current behaviour): `[AUTOMATION_AGENT or codex]`, plus `devin` after it
when that agent is `codex` or `claude`. A custom provider deleted later drops out of the order when read. If that
leaves the saved order empty, the default order is used and the log says so, so unattended production carries
on. *(controller's call)*

### Limits for opencode and custom providers

They have no accounts, so they get one limit mark each in `account_limits`: agent `provider` / name = the
custom provider's name, and agent `opencode` / name `default`. The same goes for a Codex run with no saved account
(the host login): mark `codex` / `host`. Claude's `.env` account is already marked as `claude` / `env`. With
these marks a limited row is skipped on later runs, its status shows the limit, and its reset counts in the final
message. *(controller's call)* A failed attempt is scanned (same tail rule) with
the patterns of the CLI that ran it plus generic API patterns: HTTP `429`, `rate limit`, `insufficient
(credits|balance|quota)`, `quota exceeded`, `credit balance is too low`. Reset from the message, else +5 h, same
parser as the agent. The pattern table keeps sample messages next to it, as for the agents.

### Run (`run_daily.py`)

- No `--agent` and no `--provider` → automatic mode: read the order. The argparse default for `--agent` (today
  `AUTOMATION_AGENT`) goes away; `--model` without `--agent`/`--provider` is an error. *(controller's call)* `--agent X` / `--provider P` → manual mode:
  one row, exactly as today minus the Devin last resort.
- For each row in order:
  - Skip it, with a log line, when it is not usable now: limited (every account limited for Codex/Claude/Devin,
    or its own mark for opencode/custom), Devin with no account, Claude with no account and no `.env` token.
  - Run it with the row's model (account fallback inside it for Codex/Claude/Devin, as today; the zero-account
    Codex limit rule stays). Success or a non-limit failure ends the run there.
  - Ended limited → log `Semua akun <provider> kena limit, pindah ke <next> (<model>)` (custom/opencode:
    `<provider> kena limit, pindah ke ...`), mark it, next row. Story dirs are cleared as on any retry (the
    shared attempts list).
- Every row limited or skipped → fail with `Semua provider kena limit; paling cepat reset HH:MM` (earliest reset
  across rows), or `Tidak ada provider yang bisa dipakai` when none had a reset time.
- Log header: `Agent: otomatis` plus `Urutan: codex (default) → claude (opus) → ...`; each row's attempt logs its
  agent, provider and model. The final failure names the provider that ran last.
- Custom-provider rows keep today's environment handling (drop the agent's own credentials, provider env).

### UI (`web_ui.py`)

- Generate form agent select: first option `Otomatis (ikut urutan)`, selected by default; the model select is
  hidden for it. Batch name `ui-otomatis-HHMMSS`. Picking an agent/provider works as today.
- The account hint under the form shows, in automatic mode, the provider that will run first.
- Settings: new box **Urutan provider** above Akun agent, replacing the `AUTOMATION_AGENT` select. Model select per
  row: `default` plus the agent's model list (`list_models`), or the custom provider's models.
- Endpoints: `POST /api/order/save {rows}`; the order with status comes in `/api/settings` and `/api/state`;
  `POST /api/order/clear-limit {provider}` for opencode/custom marks (agent accounts keep their own reset).

### Compatibility

`AUTOMATION_AGENT` stays readable (compose sets it) and only seeds the default order. README documents the order.

## Left to the builder

- Exact generic limit regexes and sample texts; how a custom provider's 429 shows up through `claude` and
  `opencode` (verify against real output when possible).
- Refactoring `run_with_last_resort` into the order loop and where the loop lives (`accounts.py` is fine).
- UI layout inside the existing settings style; Indonesian strings.
- Tests following the existing unittest suites, with fake CLIs.
