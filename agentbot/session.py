import logging
import threading
import time

from .backends import AgentSession

log = logging.getLogger("agentbot.session")


class SessionManager:
    def __init__(self, max_live: int = 3, idle_timeout_min: int = 30):
        self.max_live = max_live
        self.idle_timeout = idle_timeout_min * 60
        self._sessions: dict[int, AgentSession] = {}
        self._lock = threading.Lock()
        self._reaper = threading.Thread(target=self._reap_loop, daemon=True, name="reaper")
        self._reaper.start()

    def get(self, chat_id: int) -> AgentSession | None:
        with self._lock:
            s = self._sessions.get(chat_id)
            if s and s.alive:
                return s
            if s and not s.alive:
                del self._sessions[chat_id]
            return None

    def register(self, chat_id: int, session: AgentSession):
        with self._lock:
            self._evict_if_needed()
            old = self._sessions.get(chat_id)
            if old and old.alive:
                old.terminate()
            self._sessions[chat_id] = session

    def remove(self, chat_id: int):
        with self._lock:
            s = self._sessions.pop(chat_id, None)
            if s and s.alive:
                s.terminate()

    def _evict_if_needed(self):
        live = {cid: s for cid, s in self._sessions.items() if s.alive}
        if len(live) < self.max_live:
            return
        oldest_cid = min(live, key=lambda c: live[c].last_activity)
        log.info("evicting session for chat %s (max_live=%d)", oldest_cid, self.max_live)
        live[oldest_cid].terminate()
        del self._sessions[oldest_cid]

    def _reap_loop(self):
        while True:
            time.sleep(60)
            now = time.monotonic()
            with self._lock:
                to_reap = [
                    cid for cid, s in self._sessions.items()
                    if s.alive and (now - s.last_activity) > self.idle_timeout
                ]
                for cid in to_reap:
                    log.info("idle-reaping session for chat %s", cid)
                    self._sessions[cid].terminate()
                    del self._sessions[cid]

    def all_live(self) -> dict[int, AgentSession]:
        with self._lock:
            return {cid: s for cid, s in self._sessions.items() if s.alive}
