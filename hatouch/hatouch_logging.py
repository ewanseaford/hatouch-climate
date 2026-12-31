"""
HATouch Verbose Logger — v1.1
==============================

Shared verbose logging module for the HATouch coordinator and solar boost apps.

v1.1 — path resolution fix
--------------------------
v1.0 hardcoded the log directory to /addon_configs/a0d7b954_appdaemon/logs/hatouch
which is the path you see from outside via the SMB share. AppDaemon runs in a
container and that path doesn't exist from inside, so directory creation
silently failed after the first attempt. The dual-write to AppDaemon's main
log still worked (which is why you saw [VERBOSE] lines in the AppDaemon log),
but the dedicated daily file was never created.

v1.1 derives the log directory from the location of THIS module file. Since
hatouch_logging.py is deployed at /conf/apps/hatouch/hatouch_logging.py inside
the container (which is /addon_configs/a0d7b954_appdaemon/apps/hatouch/ from
outside), going up two levels lands us at /conf/logs/hatouch — visible
externally as /addon_configs/a0d7b954_appdaemon/logs/hatouch/ — exactly where
you expected it.

If the computed path can't be created or written, the logger tries a fallback
chain and logs the chosen path on first successful write, so you can see
where the file actually ended up.

Writes structured verbose log lines to a daily-rotated file when the
input_boolean.hatouch_verbose_logging toggle is ON. Fully silent when off.

Also dual-writes every verbose line to AppDaemon's main log with a [VERBOSE]
prefix, so the existing log workflow still works while the dedicated file
gives clean, grep-friendly history.

Retention: 7 daily files. Older files are purged automatically on rotation.

Category prefixes used throughout the codebase:
    COORD.ORCH       main orchestration cycle events
    COORD.DEMAND     per-zone demand decisions
    COORD.SETPOINT   effective setpoint calculation
    COORD.SERVICE    service calls sent to HA (climate, switch, input_*)
    COORD.DAMPER     damper actuation
    COORD.SPILL      spill / volume-enforcement decisions
    COORD.EXTERNAL   events received from BRC24Z4B9 / wall controller
    COORD.BAF        Big Ass Fan coordination
    COORD.TRANS      state transitions (mode, power, boost)
    COORD.SNAP       full multi-line sensor snapshots
    SOLAR.STATE      solar boost state-machine transitions
    SOLAR.BUDGET     power-budget decisions per check interval
    SOLAR.ZONE       solar boost zone inclusion/exclusion
    SOLAR.SERVICE    service calls sent by solar boost
    SOLAR.SNAP       full multi-line snapshots (activation/shutdown)
"""

from __future__ import annotations

import datetime
import os
import threading
from typing import Any, Optional


# --- Path resolution -------------------------------------------------------
# This module sits at <apps_root>/hatouch/hatouch_logging.py inside the
# AppDaemon container. Going up two levels gives us the AppDaemon root
# (typically /conf/ in-container, visible externally as
# /addon_configs/a0d7b954_appdaemon/). The default log dir is then
# <root>/logs/hatouch, which matches the external path the user expects.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_APPS_ROOT = os.path.normpath(os.path.join(_THIS_DIR, ".."))
_APPDAEMON_ROOT = os.path.normpath(os.path.join(_APPS_ROOT, ".."))

# Fallback chain — tried in order on init. First writable path wins.
_FALLBACK_LOG_DIRS = [
    os.path.join(_APPDAEMON_ROOT, "logs", "hatouch"),    # PRIMARY — computed relative to __file__
    "/conf/logs/hatouch",                                 # explicit container path
    "/addon_configs/a0d7b954_appdaemon/logs/hatouch",    # HA OS host view (unlikely to work from container)
    os.path.join(_THIS_DIR, "logs"),                      # last resort: alongside the code
]

DEFAULT_RETENTION_DAYS = 7
VERBOSE_TOGGLE_ENTITY = "input_boolean.hatouch_verbose_logging"


