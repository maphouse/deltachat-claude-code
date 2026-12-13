# Backends: what each agentbot mechanism maps to per vendor

agentbot drives a vendor's own coding-agent CLI, logged in with the user's
subscription, and relays it over Delta Chat. The interface is
`agentbot/backends/__init__.py` (`AgentSession`); Claude's stream-json is the
internal event format and other backends translate into it.

Status: **Claude Code** is implemented (`backends/claude.py`). **Google** and
**OpenAI** (Codex CLI, own section below) are researched, not built. Google's target is **Antigravity CLI (`agy`)**, not
Gemini CLI: since 2026-06-18 Gemini CLI no longer serves personal accounts or
Google AI Pro/Ultra (it remains for Code Assist Standard/Enterprise, Vertex,
paid API keys). Researched 2026-11-27 against agy v1.5.16 docs; items marked
**verify** need a real run with a subscription.

## Process and protocol

| Mechanism | Claude Code | Antigravity CLI (`agy`) |
|---|---|---|
| Install | native installer, `~/.local/bin/claude` | `curl -fsSL https://antigravity.google/cli/install.sh \| bash` → `~/.local/bin/agy` (closed-source Go). Set `AGY_CLI_DISABLE_AUTO_UPDATE=true` |
| Subscription auth | `claude setup-token` → `CLAUDE_CODE_OAUTH_TOKEN` env | Google OAuth; over SSH it prints a URL, paste the code back (`agy acp --login` logs in and exits). Token in the OS keyring (Secret Service/D-Bus): headless Linux needs a keyring daemon + `export $(dbus-launch)`, else "secret keyring is locked". **verify** under systemd |
| Long-lived multi-turn process | `-p --input-format stream-json --output-format stream-json` | same flags **without `-p`**; stdin lines `{"event":"user","message":{"content":"…"}}`. Text blocks only; a `control_request` or `/slash` line ends the session |
| Output events | `system/init`, `assistant` (content blocks), `user` (tool_result), `result` | `init` (`conversation_id`, tools, permission_mode, model), `step_update` (`step_type` user_input/agent_response/tool/checkpoint, `state` ACTIVE/DONE, `text_delta`, `tool_info{name,parameters,output,error}`, `usage`), `result` (`status`, `response`, `num_turns`, `duration_seconds`, `usage`). Translate: buffer `text_delta`s per step into one text block on DONE; tool steps → `tool_use` + `tool_result` |
| Choose session id up front | `--session-id <uuid>` | **no**; read `init.conversation_id` and write it back to the binding |
| Resume | `--resume <uuid>` | `--conversation <uuid>` (`-r` since 1.5.16); `-c` = last in this workspace |
| Recent sessions on disk | `~/.claude/projects/**/*.jsonl` | `~/.gemini/antigravity-cli/cache/last_conversations.json` (last per workspace); `agy acp` can list sessions |
| Interrupt a turn | stdin `control_request: interrupt` | SIGINT → status INTERRUPTED; **verify** whether the process survives (if not: respawn with `--conversation`). `agy acp` has `session/cancel` |
| Hangs | none known | issue #318: `agy -p` hanging in non-TTY subprocesses; always pass `--print-timeout` |
| Alternative transport | Agent SDK | `agy acp` (JSON-RPC over stdio: new/load/list/cancel sessions) — likely the better long-term transport |

## Agentbot features

| agentbot | Claude Code | Antigravity CLI |
|---|---|---|
| Preamble + chat prompt (`--append-system-prompt`) | flag | **no flag**. Options: prepend to the first user message (works, but not re-sent after resume), or an `always_on` rule file in `.agents/rules/` (writes into the directory, which agentbot otherwise never does). **verify** `agy --help` for a hidden flag |
| `/model` | control `set_model` mid-session; catalog from `initialize` | `--model <slug>` at spawn only (respawn + resume to switch); `agy models` lists slugs. Pro: Gemini 4 Neon/Carbon/Argon/Hydrogen, Orchestrator, Claude Sonnet/Opus 5.5, GPT-OSS-120b (Argon, 3.8 Flash, GPT-OSS removed 2026-11-30) |
| `/effort` | `--effort` | `--effort low…max` |
| `/mode` | control `set_permission_mode`; bypassPermissions…plan | at spawn: `--dangerously-skip-permissions` (= bypass, init says `always-proceed`) or `--mode auto\|accept-edits\|plan`. Without either, approvals are silently denied |
| `/usage` context fill | control `get_context_usage` | `result.usage` per turn (cumulative); no context-window figure documented |
| `/usage` quota / rate limits | rate-limit text + `rate_limit_event` | `agy usage` command; quota hits reportedly HTTP 429 `RESOURCE_EXHAUSTED`, no reset time. **verify** what the result event says |
| `/continue-after-reset` | parses "resets 3pm (UTC)" | Pro quota refreshes every 5 h; no reset time in output, so this needs a fixed retry |
| `/help` CLI commands | `init.slash_commands` | slash commands end a stdin session; don't pass them through |
| `/stop` | interrupt | SIGINT (see above) |
| Attachments (images) | path in text; Claude reads the file | stdin takes text only; path-in-text and letting the agent read the file probably works. **verify** |
| `<send>`, `<revision>`, `<artifact>`, `/annotate`, `/listen`, voice | agentbot-side text parsing | same, works on any backend's text |
| Terminal resume hint | `claude --resume <id>` | `agy --conversation <id>` |

