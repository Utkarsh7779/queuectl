"""Runtime configuration.

Every tunable lives here with exactly one default. Overrides are persisted in
the `config` table of the SQLite database and are read at use-time, so
`queuectl config set backoff-base 3` affects already-running workers without a
restart. Nothing in the codebase hardcodes a retry count or backoff base.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict


def _positive_float(name: str) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        value = float(raw)
        if value <= 0:
            raise ValueError(f"{name} must be greater than 0")
        return value

    return parse


def _non_negative_float(name: str) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        value = float(raw)
        if value < 0:
            raise ValueError(f"{name} must be 0 or greater")
        return value

    return parse


def _non_negative_int(name: str) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        value = int(raw)
        if value < 0:
            raise ValueError(f"{name} must be 0 or greater")
        return value

    return parse


def _positive_int(name: str) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        value = int(raw)
        if value <= 0:
            raise ValueError(f"{name} must be greater than 0")
        return value

    return parse


@dataclass(frozen=True)
class Setting:
    key: str
    default: Any
    parse: Callable[[str], Any]
    description: str


SETTINGS: Dict[str, Setting] = {
    s.key: s
    for s in [
        Setting(
            "max-retries",
            3,
            _non_negative_int("max-retries"),
            "Retries allowed after the first attempt before a job is moved to the DLQ.",
        ),
        Setting(
            "backoff-base",
            2.0,
            _positive_float("backoff-base"),
            "Exponential backoff base. Delay = base ^ attempts seconds.",
        ),
        Setting(
            "max-backoff",
            3600.0,
            _positive_float("max-backoff"),
            "Upper bound (seconds) on any computed backoff delay.",
        ),
        Setting(
            "job-timeout",
            0,
            _non_negative_int("job-timeout"),
            "Seconds before a running command is killed. 0 disables the timeout.",
        ),
        Setting(
            "poll-interval",
            0.5,
            _positive_float("poll-interval"),
            "Seconds a worker sleeps when it finds no runnable job.",
        ),
        Setting(
            "lease-seconds",
            60.0,
            _positive_float("lease-seconds"),
            "Lease granted on claim. A crashed worker's job is recovered after this.",
        ),
        Setting(
            "heartbeat-interval",
            5.0,
            _positive_float("heartbeat-interval"),
            "Seconds between worker heartbeats and lease renewals.",
        ),
        Setting(
            "max-output-bytes",
            8192,
            _non_negative_int("max-output-bytes"),
            "Per-stream cap on stdout/stderr captured per job. 0 means unlimited.",
        ),
        Setting(
            "shutdown-grace",
            30,
            _positive_int("shutdown-grace"),
            "Seconds `worker stop` waits for a worker to finish its current job.",
        ),
    ]
}


class Config:
    """Typed view over the `config` table, backed by SETTINGS defaults."""

    def __init__(self, store):
        self._store = store

    def get(self, key: str) -> Any:
        setting = require_setting(key)
        raw = self._store.get_config_value(key)
        if raw is None:
            return setting.default
        try:
            return setting.parse(raw)
        except ValueError:
            # A corrupted row should never take down a worker.
            return setting.default

    def set(self, key: str, raw_value: str) -> Any:
        setting = require_setting(key)
        value = setting.parse(str(raw_value))
        self._store.set_config_value(key, str(value))
        return value

    def unset(self, key: str) -> None:
        require_setting(key)
        self._store.delete_config_value(key)

    def all(self) -> Dict[str, Dict[str, Any]]:
        overrides = self._store.all_config_values()
        result: Dict[str, Dict[str, Any]] = {}
        for key, setting in SETTINGS.items():
            result[key] = {
                "value": self.get(key),
                "default": setting.default,
                "source": "config" if key in overrides else "default",
                "description": setting.description,
            }
        return result


class UnknownSettingError(KeyError):
    """See JobNotFoundError: KeyError semantics without repr-quoted messages."""

    def __str__(self) -> str:
        return self.args[0] if self.args else ""


def require_setting(key: str) -> Setting:
    if key not in SETTINGS:
        known = ", ".join(sorted(SETTINGS))
        raise UnknownSettingError(f"unknown setting '{key}'. Known settings: {known}")
    return SETTINGS[key]
