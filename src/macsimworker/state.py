from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator


DEFAULT_STATE = {
    "host_status": "idle",
    "sim_udid": None,
    "last_app_path": None,
    "last_build_log": None,
    "last_error": None,
    "last_error_at": None,
}


class StateStore:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = state_dir / "worker-state.json"
        self.lock_path = state_dir / "worker-state.lock"
        self.action_lock_path = state_dir / "worker-action.lock"

    def read(self) -> Dict[str, object]:
        if not self.state_path.exists():
            return dict(DEFAULT_STATE)
        payload = json.loads(self.state_path.read_text())
        state = dict(DEFAULT_STATE)
        state.update(payload)
        return state

    def write(self, state: Dict[str, object]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
        tmp.replace(self.state_path)

    @contextmanager
    def transaction(self) -> Iterator[Dict[str, object]]:
        with self.lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            state = self.read()
            yield state
            self.write(state)
            fcntl.flock(lock_file, fcntl.LOCK_UN)

    @contextmanager
    def action_lock(self) -> Iterator[None]:
        with self.action_lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            yield
            fcntl.flock(lock_file, fcntl.LOCK_UN)
