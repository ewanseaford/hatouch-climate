"""
HATouch Solar Boost — v1.2
============================
Functional Design Reference: HATouch Solar Boost Spec v1.0

Maximises excess solar production by activating the Daikin ducted AC
when solar generation is surplus to household and battery needs.

Architecture:
  - Standalone AppDaemon app. Never directly actuates dampers.
  - Communicates zone intent to HATouchCoordinator via HA state entity.
  - Coordinator remains sole damper actuator and spill logic enforcer.
  - Writes only to climate.faikinair (same entity as coordinator).

State machine: INACTIVE → STARTING → MONITORING ↔ HOLDING → SHUTDOWN → INACTIVE

v1.2 changes:
  - Battery power check now uses rolling average instead of point-in-time
    sample. Enphase IQ batteries exhibit regulation spikes of ±2.5kW lasting
    a few seconds during normal surplus operation; an instantaneous read
    inside _within_power_budget was tripping false overruns and forcing
    the state machine into HOLDING (and ultimately SHUTDOWN on sustained
    overrun) even while the house was genuinely on solar surplus.
    Battery samples now feed the same rolling deque pattern as consumption
    samples and share sb_rolling_window_s (default 600s).
  - Added rolling_avg_battery_kw to the published state attributes for
    parity with rolling_avg_kw.

v1.1 changes:
  - Removed master mode 'off' activation block — solar boost is orthogonal
    to master mode (boost vs comfort are independent controls)
  - Removed raw production threshold check — incompatible with Amber Electric
    curtailment which throttles production to match demand, making surplus
    invisible to a raw production sensor. Power budget (rolling avg grid
    import/export) is the correct and sufficient signal.
  - Removed max_temp_delta activation check — redundant given dynamic
    setpoint strategy already prevents compressor hard-start regardless
    of zone delta.
"""

from __future__ import annotations

import appdaemon.plugins.hass.hassapi as hass
import datetime
import collections
import os
import sys
from typing import Optional

_this_dir = os.path.dirname(os.path.abspath(__file__))
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)

from hatouch_config import (
    HATouchConfig,
    SOLAR_BOOST_INACTIVE, SOLAR_BOOST_STARTING,
    SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING, SOLAR_BOOST_SHUTDOWN,
)

# Zones manually closed by user during this boost session — never re-opened
_MANUAL_CLOSE_SENTINEL = "__manual__"


