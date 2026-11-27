"""Agent backends: one per vendor CLI that agentbot can drive.

A backend wraps a vendor's own coding-agent CLI (logged in with the user's
subscription) as a subprocess. Everything above this layer (bot.py, render.py,
commands.py) talks to an AgentSession and never to a CLI directly.

Event contract: a backend calls on_event(event) with events in Claude Code's
stream-json shape, which is agentbot's internal format. Other backends
translate their CLI's output into it:

  {"type": "assistant", "message": {"model": str?, "content": [block, ...]}}
      blocks: {"type": "text", "text"}, {"type": "thinking", "thinking"},
              {"type": "tool_use", "id", "name", "input": dict}
  {"type": "user", "message": {"content": [
      {"type": "tool_result", "tool_use_id", "content": str | [{"type": "text", "text"}],
       "is_error": bool}]}}
  {"type": "result", "duration_ms": int?, "num_turns": int?, "total_cost_usd": float?,
   "usage": {"input_tokens", "output_tokens", "cache_read_input_tokens"?,
             "cache_creation_input_tokens"?, "context_tokens"?, "context_max_tokens"?}}
      exactly one per user turn, after its last assistant event
  {"type": "system", "subtype": "init", "session_id": str, "model": str?}

Tool names Claude Code uses (Bash, Read, Edit, …) get their own icons in
render.py; a backend may map its tool names onto them.

What differs per vendor, mechanism by mechanism: docs/backends.md.
"""


class AgentSession:
    """One live CLI process for one chat. Subclasses implement the process
    lifecycle; the capability methods default to "not supported" so commands
    can degrade instead of crashing."""

    backend = "?"          # registry key, stored per chat in bindings.backend
    label = "?"            # human name, e.g. "Claude Code"
    binary = "?"           # CLI binary name, for terminal resume hints
    permission_modes: list[str] = []
    supports_effort = False

    session_id: str
    cwd: str
    model: str | None
    permission_mode: str
    resolved_model: str | None = None
    last_activity: float = 0.0

    # lifecycle
    @property
    def alive(self) -> bool:
        raise NotImplementedError

    def wait_ready(self, timeout: float = 10.0) -> bool:
        """True once the process is up and can take a turn (resume worked)."""
        raise NotImplementedError

    def send_user(self, text: str):
        raise NotImplementedError

    def interrupt(self):
        raise NotImplementedError

    def terminate(self):
        raise NotImplementedError

    # capabilities: override where the CLI supports them
    def current_model(self) -> str | None:
        return self.resolved_model or self.model

    def model_catalog(self) -> list[dict]:
        """Entries {value (alias), resolvedModel (exact id), displayName, description}."""
        return []

    def set_model(self, model: str) -> tuple[bool, str]:
        """Switch model mid-session: (ok, error). Unsupported means the caller
        stores it for the next session start."""
        return False, "unsupported"

    def set_permission_mode(self, mode: str) -> tuple[bool, str]:
        return False, "unsupported"

    def context_usage(self) -> tuple[int, int] | None:
        """(tokens in context, context window) or None if unknown."""
        return None

    def slash_commands(self) -> list[str]:
        """The CLI's own slash commands, for /help."""
        return []

    @classmethod
    def resume_hint(cls, cwd: str, session_id: str) -> str:
        """Shell command that resumes a session in a terminal."""
        return f"cd {cwd} && {cls.binary}"

    @staticmethod
    def recent_sessions() -> list[tuple[str, str]]:
        """(session id, project) of recent sessions on disk, newest first."""
        return []


def get(name: str | None) -> type[AgentSession]:
    from .claude import ClaudeSession
    registry = {"claude": ClaudeSession}
    try:
        return registry[name or "claude"]
    except KeyError:
        raise ValueError(f"unknown backend: {name}") from None


DEFAULT = "claude"