## Shared context

| | Claude Code | Antigravity CLI | Plan |
|---|---|---|---|
| Project instructions | `CLAUDE.md` (cwd and parents, `@path` imports); **also reads `AGENTS.md`** (built-in plugin, checked 2026-11-27 on 2.1.331) | `AGENTS.md`, `GEMINI.md`, `.agents/rules/*.md`; workspace + parents up to the repo root, not subfolders; `@[label](path)` imports; names fixed | make `AGENTS.md` the real file. Claude reads it as-is, so CLAUDE.md can go (or stay as a stub) |
| Global instructions | `~/.claude/CLAUDE.md` | `~/.gemini/AGENTS.md`, `~/.gemini/config/AGENTS.md` | symlink |
| Skills | `.claude/skills/<name>/SKILL.md`, `~/.claude/skills/` | open SKILL.md standard; `.agents/skills/` (+ parents), `~/.agents/skills/`, `~/.gemini/config/skills/` | one real folder, symlink the other (`.agents/skills → .claude/skills`); `/learn` writes to whichever is real |
| Memory | auto-memory `~/.claude/projects/<dir>/memory/` | none documented; agy's own `/learn` writes rules/skills | stays Claude-only; `/learn` already moves lessons into skills, which both read |
| MCP | `~/.claude.json`, `.mcp.json` | `~/.gemini/config/mcp_config.json`, `.agents/mcp_config.json` (`serverUrl` for remote) | per-tool config |
| Settings | `.claude/settings*.json` | `~/.gemini/antigravity-cli/settings.json` only (no project file) | — |

## To verify with a subscription, in order

1. Login over SSH and the keyring under systemd (no D-Bus session); is there a file fallback on Linux?
2. `agy --help`: a system-prompt flag? a way to set the conversation id?
3. stdin stream-json + `--conversation` resumes properly; does SIGINT end the turn or the process?
4. Does #318 (non-TTY hang) still happen on 1.5.16?
5. `agy models` slugs on the account; quota-exhausted output.
6. Skills and `always_on` rules apply in stream-json runs; does it read a file path given in the text?