class SolarBoostApp(hass.Hass):
    """
    Solar Boost AppDaemon app.
    Activates AC on excess solar. Dynamic setpoint steps toward floor
    only as fast as the rolling power average confirms solar can support the load.
    """

    def initialize(self):
        self.log("SolarBoost v1.2 — initialising")

        self.cfg = HATouchConfig()

        # --- State ---
        self._state: str = SOLAR_BOOST_INACTIVE
        self._current_setpoint: Optional[float] = None
        self._floor_setpoint: Optional[float] = None
        self._boost_mode: Optional[str] = None          # "cooling" or "heating"

        # Zone snapshot: zone_key → True/False (state at activation)
        self._zone_snapshot: dict[str, bool] = {}
        # Zones excluded this session: zone_key → reason string
        self._excluded_zones: dict[str, str] = {}

        # Rolling power average: deque of (timestamp, value_kw)
        self._power_samples: collections.deque = collections.deque()

        # Rolling battery power average: deque of (timestamp, value_kw)
        # Shares sb_rolling_window_s with consumption samples.
        self._battery_samples: collections.deque = collections.deque()

        # Overrun tracking
        self._overrun_count: int = 0

        # Lockout / back-off
        self._locked_until: Optional[datetime.datetime] = None
        # Recent manual-off timestamps for back-off detection
        self._manual_off_times: collections.deque = collections.deque()

        # Check interval timer handle
        self._check_handle = None

        # Verbose
        self._verbose: bool = False

        # --- Subscribe to power sensor for rolling average ---
        self.listen_state(
            self._on_power_update,
            self.cfg.sb_net_consumption_sensor
        )

        # --- Subscribe to battery sensor for rolling average ---
        self.listen_state(
            self._on_battery_update,
            self.cfg.sb_battery_power_sensor
        )

        # --- Subscribe to user/system overrides ---
        self.listen_state(self._on_master_mode_change, HATouchConfig.MASTER_MODE)
        self.listen_state(self._on_boost_toggle, HATouchConfig.SOLAR_BOOST_ENABLED)
        self.listen_state(self._on_climate_change, self.cfg.system_climate)
        self.listen_state(self._on_verbose_change, HATouchConfig.VERBOSE_TOGGLE)

        # Subscribe to zone enabled state for each zone (manual close detection)
        for zk in self.cfg.zone_keys():
            self.listen_state(
                self._on_zone_enabled_change,
                HATouchConfig.zone_enabled_entity(zk),
                zone_key=zk
            )

        # --- Subscribe to window sensors ---
        for zk in self.cfg.zone_keys():
            ws = self.cfg.zone_window_sensor(zk)
            if ws:
                self.listen_state(
                    self._on_window_sensor_change,
                    ws,
                    zone_key=zk
                )

        # --- Startup evaluation ---
        self._set_state(SOLAR_BOOST_INACTIVE)
        self.run_every(self._eval_activation, "now+30", 60)

        self.log("SolarBoost initialised — monitoring for activation conditions")

    # ==================================================================
    # State publishing
    # ==================================================================

    def _set_state(self, new_state: str, reason: str = ""):
        self._state = new_state
        attrs = {
            "current_setpoint": self._current_setpoint,
            "floor_setpoint": self._floor_setpoint,
            "boost_mode": self._boost_mode,
            "rolling_avg_kw": round(self._rolling_avg_kw(), 3),
            "rolling_avg_battery_kw": round(self._rolling_avg_battery_kw(), 3),
            "overrun_count": self._overrun_count,
            "excluded_zones": list(self._excluded_zones.keys()),
            "reason": reason,
            "last_updated": datetime.datetime.now().isoformat(),
        }
        self.set_state(HATouchConfig.SOLAR_BOOST_STATE, state=new_state, attributes=attrs)
        self._pub_setpoint()
        self._pub_avg_power()
        if new_state != SOLAR_BOOST_INACTIVE or reason:
            self._slog(f"State → {new_state}" + (f" ({reason})" if reason else ""))

    def _pub_setpoint(self):
        self.set_state(
            HATouchConfig.SOLAR_BOOST_SETPOINT,
            state=str(self._current_setpoint) if self._current_setpoint is not None else "none",
            attributes={"unit_of_measurement": "°C", "friendly_name": "Solar Boost Setpoint"}
        )

    def _pub_avg_power(self):
        avg = round(self._rolling_avg_kw(), 3)
        self.set_state(
            HATouchConfig.SOLAR_BOOST_AVG_POWER,
            state=str(avg),
            attributes={"unit_of_measurement": "kW", "friendly_name": "Solar Boost Avg Net Power"}
        )

    # ==================================================================
    # Logging helpers
    # ==================================================================

    def _slog(self, msg: str):
        self.log(f"[SOLAR_BOOST] {msg}")

    def _vlog(self, msg: str):
        if self._verbose:
            self.log(f"[SOLAR_BOOST][VERBOSE] {msg}")

    def _notify(self, msg: str):
        self.call_service(
            "persistent_notification/create",
            title="HATouch Solar Boost",
            message=msg,
            notification_id="hatouch_solar_boost"
        )

    # ==================================================================
    # Rolling power average
    # ==================================================================

    def _on_power_update(self, entity, attribute, old, new, kwargs):
        """Append new net consumption reading to rolling sample buffer."""
        try:
            val = float(new)
        except (TypeError, ValueError):
            return
        now = datetime.datetime.now()
        self._power_samples.append((now, val))
        # Prune samples older than rolling window
        cutoff = now - datetime.timedelta(seconds=self.cfg.sb_rolling_window_s)
        while self._power_samples and self._power_samples[0][0] < cutoff:
            self._power_samples.popleft()
        self._pub_avg_power()

    def _rolling_avg_kw(self) -> float:
        """Return rolling average net consumption in kW. 0.0 if no samples."""
        if not self._power_samples:
            return 0.0
        return sum(v for _, v in self._power_samples) / len(self._power_samples)

    def _on_battery_update(self, entity, attribute, old, new, kwargs):
        """Append new battery power reading to rolling sample buffer.

        Mirrors _on_power_update. Smooths Enphase IQ regulation spikes
        (±2.5kW transients) so they don't trip false overruns in
        _within_power_budget. Shares sb_rolling_window_s with consumption.
        """
        try:
            val = float(new)
        except (TypeError, ValueError):
            return
        now = datetime.datetime.now()
        self._battery_samples.append((now, val))
        # Prune samples older than rolling window
        cutoff = now - datetime.timedelta(seconds=self.cfg.sb_rolling_window_s)
        while self._battery_samples and self._battery_samples[0][0] < cutoff:
            self._battery_samples.popleft()

    def _rolling_avg_battery_kw(self) -> float:
        """Return rolling average battery power in kW. 0.0 if no samples.

        Sign convention on this system: positive = discharging, negative = charging.
        """
        if not self._battery_samples:
            return 0.0
        return sum(v for _, v in self._battery_samples) / len(self._battery_samples)

    def _within_power_budget(self) -> bool:
        """
        True if BOTH conditions are met:
        1. Rolling average net consumption <= threshold
        2. Rolling average battery power <= discharge threshold
           (positive kW = discharging per sign convention)

        v1.2: battery now uses rolling average (was point-in-time get_state).
        Enphase IQ regulation spikes of ±2.5kW lasting a few seconds were
        producing false overruns on the instantaneous read. Rolling window
        is shared with consumption (sb_rolling_window_s, default 600s) so
        a multi-second spike contributes negligibly to the average.

        If the rolling buffer is empty (e.g. boost just started and no
        sensor updates have arrived yet), fall back to a single point-in-time
        read so we don't blindly assume battery_ok=True.
        """
        avg_w = self._rolling_avg_kw() * 1000
        threshold = self.cfg.sb_net_consumption_threshold_w

        # Check net consumption
        consumption_ok = avg_w <= threshold

        # Check battery not discharging — positive = discharging on this system
        battery_ok = True
        try:
            discharge_threshold = self.cfg.sb_battery_discharging_threshold_kw
            if self._battery_samples:
                batt_kw = self._rolling_avg_battery_kw()
                source = "avg"
            else:
                batt_kw = float(self.get_state(self.cfg.sb_battery_power_sensor))
                source = "instant"
            battery_ok = batt_kw <= discharge_threshold
            self._vlog(
                f"Power budget: consumption={avg_w:.0f}W/{threshold}W "
                f"battery={batt_kw:.2f}kW ({source}, "
                f"discharge_threshold={discharge_threshold}kW) "
                f"consumption_ok={consumption_ok} battery_ok={battery_ok}"
            )
        except (TypeError, ValueError):
            self._vlog("Power budget: battery sensor unavailable — using consumption check only")

        return consumption_ok and battery_ok

    # ==================================================================
    # Activation condition checks
    # ==================================================================

    def _conditions_met(self) -> bool:
        """Return True only if ALL activation conditions are satisfied."""
        cfg = self.cfg

        # Feature enabled
        if self.get_state(HATouchConfig.SOLAR_BOOST_ENABLED) != "on":
            self._vlog("Condition fail: feature disabled")
            return False

        # Time window
        now_hour = datetime.datetime.now().hour
        if not (cfg.sb_time_window_start <= now_hour < cfg.sb_time_window_end):
            self._vlog(f"Condition fail: outside time window ({now_hour}h)")
            return False

        # Battery SoC
        try:
            soc = float(self.get_state(cfg.sb_battery_soc_sensor))
        except (TypeError, ValueError):
            self._vlog("Condition fail: battery SoC unavailable")
            return False
        if soc < cfg.sb_battery_soc_threshold:
            self._vlog(f"Condition fail: battery SoC {soc:.1f}% < {cfg.sb_battery_soc_threshold}%")
            return False

        # Net consumption within budget (solar covering house load)
        if not self._within_power_budget():
            self._vlog("Condition fail: net consumption over budget")
            return False

        # AC not already running (solar boost is a supplement, not a parallel controller)
        climate_state = self.get_state(cfg.system_climate)
        if climate_state not in ("off", "unavailable", "unknown", None):
            self._vlog(f"Condition fail: AC already running ({climate_state})")
            return False

        return True

    def _delta_within_limit(self) -> bool:
        """Return True if all enabled zones are within max_temp_delta of their setpoint."""
        for zk in self.cfg.zone_keys():
            if self.get_state(HATouchConfig.zone_enabled_entity(zk)) != "on":
                continue
            try:
                temp = float(self.get_state(HATouchConfig.zone_temp_entity(zk)))
                target = float(self.get_state(HATouchConfig.zone_target_entity(zk)))
            except (TypeError, ValueError):
                continue
            delta = abs(temp - target)
            if delta > self.cfg.sb_max_temp_delta:
                self._vlog(f"Zone {zk}: delta {delta:.1f}°C > max {self.cfg.sb_max_temp_delta}°C")
                return False
        return True

    # ==================================================================
    # Activation evaluation (runs every 60s regardless of state)
    # ==================================================================

    def _eval_activation(self, kwargs):
        """Periodic check: activate if conditions met and not locked out."""
        self._update_verbose()

        if self._state != SOLAR_BOOST_INACTIVE:
            return

        # Lockout check
        if self._locked_until and datetime.datetime.now() < self._locked_until:
            remaining = (self._locked_until - datetime.datetime.now()).seconds
            self._vlog(f"Locked out — {remaining}s remaining")
            return

        if self._conditions_met():
            self._activate()

    def _update_verbose(self):
        self._verbose = self.get_state(HATouchConfig.VERBOSE_TOGGLE) == "on"

    # ==================================================================
    # Activation
    # ==================================================================

    def _activate(self):
        """Transition INACTIVE → STARTING → MONITORING."""
        self._slog("Activation conditions met — starting solar boost")
        self._set_state(SOLAR_BOOST_STARTING)

        # Snapshot current zone states
        self._zone_snapshot = {}
        for zk in self.cfg.zone_keys():
            self._zone_snapshot[zk] = (
                self.get_state(HATouchConfig.zone_enabled_entity(zk)) == "on"
            )

        # Clear per-session exclusion tracking (window/manual)
        self._excluded_zones = {}

        # Resolve boost mode from master mode
        master = (self.get_state(HATouchConfig.MASTER_MODE) or "auto").lower()
        if master in ("cooling", "cool"):
            self._boost_mode = "cooling"
        elif master in ("heating", "heat"):
            self._boost_mode = "heating"
        else:
            # Auto: determine from zone temperatures vs targets
            self._boost_mode = self._resolve_boost_mode()

        # Calculate initial setpoint (small delta from current temperature)
        self._floor_setpoint = self._calc_floor_setpoint()
        self._current_setpoint = self._calc_initial_setpoint()

        if self._current_setpoint is None or self._floor_setpoint is None:
            self._slog("Cannot determine setpoint — aborting activation")
            self._set_state(SOLAR_BOOST_INACTIVE, "setpoint unavailable")
            return

        self._slog(
            f"Boost mode={self._boost_mode}, "
            f"initial setpoint={self._current_setpoint}°C, "
            f"floor={self._floor_setpoint}°C"
        )

        # Open eligible zones
        self._apply_zone_intent()

        # Set climate entity
        self._apply_setpoint()

        # Reset overrun counter
        self._overrun_count = 0

        # Start check interval
        if self._check_handle:
            self.cancel_timer(self._check_handle)
        self._check_handle = self.run_every(
            self._check_interval, "now+" + str(self.cfg.sb_check_interval_s),
            self.cfg.sb_check_interval_s
        )

        self._set_state(SOLAR_BOOST_MONITORING)
        self._notify(
            f"Solar Boost activated — stepping from {self._current_setpoint}°C "
            f"to {self._floor_setpoint}°C"
        )

    def _resolve_boost_mode(self) -> str:
        """Determine cooling vs heating from zone temperature survey."""
        cool_need = 0.0
        heat_need = 0.0
        for zk in self.cfg.zone_keys():
            if self.get_state(HATouchConfig.zone_enabled_entity(zk)) != "on":
                continue
            try:
                temp = float(self.get_state(HATouchConfig.zone_temp_entity(zk)))
                target = float(self.get_state(HATouchConfig.zone_target_entity(zk)))
            except (TypeError, ValueError):
                continue
            dev = temp - target
            if dev > 0:
                cool_need += dev
            else:
                heat_need += abs(dev)
        return "cooling" if cool_need >= heat_need else "heating"

    def _calc_floor_setpoint(self) -> Optional[float]:
        """Floor = most demanding zone target (min for cooling, max for heating)."""
        targets = []
        for zk in self.cfg.zone_keys():
            if self.get_state(HATouchConfig.zone_enabled_entity(zk)) != "on":
                continue
            try:
                targets.append(float(self.get_state(HATouchConfig.zone_target_entity(zk))))
            except (TypeError, ValueError):
                continue
        if not targets:
            return None
        return min(targets) if self._boost_mode == "cooling" else max(targets)

    def _calc_initial_setpoint(self) -> Optional[float]:
        """
        Initial setpoint = current room temp minus 1°C (cooling) or plus 1°C (heating),
        rounded to nearest 0.5°C step, clamped to [floor, temp-0.5].
        Never starts at or beyond the floor.
        """
        temps = []
        for zk in self.cfg.zone_keys():
            if self.get_state(HATouchConfig.zone_enabled_entity(zk)) != "on":
                continue
            try:
                temps.append(float(self.get_state(HATouchConfig.zone_temp_entity(zk))))
            except (TypeError, ValueError):
                continue
        if not temps or self._floor_setpoint is None:
            return None

        if self._boost_mode == "cooling":
            raw = min(temps) - 1.0
            # Round to nearest 0.5
            sp = round(raw * 2) / 2
            # Clamp: must be above floor and below current min temp
            sp = max(sp, self._floor_setpoint + self.cfg.sb_step_size)
            sp = min(sp, min(temps) - 0.5)
        else:
            raw = max(temps) + 1.0
            sp = round(raw * 2) / 2
            sp = min(sp, self._floor_setpoint - self.cfg.sb_step_size)
            sp = max(sp, max(temps) + 0.5)

        return round(sp, 1)

    # ==================================================================
    # Zone intent
    # ==================================================================

    def _apply_zone_intent(self):
        """
        Request coordinator to open all eligible zones.
        Excluded zones are left at their current state.
        Coordinator's spill logic applies on top of this — always.
        """
        for zk in self.cfg.zone_keys():
            # Never touch disabled zones
            if not self._zone_snapshot.get(zk, False) and \
               self.get_state(HATouchConfig.zone_enabled_entity(zk)) != "on":
                continue

            # Check exclusions
            reason = self._get_exclusion_reason(zk)
            if reason:
                self._excluded_zones[zk] = reason
                self._vlog(f"Zone {zk} excluded: {reason}")
                continue

            # Open the zone
            self.call_service(
                "input_boolean/turn_on",
                entity_id=HATouchConfig.zone_enabled_entity(zk)
            )
            self._vlog(f"Zone {zk} opened for solar boost")

    def _get_exclusion_reason(self, zk: str) -> Optional[str]:
        """Return exclusion reason string if zone should be excluded, else None."""
        # Already manually closed this session
        if self._excluded_zones.get(zk) == _MANUAL_CLOSE_SENTINEL:
            return _MANUAL_CLOSE_SENTINEL

        # Window/door sensor open (fail-safe: exclude if unavailable)
        ws = self.cfg.zone_window_sensor(zk)
        if ws:
            ws_state = self.get_state(ws)
            if ws_state in ("on", "open", "unavailable", "unknown", None):
                return f"window_sensor:{ws_state}"

        # Zone already within comfort range — no benefit to opening
        try:
            temp = float(self.get_state(HATouchConfig.zone_temp_entity(zk)))
            target = float(self.get_state(HATouchConfig.zone_target_entity(zk)))
            delta = temp - target if self._boost_mode == "cooling" else target - temp
            if delta <= self.cfg.hysteresis:
                return "satisfied"
        except (TypeError, ValueError):
            pass

        return None

    def _re_evaluate_zones(self):
        """Re-check exclusion rules each interval. May exclude new zones; never re-opens manually closed."""
        for zk in self.cfg.zone_keys():
            # Skip permanently manually-closed zones
            if self._excluded_zones.get(zk) == _MANUAL_CLOSE_SENTINEL:
                continue

            reason = self._get_exclusion_reason(zk)
            if reason:
                if zk not in self._excluded_zones:
                    self._slog(f"Zone {zk} newly excluded mid-session: {reason}")
                    self._excluded_zones[zk] = reason
                    # Close it
                    self.call_service(
                        "input_boolean/turn_off",
                        entity_id=HATouchConfig.zone_enabled_entity(zk)
                    )
            else:
                if zk in self._excluded_zones and \
                   self._excluded_zones[zk] != _MANUAL_CLOSE_SENTINEL:
                    # Condition cleared — re-open
                    del self._excluded_zones[zk]
                    self.call_service(
                        "input_boolean/turn_on",
                        entity_id=HATouchConfig.zone_enabled_entity(zk)
                    )
                    self._vlog(f"Zone {zk} re-included (exclusion cleared)")

    # ==================================================================
    # Setpoint management
    # ==================================================================

    def _apply_setpoint(self):
        """Write current setpoint and auto/auto-fan mode to climate entity."""
        if self._current_setpoint is None:
            return
        self.call_service(
            "climate/set_hvac_mode",
            entity_id=self.cfg.system_climate,
            hvac_mode="heat_cool"   # Auto mode
        )
        self.call_service(
            "climate/set_temperature",
            entity_id=self.cfg.system_climate,
            temperature=self._current_setpoint
        )
        self.call_service(
            "climate/set_fan_mode",
            entity_id=self.cfg.system_climate,
            fan_mode="Auto"
        )
        self._pub_setpoint()
        self._vlog(f"Setpoint applied: {self._current_setpoint}°C")

    def _step_toward_floor(self):
        """Step setpoint one increment toward floor."""
        if self._current_setpoint is None or self._floor_setpoint is None:
            return
        step = self.cfg.sb_step_size
        if self._boost_mode == "cooling":
            new_sp = max(self._current_setpoint - step, self._floor_setpoint)
        else:
            new_sp = min(self._current_setpoint + step, self._floor_setpoint)
        new_sp = round(new_sp, 1)
        if new_sp != self._current_setpoint:
            self._current_setpoint = new_sp
            self._apply_setpoint()
            self._slog(f"Setpoint stepped → {self._current_setpoint}°C (floor={self._floor_setpoint}°C)")

    def _step_away_from_floor(self):
        """Step setpoint one increment away from floor (reduce AC load)."""
        if self._current_setpoint is None or self._floor_setpoint is None:
            return
        step = self.cfg.sb_step_size
        if self._boost_mode == "cooling":
            new_sp = self._current_setpoint + step
        else:
            new_sp = self._current_setpoint - step
        new_sp = round(new_sp, 1)
        self._current_setpoint = new_sp
        self._apply_setpoint()
        self._slog(f"Setpoint stepped back → {self._current_setpoint}°C (overrun reduction)")

    def _at_floor(self) -> bool:
        if self._current_setpoint is None or self._floor_setpoint is None:
            return False
        if self._boost_mode == "cooling":
            return self._current_setpoint <= self._floor_setpoint
        return self._current_setpoint >= self._floor_setpoint

    # ==================================================================
    # Check interval (core state machine logic)
    # ==================================================================

    def _check_interval(self, kwargs):
        """
        Runs every sb_check_interval_s seconds while boost is active.
        Implements MONITORING ↔ HOLDING → SHUTDOWN transitions.
        """
        if self._state not in (SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING):
            return

        self.cfg.load()  # Pick up any config changes from admin panel
        self._re_evaluate_zones()

        within_budget = self._within_power_budget()
        self._vlog(
            f"Check: state={self._state} budget={'OK' if within_budget else 'OVER'} "
            f"overrun_count={self._overrun_count} setpoint={self._current_setpoint}°C"
        )

        if within_budget:
            self._overrun_count = 0
            if self._state == SOLAR_BOOST_HOLDING:
                self._set_state(SOLAR_BOOST_MONITORING, "budget recovered")
            if not self._at_floor():
                self._step_toward_floor()
            else:
                self._vlog("At floor setpoint — holding")
        else:
            self._overrun_count += 1
            self._slog(f"Overrun detected — count={self._overrun_count}/{self.cfg.sb_overrun_shutdown_count}")

            if self._overrun_count >= self.cfg.sb_overrun_shutdown_count:
                self._shutdown("sustained overrun")
                return

            if self._overrun_count == 2:
                # Second consecutive overrun — step back
                self._step_away_from_floor()

            if self._state == SOLAR_BOOST_MONITORING:
                self._set_state(SOLAR_BOOST_HOLDING, "overrun")

        self._pub_avg_power()

    # ==================================================================
    # Shutdown
    # ==================================================================

    def _shutdown(self, reason: str, user_initiated: bool = False):
        """Exit solar boost, restore zone snapshot, hand to coordinator."""
        self._slog(f"Shutdown — reason: {reason}")
        self._set_state(SOLAR_BOOST_SHUTDOWN, reason)

        # Stop check timer
        if self._check_handle:
            self.cancel_timer(self._check_handle)
            self._check_handle = None

        # Turn AC off — coordinator will re-evaluate demand normally
        self.call_service(
            "climate/set_hvac_mode",
            entity_id=self.cfg.system_climate,
            hvac_mode="off"
        )

        # Restore zone snapshot (only zones we actually opened)
        for zk, was_open in self._zone_snapshot.items():
            # Only restore if solar boost modified it (i.e. it's not manually excluded)
            if self._excluded_zones.get(zk) == _MANUAL_CLOSE_SENTINEL:
                # User closed it during boost — leave as-is
                continue
            target_state = was_open
            current = self.get_state(HATouchConfig.zone_enabled_entity(zk)) == "on"
            if current != target_state:
                svc = "input_boolean/turn_on" if target_state else "input_boolean/turn_off"
                self.call_service(svc, entity_id=HATouchConfig.zone_enabled_entity(zk))

        self._notify(f"Solar Boost ended — {reason}. Zones restored.")

        # Track manual-off events for back-off detection
        if user_initiated:
            now = datetime.datetime.now()
            self._manual_off_times.append(now)
            # Prune outside back-off window
            window = datetime.timedelta(seconds=self.cfg.sb_backoff_window_s)
            while self._manual_off_times and \
                  (now - self._manual_off_times[0]) > window:
                self._manual_off_times.popleft()
            if len(self._manual_off_times) >= self.cfg.sb_backoff_trigger_count:
                self._slog(
                    f"Back-off triggered — {len(self._manual_off_times)} manual offs "
                    f"in {self.cfg.sb_backoff_window_s}s window"
                )
                self._locked_until = datetime.datetime.now() + \
                    datetime.timedelta(seconds=self.cfg.sb_backoff_s)
            else:
                self._locked_until = datetime.datetime.now() + \
                    datetime.timedelta(seconds=self.cfg.sb_lockout_s)
        else:
            self._locked_until = datetime.datetime.now() + \
                datetime.timedelta(seconds=self.cfg.sb_lockout_s)

        # Reset session state
        self._current_setpoint = None
        self._floor_setpoint = None
        self._boost_mode = None
        self._overrun_count = 0
        self._zone_snapshot = {}
        self._excluded_zones = {}

        self._set_state(SOLAR_BOOST_INACTIVE, f"locked until {self._locked_until.strftime('%H:%M')}")

    # ==================================================================
    # Event listeners — user / system overrides
    # ==================================================================

    def _on_master_mode_change(self, entity, attribute, old, new, kwargs):
        """Master mode changed — exit solar boost immediately."""
        if self._state in (SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING, SOLAR_BOOST_STARTING):
            if new and new.lower() != old.lower():
                self._slog(f"Master mode changed to '{new}' — yielding to user")
                self._shutdown(f"master mode changed to {new}", user_initiated=True)

    def _on_boost_toggle(self, entity, attribute, old, new, kwargs):
        """Feature toggle changed."""
        if new == "off" and self._state in (
            SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING, SOLAR_BOOST_STARTING
        ):
            self._slog("Feature disabled by user — shutting down")
            self._shutdown("feature disabled", user_initiated=True)

    def _on_climate_change(self, entity, attribute, old, new, kwargs):
        """
        Climate entity changed externally.
        If AC turned off while boost is active — user override.
        """
        if self._state not in (SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING):
            return
        if new in ("off", "unavailable") and old not in ("off", "unavailable", None):
            self._slog(f"AC turned off externally ('{old}' → '{new}') — yielding")
            self._shutdown("AC turned off by user", user_initiated=True)

    def _on_zone_enabled_change(self, entity, attribute, old, new, kwargs):
        """
        A zone was manually toggled during boost.
        If turned off — mark as manually excluded for this session.
        """
        if self._state not in (SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING):
            return
        zk = kwargs.get("zone_key")
        if not zk:
            return
        if new == "off" and old == "on":
            self._slog(f"Zone {zk} manually closed during boost — excluding for session")
            self._excluded_zones[zk] = _MANUAL_CLOSE_SENTINEL

    def _on_window_sensor_change(self, entity, attribute, old, new, kwargs):
        """Window sensor state changed — re-evaluate zone exclusion immediately."""
        zk = kwargs.get("zone_key")
        if not zk:
            return
        self._vlog(f"Window sensor for zone {zk}: {old} → {new}")
        if self._state in (SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING):
            self._re_evaluate_zones()

    def _on_verbose_change(self, entity, attribute, old, new, kwargs):
        self._verbose = new == "on"
