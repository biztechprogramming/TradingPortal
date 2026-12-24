"""Deposits and withdrawals, kept apart from the account values.

An account value we read ourselves says nothing about *why* it changed, so a
deposit would look like profit. Brokers that list their transactions tell us
when money crossed the account boundary; those amounts are kept here and laid
over the value series before any return is worked out.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Iterable

from .models import Transaction
from .performance import MIN_FUNDED, NavPoint

FILENAME = "account_flows.json"


def daily_flows(transactions: Iterable[Transaction]) -> dict[str, float]:
    """Net external money per day. Internal sweeps cancel out to nothing."""
    totals: dict[str, float] = {}
    for txn in transactions:
        if txn.external_flow:
            totals[txn.date] = totals.get(txn.date, 0.0) + txn.external_flow
    return {day: round(v, 2) for day, v in sorted(totals.items()) if abs(v) >= 0.01}


def apply_flows(series: list[NavPoint], flows: dict[str, float]) -> list[NavPoint]:
    """The series with each flow on the first point that includes it."""
    points = [replace(p, external_flow=0.0) for p in series]
    index = 0
    for day in sorted(flows):
        while index < len(points) and points[index].date < day:
            index += 1
        if index == len(points):
            break
        # Money that came before the first value is already part of it.
        if index > 0 or points[0].date == day:
            points[index] = replace(
                points[index],
                external_flow=points[index].external_flow + flows[day])
    return points


def from_first_funded(series: list[NavPoint]) -> list[NavPoint]:
    """Drop the empty days before an account held anything."""
    for index, point in enumerate(series):
        if point.nav >= MIN_FUNDED:
            return series[index:]
    return []


class FlowStore:
    """Known flows per account. ``None`` means the broker cannot tell us."""

    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / FILENAME
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, float]]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, account: str) -> dict[str, float] | None:
        with self._lock:
            return self._load().get(account)

    def update(self, account: str, flows: dict[str, float], since: date) -> bool:
        """Replace what is known from ``since`` on; older flows are kept,
        because the broker stops listing them. True when anything changed."""
        with self._lock:
            data = self._load()
            before = data.get(account)
            kept = {d: v for d, v in (before or {}).items() if d < since.isoformat()}
            after = dict(sorted({**kept, **flows}.items()))
            if after == before:
                return False
            data[account] = after
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, self.path)
            return True
