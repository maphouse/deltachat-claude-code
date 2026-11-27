# Backends: what each agentbot mechanism maps to per vendor

agentbot drives a vendor's own coding-agent CLI, logged in with the user's
subscription, and relays it over Delta Chat. The interface is
`agentbot/backends/__init__.py` (`AgentSession`); Claude's stream-json is the
internal event format and other backends translate into it.

Status: **Claude Code** is implemented (`backends/claude.py`). **Google** is
researched, not built. Google's target is **Antigravity CLI (`agy`)**, not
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
| `<send>`, `<revision>`, `/annotate`, `/listen`, voice | agentbot-side text parsing | same, works on any backend's text |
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