Sources: antigravity.google/docs (getting-started, install, cli/headless,
cli/commands/resume, rules, skills, settings, models, plans, sandbox,
changelog), github.com/google-gemini/gemini-cli (README, discussion #27274),
github.com/google-antigravity/antigravity-cli issue #318.

## OpenAI: Codex CLI

Researched 2026-12-12 against Codex `rust-v0.177.3` (source) and
learn.chatgpt.com/docs; not yet run here. Separate section because its
transport (JSON-RPC) differs from the two stream-json CLIs above.

**Free plan:** the help centre says Codex is included on Free and Go (help
11369540); the pricing page ticks the CLI only for Plus+. The source has no
client-side Free block; Free has a weekly quota (issue #47586). **verify**.
**Image generation** (built-in `image_gen` tool, `gpt-image-2`, `$imagegen`
skill, result saved to disk) is disabled on Free, both in the docs and in the
source (`core/src/tools/spec_plan.rs`).

### Process and protocol

| Mechanism | Codex CLI |
|---|---|
| Install | `curl -fsSL https://chatgpt.com/codex/install.sh \| sh` → `~/.local/bin/codex` (Rust; also npm `@openai/codex`). `check_for_update_on_startup = false`. A Remote-Control app-server daemon can self-update unless `[features] daemon_updates = false` in `requirements.toml`; **verify** whether the plain installer starts it |
| Subscription auth | `codex login --device-auth` (beta; device-code login must be enabled in ChatGPT security settings). Fallbacks: copy `~/.codex/auth.json`, or forward port 1455. Stored in **`~/.codex/auth.json`** by default (`cli_auth_credentials_store = file`), so no keyring/D-Bus under systemd; tokens auto-refresh |
| Long-lived multi-turn process | **`codex app-server`**: JSON-RPC over stdio, one message per line. `initialize` → `initialized` → `thread/start` → `turn/start`; `turn/steer` adds input mid-turn. `codex exec --json` is one prompt per process. `codex proto` and `codex mcp-server` are removed. Still labelled "[experimental]" |
| Output events | `thread/started`, `turn/started`, `item/started`/`item/completed` (agentMessage, reasoning, commandExecution, fileChange, mcpToolCall, webSearch, imageGeneration, contextCompaction), `item/agentMessage/delta`, `thread/tokenUsage/updated`, `turn/completed` (completed/interrupted/failed), `error` (`codexErrorInfo`, e.g. `usageLimitExceeded`). Translate: `thread/start` response → `system/init`; agentMessage → assistant text block; commandExecution/fileChange/mcpToolCall → `tool_use` on started, `tool_result` on completed; `turn/completed` + usage → `result` |
| Choose session id up front | **no**; read `thread.id` from the `thread/start` response |
| Resume | `thread/resume {threadId}`; CLI `codex exec resume <id>` / `--last` |
| Recent sessions on disk | `~/.codex/sessions/…/rollout-<ts>-<uuid>.jsonl` + SQLite state DB (newer paginated format via `codex migrate-rollouts`, **verify**); `thread/list` |
| Interrupt a turn | `turn/interrupt {threadId, turnId}` → status `interrupted`, process survives |
| Approvals | server→client approval requests for commands/file changes; must be answered unless `approvalPolicy: "never"` |

### Agentbot features

| agentbot | Codex CLI |
|---|---|
| Preamble + chat prompt | `thread/start.developerInstructions` (`baseInstructions` replaces the built-in prompt); config `developer_instructions`. Config key `instructions` is reserved. **verify** it survives `thread/resume` |
| `/model` | `model` per `turn/start`, so mid-session switching works; catalog from `model/list`; CLI `-m` |
| `/effort` | `effort` per `turn/start` / `model_reasoning_effort`: low…max, ultra (model-dependent) |
| `/mode` | `approvalPolicy` (`on-request`\|`never`\|granular) + `sandbox` (`read-only`\|`workspace-write`\|`danger-full-access`). Bypass = `never` + `danger-full-access` (CLI `--dangerously-bypass-approvals-and-sandbox`). `--full-auto` removed. Plan is a "collaboration mode", **verify** how to select |
| `/usage` context fill | `thread/tokenUsage/updated`: total + last turn + **`modelContextWindow`** |
| `/usage` quota | `account/rateLimits/read` / `…/updated`: `usedPercent`, `windowDurationMins`, **`resetsAt`** (unix) per bucket |
| `/continue-after-reset` | use `resetsAt` directly, no text parsing |
| `/help` CLI commands | slash commands are TUI-only; app-server has methods instead (`skills/list`, compaction…). Don't pass `/` lines through |
| `/stop` | `turn/interrupt` |
| Attachments (images) | input item `{"type":"localImage","path":…}`; CLI `-i/--image` |
| `<send>` etc. | agentbot-side, works as-is; `imageGeneration` items carry a saved path → could auto-`<send>` |
| Terminal resume hint | `codex resume <id>` |

### Shared context

| | Codex CLI | Plan |
|---|---|---|
| Project instructions | `AGENTS.override.md` → `AGENTS.md` → `project_doc_fallback_filenames`, each dir from git root down to cwd, joined top-down, 32 KiB cap. No CLAUDE.md unless added as a fallback name | `AGENTS.md` as the shared file (same plan as agy) |
| Global instructions | `~/.codex/AGENTS.md` | symlink |
| Skills | SKILL.md standard; `.agents/skills` (cwd up to repo root), `~/.agents/skills`, `/etc/codex/skills`, built-ins; follows symlinks. `~/.codex/skills` **verify** | same `.agents/skills → .claude/skills` symlink serves agy and Codex |
| MCP | `[mcp_servers]` in `~/.codex/config.toml`; `codex mcp add` | per-tool config |
| Settings | `~/.codex/config.toml`; project `.codex/config.toml` only for trusted projects | — |

### To verify with a login, in order

1. Free account: does `codex login --device-auth` work, does app-server accept turns, what does `model/list` show, what does the quota say?
2. Device-code login over SSH; app-server under systemd with file credentials.
3. Does the standalone install start the self-updating daemon?
4. `developerInstructions` after `thread/resume`.
5. Thread usable after `turn/interrupt`.
6. `~/.codex/skills` still scanned?
7. What `error`/`turn/completed` contain when the quota runs out.
8. On Plus: `imageGeneration` items via app-server, with saved path.

Sources: learn.chatgpt.com/docs (pricing, auth, image-generation,
non-interactive-mode, app-server, config-reference, agents-md, build-skills,
codex/cli); help.openai.com 11369540, 9275245; github.com/openai/codex at
rust-v0.177.3, issue #47586.
