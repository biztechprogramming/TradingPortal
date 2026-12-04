"""Which accounts may hold only mutual funds (PCRA retirement accounts).

Kept in the state directory and changed from the dashboard. An account
listed here never takes a QQQ/PSQ order; it trades the fund pair through
the FUND buttons instead.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

FILENAME = "fund_accounts.json"


class FundAccountStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / FILENAME
        self._lock = threading.Lock()
        self._names: set[str] = self._load()

    def _load(self) -> set[str]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return set()
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"cannot read {self.path}: {exc}") from exc
        names = data.get("accounts", []) if isinstance(data, dict) else []
        return {str(n) for n in names if isinstance(n, str) and n}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"accounts": sorted(self._names)}, indent=2) + "\n")
        os.replace(tmp, self.path)

    def names(self) -> set[str]:
        with self._lock:
            return set(self._names)

    def is_fund_only(self, name: str) -> bool:
        with self._lock:
            return name in self._names

    def set(self, name: str, fund_only: bool) -> bool:
        """Mark or unmark one account. Returns the new value."""
        with self._lock:
            if fund_only:
                self._names.add(name)
            else:
                self._names.discard(name)
            self._save()
            return fund_only