class VerboseLogger:
    """
    Verbose logger with daily-rotated file + dual-write to AppDaemon main log.

    Gated by input_boolean.hatouch_verbose_logging — when off, every call
    returns immediately with no work. When on, writes structured lines to
    the dedicated daily file AND to AppDaemon's main log.

    Thread-safe via an internal lock on all file writes.
    """

    def __init__(self, hass_app, app_name: str,
                 log_dir: Optional[str] = None,
                 retention_days: int = DEFAULT_RETENTION_DAYS):
        """
        Args:
            hass_app: The AppDaemon hass.Hass instance (for get_state and log).
            app_name: Short app identifier used as log-line prefix
                      (e.g. "COORD", "SOLAR").
            log_dir: Directory for log files. If None, the fallback chain is
                     used to find the first writable path.
            retention_days: Number of daily files to keep. Default 7.
        """
        self._app = hass_app
        self._name = app_name
        self._explicit_log_dir = log_dir  # None → use fallback chain
        self._log_dir: Optional[str] = None  # resolved on first use
        self._retention_days = retention_days

        self._file = None
        self._current_date: Optional[str] = None
        self._fallback_warned = False
        self._path_announced = False
        self._lock = threading.Lock()

        # Suppression state for silent_if_unchanged()
        self._last_values: dict = {}

        # Resolve a working log directory now so failures surface at startup
        self._resolve_log_dir()

    # ==================================================================
    # File management
    # ==================================================================

    def _resolve_log_dir(self) -> Optional[str]:
        """
        Find a writable log directory and cache it. Returns the resolved
        path or None if nothing in the chain works.
        """
        if self._log_dir is not None:
            return self._log_dir

        candidates = (
            [self._explicit_log_dir]
            if self._explicit_log_dir
            else list(_FALLBACK_LOG_DIRS)
        )

        for candidate in candidates:
            try:
                os.makedirs(candidate, exist_ok=True)
                # Probe-write to confirm the dir is actually writable
                probe_path = os.path.join(candidate, ".probe")
                with open(probe_path, "w") as f:
                    f.write("probe")
                try:
                    os.remove(probe_path)
                except OSError:
                    pass
                self._log_dir = candidate
                return candidate
            except OSError:
                continue

        # Nothing worked — log once and give up on file logging
        if not self._fallback_warned:
            tried = ", ".join(candidates)
            self._app.log(
                f"[VERBOSE] Cannot find writable log dir. Tried: {tried}. "
                f"Dedicated file logging disabled; main log still receives "
                f"verbose output.",
                level="WARNING"
            )
            self._fallback_warned = True
        return None

    def _get_filename(self) -> Optional[str]:
        """Return today's log filename, or None if no log dir resolved."""
        if self._log_dir is None:
            return None
        today = datetime.datetime.now().strftime("%Y%m%d")
        return os.path.join(self._log_dir, f"hatouch_verbose_{today}.log")

    def _ensure_file(self) -> bool:
        """
        Open or rotate the log file as needed. Returns True if the file is
        ready for writing.
        """
        if self._log_dir is None:
            self._resolve_log_dir()
            if self._log_dir is None:
                return False

        today = datetime.datetime.now().strftime("%Y%m%d")

        # Same day, file still open — reuse it
        if self._file is not None and self._current_date == today:
            return True

        # Close old handle if day has changed
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

        filename = self._get_filename()
        if filename is None:
            return False

        try:
            self._file = open(filename, "a", encoding="utf-8")
            self._current_date = today
            self._purge_old_files()
            # Announce the path on first successful open so the user can find it
            if not self._path_announced:
                self._app.log(
                    f"[VERBOSE] Dedicated log file: {filename}"
                )
                self._path_announced = True
            return True
        except OSError as e:
            self._app.log(
                f"[VERBOSE] Cannot open log file {filename}: {e}",
                level="WARNING"
            )
            return False

    def _purge_old_files(self):
        """Delete log files older than retention_days."""
        if self._log_dir is None:
            return
        try:
            cutoff_date = datetime.datetime.now() - datetime.timedelta(
                days=self._retention_days
            )
            cutoff_str = cutoff_date.strftime("%Y%m%d")

            for fn in os.listdir(self._log_dir):
                if not fn.startswith("hatouch_verbose_"):
                    continue
                if not fn.endswith(".log"):
                    continue
                date_part = fn[len("hatouch_verbose_"):-len(".log")]
                if len(date_part) != 8 or not date_part.isdigit():
                    continue
                if date_part < cutoff_str:
                    try:
                        os.remove(os.path.join(self._log_dir, fn))
                    except OSError:
                        pass
        except OSError:
            pass  # Non-critical — best-effort only

    # ==================================================================
    # Enabled check
    # ==================================================================

    def enabled(self) -> bool:
        """True if input_boolean.hatouch_verbose_logging is 'on'."""
        try:
            return self._app.get_state(VERBOSE_TOGGLE_ENTITY) == "on"
        except Exception:
            return False

    # ==================================================================
    # Write primitives
    # ==================================================================

    def _ts(self) -> str:
        """Timestamp to millisecond precision."""
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _write(self, line: str):
        """Write a line to both the dedicated file and the AppDaemon log."""
        with self._lock:
            # Dual-write 1: AppDaemon main log
            self._app.log(f"[VERBOSE] {line}")

            # Dual-write 2: dedicated file (best effort)
            if not self._ensure_file():
                return
            try:
                self._file.write(line + "\n")
                self._file.flush()
            except OSError as e:
                self._app.log(
                    f"[VERBOSE] File write error: {e}",
                    level="WARNING"
                )

    # ==================================================================
    # Public API — single-line events
    # ==================================================================

    def event(self, category: str, message: str, **context):
        """
        Log a single-line categorised event.

        Args:
            category: Short category tag (e.g. "ORCH", "DEMAND", "SERVICE").
            message: Human-readable main message.
            **context: Key-value pairs appended as "key=value" at end of line.
        """
        if not self.enabled():
            return

        tag = f"{self._name}.{category}".ljust(18)
        ctx = "  ".join(f"{k}={v}" for k, v in context.items()) if context else ""
        line = f"{self._ts()}  {tag}  {message}"
        if ctx:
            line = f"{line}  |  {ctx}"
        self._write(line)

    def transition(self, category: str, from_state: str, to_state: str,
                   reason: str = "", **context):
        """
        Log a state transition.

        Args:
            category: Short category tag (e.g. "STATE", "POWER", "MODE").
            from_state: Previous state.
            to_state: New state.
            reason: Why the transition happened (optional but recommended).
            **context: Additional context as key=value pairs.
        """
        if not self.enabled():
            return

        tag = f"{self._name}.{category}".ljust(18)
        ctx = "  ".join(f"{k}={v}" for k, v in context.items()) if context else ""
        msg = f"{from_state} → {to_state}"
        if reason:
            msg = f"{msg}  ({reason})"
        line = f"{self._ts()}  {tag}  {msg}"
        if ctx:
            line = f"{line}  |  {ctx}"
        self._write(line)

    def raw(self, message: str):
        """
        Log a raw verbose message (drop-in replacement for existing _vlog calls).
        Category defaults to 'MSG'.
        """
        if not self.enabled():
            return
        tag = f"{self._name}.MSG".ljust(18)
        self._write(f"{self._ts()}  {tag}  {message}")

    # ==================================================================
    # Public API — multi-line snapshots
    # ==================================================================

    def snapshot(self, trigger: str, sections: dict):
        """
        Log a full multi-line snapshot block.

        Args:
            trigger: What triggered the snapshot (e.g. "mode_change",
                     "boost_activation", "heartbeat").
            sections: Dict of section_name → content.
                      Content types supported:
                        - dict  : rendered as space-separated key=value
                        - list  : rendered as one indented line per item
                        - str   : rendered as a single value
        """
        if not self.enabled():
            return

        ts = self._ts()
        tag = f"{self._name}.SNAP".ljust(18)

        lines = [f"{ts}  {tag}  === SNAPSHOT trigger={trigger} ==="]

        for name, content in sections.items():
            if isinstance(content, dict):
                kv = "  ".join(f"{k}={v}" for k, v in content.items())
                lines.append(f"  {name:<10} {kv}")
            elif isinstance(content, list):
                lines.append(f"  {name}")
                for item in content:
                    lines.append(f"    {item}")
            else:
                lines.append(f"  {name:<10} {content}")

        lines.append(f"  === END SNAPSHOT ===")

        self._write("\n".join(lines))

    # ==================================================================
    # Public API — suppression helpers
    # ==================================================================

    def silent_if_unchanged(self, key: str, value: Any) -> bool:
        """
        Returns True if the value is UNCHANGED since last call with same key,
        indicating the caller should suppress the log line.

        Example:
            if self.vlog.silent_if_unchanged("orch_demand_mode",
                                              (mode, tuple(demands.items()))):
                return  # nothing changed, skip logging
            self.vlog.event("ORCH", "cycle", mode=mode, demands=demands)

        Args:
            key: A unique identifier for what's being tracked.
            value: Any hashable/comparable value representing the current state.

        Returns:
            True if value equals the previously-stored value for this key
            (i.e. caller should stay silent). False if value differs or
            is being tracked for the first time.
        """
        last = self._last_values.get(key)
        if last == value:
            return True
        self._last_values[key] = value
        return False

    def reset_suppression(self, key: Optional[str] = None):
        """
        Clear suppression state. If key given, clear just that key.
        If None, clear all. Useful on state transitions where you want
        the next log line to fire regardless of suppression.
        """
        if key is None:
            self._last_values.clear()
        else:
            self._last_values.pop(key, None)

    # ==================================================================
    # Cleanup
    # ==================================================================

    def close(self):
        """Close the dedicated file handle. Safe to call multiple times."""
        with self._lock:
            if self._file is not None:
                try:
                    self._file.close()
                except OSError:
                    pass
                self._file = None
