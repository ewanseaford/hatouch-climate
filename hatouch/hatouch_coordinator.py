"""
HATouch Central Coordinator — v7.2
=====================================
Functional Design Reference: HATouch v7.1 + Solar Boost v1.2

v7.2 changes: wall setpoint read-back removed (echo loop); setpoint floor
16 °C; make-before-break closes implemented (FR11b); latched hysteresis (FR6)
using the admin page band; min on/off timers seeded at startup (FR12).

Section 8: Central coordinator — single AppDaemon app is the sole
orchestrator. No individual automations may directly actuate dampers
or system state.

This file implements: FR1-FR6, FR8-FR13a, FR19-FR21, FR11a, FR11b
Solar Boost: coordinator defers power/setpoint control when SolarBoostApp is active.
"""

from __future__ import annotations

import appdaemon.plugins.hass.hassapi as hass
import datetime
import sys
import os
from typing import Optional

_this_dir = os.path.dirname(os.path.abspath(__file__))
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)

from hatouch_config import (
    HATouchConfig,
    VALID_MODES, MODE_MAP_TO_DAIKIN,
    AUTO_RESOLVED_COOLING, AUTO_RESOLVED_HEATING,
    SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING, SOLAR_BOOST_STARTING,
)
from hatouch_logging import VerboseLogger


class HATouchCoordinator(hass.Hass):
    """Section 8: Central coordinator for HATouch climate control."""

    def initialize(self):
        self.log("HATouch Coordinator v7.2 — initialising")

        # --- Load configuration from JSON (FR21) ---
        self.cfg = HATouchConfig()
        self.log(f"Loaded {len(self.cfg.zone_keys())} zones from config")

        # --- Internal state ---
        # FR12: Short-cycle protection
        self._last_on: Optional[datetime.datetime] = None
        self._last_off: Optional[datetime.datetime] = None
        # FR2: Auto mode latch
        self._auto_resolved: Optional[str] = None
        # FR6: Latched demand per zone — held between the two band edges
        self._demand_state: dict[str, bool] = {z: False for z in self.cfg.zone_keys()}
        self._latch_mode: Optional[str] = None
        # FR13: Fault flag
        self._faulted: bool = False
        # FR20: BRC24Z4B9 echo tracking
        self._our_damper_ts: dict[str, datetime.datetime] = {}
        # FR11b: Make-before-break pending closes
        self._pending_closes: dict[str, dict] = {}
        # FR13a: Track zones currently using fallback sensor
        self._fallback_active: set[str] = set()
        # FR11: Track spill state to log only on transitions
        self._spill_forced_open: set[str] = set()
        # Verbose logging
        self._verbose: bool = False
        self._update_verbose()
        # Structured verbose logger (daily file + main log dual-write)
        self.vlog = VerboseLogger(self, app_name="COORD")
        # BAF reachability tracking — silences log spam when BAF is powered off
        self._baf_reachable: Optional[bool] = None
        # Heartbeat snapshot tracking
        self._last_heartbeat: Optional[datetime.datetime] = None
        # FR12: seed min on/off timers from the climate entity's last change
        self._seed_power_timers()

        # --- Periodic heartbeat (30s) ---
        self.run_every(self._tick, "now", 30)

        # --- State listeners ---
        for zk in self.cfg.zone_keys():
            for sid in self.cfg.zone_sensors(zk):
                self.listen_state(self._on_temp, sid, zone=zk)
            self.listen_state(self._on_toggle, self.cfg.zone_enabled_entity(zk), zone=zk)
            self.listen_state(self._on_target, self.cfg.zone_target_entity(zk), zone=zk)
            self.listen_state(self._on_damper_ext, self.cfg.zone_damper(zk), zone=zk)

        self.listen_state(self._on_mode, self.cfg.MASTER_MODE)
        self.listen_state(self._on_baf, self.cfg.baf_auto_comfort)
        self.listen_state(self._on_baf, self.cfg.BAF_LINK_TOGGLE)
        self.listen_state(self._on_sys, self.cfg.system_climate)
        self.listen_state(self._on_verbose, self.cfg.VERBOSE_TOGGLE)

        # Solar boost state change — re-run orchestration when boost exits
        self.listen_state(self._on_solar_boost_state, HATouchConfig.SOLAR_BOOST_STATE)

        self.run_in(self._tick, 5)
        self.log("HATouch Coordinator v7.2 — init complete")

    def _seed_power_timers(self):
        """FR12: Seed the min on/off timers from the climate entity's last change.
        Stops a restart from bypassing protection for a unit already running,
        or one that stopped moments before the restart."""
        attrs = self.get_state(self.cfg.system_climate, attribute="all")
        if not attrs:
            return
        stamp = attrs.get("last_changed")
        if not stamp:
            return
        try:
            when = datetime.datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            self.log("FR12: could not parse last_changed — timers not seeded")
            return
        if when.tzinfo is not None:
            when = when.astimezone().replace(tzinfo=None)
        is_on = attrs.get("state") not in ("off", "unavailable", "unknown", None)
        if is_on:
            self._last_on = when
            self.log(f"FR12: unit running since {when:%H:%M:%S} — min-on timer seeded")
        else:
            self._last_off = when
            self.log(f"FR12: unit off since {when:%H:%M:%S} — min-off timer seeded")

    # ==================================================================
    # Solar Boost Integration
    # ==================================================================

    def _solar_boost_active(self) -> bool:
        """Return True if SolarBoostApp currently owns the AC."""
        state = self.get_state(HATouchConfig.SOLAR_BOOST_STATE)
        return state in (SOLAR_BOOST_STARTING, SOLAR_BOOST_MONITORING, SOLAR_BOOST_HOLDING)

    def _on_solar_boost_state(self, entity, attr, old, new, kwargs):
        """When solar boost state changes, re-run orchestration."""
        self.vlog.transition("BOOST", str(old), str(new),
                             reason="solar boost state changed")
        self.vlog.reset_suppression("boost_deferral")
        self._log_snapshot(trigger=f"boost_{old}_to_{new}")
        self._run()

    # ==================================================================
    # Callbacks
    # ==================================================================

    def _on_temp(self, entity, attr, old, new, kwargs):
        self._vlog(f"Temp change: {kwargs.get('zone')} {entity} = {new}")
        self._run()

    def _on_toggle(self, entity, attr, old, new, kwargs):
        self.log(f"Zone toggle: {kwargs.get('zone')} = {new}")
        self._run()

    def _on_target(self, entity, attr, old, new, kwargs):
        self._vlog(f"Target change: {kwargs.get('zone')} = {new}")
        self._run()

    def _on_mode(self, entity, attr, old, new, kwargs):
        self.log(f"Mode changed: {old} → {new}")
        self._auto_resolved = None
        self._demand_state = {zk: False for zk in self.cfg.zone_keys()}
        self._latch_mode = None
        self.vlog.transition("MODE", str(old), str(new),
                             reason="master mode changed")
        self.vlog.reset_suppression()
        self._log_snapshot(trigger=f"mode_change_{old}_to_{new}")
        self._run()

    def _on_baf(self, entity, attr, old, new, kwargs):
        self._vlog(f"BAF change: {entity} = {new}")
        self._run()

    def _on_sys(self, entity, attr, old, new, kwargs):
        self._vlog(f"System state: {old} → {new}")
        self._run()

    def _on_verbose(self, entity, attr, old, new, kwargs):
        self._update_verbose()
        self.log(f"Verbose logging {'ON' if self._verbose else 'OFF'}")

    def _tick(self, kwargs=None):
        # Heartbeat snapshot every 5 minutes when verbose is on — gives the
        # log a periodic full picture even when nothing else has fired.
        now = datetime.datetime.now()
        if self.vlog.enabled():
            if (self._last_heartbeat is None or
                    (now - self._last_heartbeat).total_seconds() >= 300):
                self._log_snapshot(trigger="heartbeat_5min")
                self._last_heartbeat = now
        self._run()

    # ==================================================================
    # FR20: BRC24Z4B9 External Change Detection
    # ==================================================================

    def _on_damper_ext(self, entity, attr, old, new, kwargs):
        """FR20: Detect external damper toggle from BRC24Z4B9."""
        if old == new or new in ("unavailable", "unknown", None):
            return
        zk = kwargs.get("zone")
        if not zk:
            return
        ts = self._our_damper_ts.get(entity)
        if ts and (datetime.datetime.now() - ts).total_seconds() < self.cfg.echo_grace_s:
            self._vlog(f"BRC24Z4B9: Echo ignored on {zk}")
            return
        helper = self.cfg.zone_enabled_entity(zk)
        target = "on" if new == "on" else "off"
        if self.get_state(helper) != target:
            self.log(f"BRC24Z4B9: External damper {zk} → {target}")
            self.vlog.event("EXTERNAL", f"damper change {zk} → {target}",
                            source="BRC24Z4B9", entity=entity)
            svc = "input_boolean/turn_on" if target == "on" else "input_boolean/turn_off"
            self.call_service(svc, entity_id=helper)
            self.set_state("sensor.hatouch_last_external_change",
                state=f"{zk} → {target}",
                attributes={"friendly_name": "Last Wall Controller Change",
                    "source": "BRC24Z4B9", "zone": zk, "action": target,
                    "timestamp": datetime.datetime.now().isoformat(), "icon": "mdi:remote"})

    # ==================================================================
    # Main Orchestration (Section 8)
    # ==================================================================

    def _run(self):
        """Section 8: Single orchestration entry point."""
        try:
            if self._check_fault():
                return

            mode = self._get_mode()

            # Suppress repeat logs — only fire when mode changes
            if not self.vlog.silent_if_unchanged("orch_mode", mode):
                self.vlog.event("ORCH", "cycle start", mode=mode)

            self._process_pending_closes()

            # -------------------------------------------------------
            # Solar Boost active: coordinator manages dampers and spill
            # only. Power/setpoint owned by SolarBoostApp.
            # -------------------------------------------------------
            if self._solar_boost_active():
                if not self.vlog.silent_if_unchanged("boost_deferral", True):
                    self.vlog.event("ORCH", "deferring to SolarBoost")
                self._update_all_zone_temps()
                # Build damper states from current zone enabled state
                demands = {zk: False for zk in self.cfg.zone_keys()}
                self._demand_state = {zk: False for zk in self.cfg.zone_keys()}
                self._latch_mode = None
                dampers = self._calc_dampers(demands)
                dampers = self._enforce_volume(dampers, demands, eff_mode=None)
                self._actuate(dampers)
                self._publish_solar_boost(dampers)
                return
            # -------------------------------------------------------

            if mode == "off":
                self._handle_off()
                return

            eff = self._resolve_mode(mode)
            if not self.vlog.silent_if_unchanged("orch_eff", eff):
                self.vlog.event("ORCH", "effective mode resolved", eff=eff)
                self.vlog.reset_suppression("boost_deferral")
            if eff is None:
                self._handle_passthrough(mode)
                return

            self._update_all_zone_temps()

            if eff != self._latch_mode:
                self._demand_state = {zk: False for zk in self.cfg.zone_keys()}
                self._latch_mode = eff
            demands = {zk: self._calc_demand(zk, eff) for zk in self.cfg.zone_keys()}
            has_demand = any(demands.values())
            setpoint = self._calc_setpoint(eff, demands)

            # Only log detailed demand breakdown when demands or setpoint change
            demand_fingerprint = (tuple(sorted(demands.items())), setpoint)
            if not self.vlog.silent_if_unchanged("demand_fp", demand_fingerprint):
                self._log_demands_detail(eff, demands)
                demanding = [zk for zk, d in demands.items() if d]
                targets = [self._get_target(zk) for zk in demanding]
                offset = (self.cfg.heating_offset if eff == "heating"
                          else self.cfg.cooling_offset)
                self.vlog.event(
                    "SETPOINT", f"effective={setpoint}°C",
                    mode=eff, demanding=demanding,
                    targets=targets, offset=offset
                )

            self._control_power(has_demand, eff, setpoint)

            dampers = self._calc_dampers(demands)
            dampers = self._enforce_volume(dampers, demands, eff)
            self._actuate(dampers)

            self._baf(eff, demands)
            self._publish(eff, demands, has_demand, setpoint, dampers)

        except Exception as e:
            self.error(f"Orchestration error: {e}", level="ERROR")

    # ==================================================================
    # FR13: Fault Check
    # ==================================================================

    def _check_fault(self) -> bool:
        """FR13: Check Daikin for errors. Freeze orchestration on fault."""
        state = self.get_state(self.cfg.system_climate, attribute="all")
        if state is None:
            self._faulted = True
            self._pub_fault("System entity unavailable")
            return True
        attrs = state.get("attributes", {})
        fc = attrs.get("fault_code", 0)
        if fc and fc != 0:
            self._faulted = True
            self._pub_fault(f"Daikin fault: {fc}")
            return True
        sv = state.get("state", "unavailable")
        if sv in ("unavailable", "unknown"):
            self._faulted = True
            self._pub_fault(f"State: {sv}")
            return True
        if self._faulted:
            self.log("FR13: Fault cleared")
            self._faulted = False
        return False

    def _pub_fault(self, reason: str):
        self.set_state("sensor.hatouch_system_status", state="faulted",
            attributes={"reason": reason, "friendly_name": "HATouch System Status"})

    # ==================================================================
    # FR2: Mode Control
    # ==================================================================

    def _get_mode(self) -> str:
        m = self.get_state(self.cfg.MASTER_MODE)
        if m and m.lower() in VALID_MODES:
            return m.lower()
        return "off"

    def _resolve_mode(self, mode: str) -> Optional[str]:
        """FR2: Resolve effective mode. Returns cooling/heating or None for passthrough."""
        if mode in ("cooling", "heating"):
            return mode
        if mode == "auto":
            sys_state = self.get_state(self.cfg.system_climate)
            if self._auto_resolved and sys_state not in ("off", "unavailable", "unknown"):
                return self._auto_resolved
            lt = self._get_zone_temp("family")
            lgt = self._get_target("family")
            if lt is None or lgt is None:
                self.log("FR2: Cannot resolve auto — Living temp/target unavailable")
                return None
            self._auto_resolved = AUTO_RESOLVED_COOLING if lt > lgt else AUTO_RESOLVED_HEATING
            self.log(f"FR2: Auto → {self._auto_resolved} (Living {lt}°C vs {lgt}°C)")
            return self._auto_resolved
        return None

    # ==================================================================
    # Section 4.3: Multi-Sensor Zone Temperature
    # ==================================================================

    def _update_all_zone_temps(self):
        for zk in self.cfg.zone_keys():
            self._update_zone_temp(zk)

    def _update_zone_temp(self, zk: str):
        """Section 4.3: Compute zone temperature from 1-5 sensors with fallback."""
        sensors = self.cfg.zone_sensors(zk)
        readings = []
        breakdown = {}
        for sid in sensors:
            v = self._float(self.get_state(sid))
            if v is not None:
                readings.append(v)
                breakdown[sid] = v
            else:
                breakdown[sid] = "unavailable"

        count = len(readings)
        warning = None
        min_rel = self.cfg.zone_min_reliable(zk)

        if count == 0:
            avg = None
            warning = "All sensors unavailable"
        elif count < min_rel:
            fb = self._float(self.get_state(self.cfg.zone_fallback(zk)))
            if fb is not None:
                avg = fb
                warning = f"Only {count}/{min_rel} sensors — using fallback"
            else:
                avg = readings[0] if readings else None
                warning = "Fallback also unavailable"
        else:
            avg = round(sum(readings) / count, 2)

        state_val = str(avg) if avg is not None else "unavailable"
        self.set_state(self.cfg.zone_temp_entity(zk), state=state_val,
            attributes={"friendly_name": f"{self.cfg.zone_display_name(zk)} Temperature",
                "unit_of_measurement": "°C", "device_class": "temperature",
                "sensor_count": count, "sensor_breakdown": breakdown,
                "warning": warning, "icon": "mdi:thermometer"})

    def _get_zone_temp(self, zk: str) -> Optional[float]:
        if self.cfg.zone_is_multisensor(zk):
            ent = self.cfg.zone_temp_entity(zk)
            val = self._float(self.get_state(ent))
            warning = self.get_state(ent, attribute="warning")
            if warning:
                self._fallback_active.add(zk)
            else:
                self._fallback_active.discard(zk)
            return val
        sensors = self.cfg.zone_sensors(zk)
        if not sensors:
            return None
        v = self._float(self.get_state(sensors[0]))
        if v is not None:
            self._fallback_active.discard(zk)
            return v
        fb = self._float(self.get_state(self.cfg.zone_fallback(zk)))
        if fb is not None:
            self._vlog(f"FR13a: {zk} using fallback ({fb}°C)")
            self._fallback_active.add(zk)
        else:
            self._fallback_active.discard(zk)
        return fb

    def _get_target(self, zk: str) -> Optional[float]:
        return self._float(self.get_state(self.cfg.zone_target_entity(zk)))

    # ==================================================================
    # FR6: Zone Demand Calculation
    # ==================================================================

    def _calc_demand(self, zk: str, eff_mode: str) -> bool:
        """FR6: Demand with latched hysteresis.

        Starts when the zone passes the far edge of the band (target + band for
        cooling, target - band for heating). Stops only at the near edge on the
        target side (target - band for cooling, target + band for heating).
        Between the two edges the previous state is held.
        """
        if self.get_state(self.cfg.zone_enabled_entity(zk)) != "on":
            self._demand_state[zk] = False
            return False
        temp = self._get_zone_temp(zk)
        target = self._get_target(zk)
        if temp is None or target is None:
            self._demand_state[zk] = False
            return False
        delta = self.cfg.hysteresis
        prev = self._demand_state.get(zk, False)
        if eff_mode == "cooling":
            if temp > target + delta:
                new = True
            elif temp <= target - delta:
                new = False
            else:
                new = prev
        elif eff_mode == "heating":
            if temp < target - delta:
                new = True
            elif temp >= target + delta:
                new = False
            else:
                new = prev
        else:
            new = False
        self._demand_state[zk] = new
        return new

    # ==================================================================
    # FR8: Effective Setpoint
    # ==================================================================

    def _calc_setpoint(self, eff_mode: str, demands: dict[str, bool]) -> Optional[float]:
        """FR8: Calculate effective setpoint from demanding zones."""
        targets = []
        for zk, d in demands.items():
            if d:
                t = self._get_target(zk)
                if t is not None:
                    targets.append(t)
        if not targets:
            return None
        if eff_mode == "cooling":
            return max(16.0, round(min(targets) + self.cfg.cooling_offset, 1))
        elif eff_mode == "heating":
            return max(16.0, round(max(targets) + self.cfg.heating_offset, 1))
        return None

    # ==================================================================
    # FR10 + FR12: System Power Control
    # ==================================================================

    def _control_power(self, has_demand: bool, eff_mode: str, setpoint: Optional[float]):
        """FR10: System on/off with FR12 short-cycle protection."""
        now = datetime.datetime.now()
        cur = self.get_state(self.cfg.system_climate)
        is_on = cur not in ("off", "unavailable", "unknown", None)

        if has_demand and not is_on:
            if self._last_off and (now - self._last_off).total_seconds() < self.cfg.min_off_time_s:
                self.vlog.event("POWER", "start blocked — min-off not elapsed",
                                elapsed_s=int((now - self._last_off).total_seconds()),
                                required_s=self.cfg.min_off_time_s)
                return
            dk_mode = MODE_MAP_TO_DAIKIN.get(eff_mode)
            if dk_mode and setpoint is not None:
                self.vlog.transition("POWER", "off", "on",
                                     reason="demand rose",
                                     dk_mode=dk_mode, setpoint=setpoint)
                self.call_service("climate/set_hvac_mode",
                    entity_id=self.cfg.system_climate, hvac_mode=dk_mode)
                self.vlog.event("SERVICE", "climate.set_hvac_mode",
                                entity=self.cfg.system_climate, hvac_mode=dk_mode)
                self.call_service("climate/set_temperature",
                    entity_id=self.cfg.system_climate, temperature=setpoint)
                self.vlog.event("SERVICE", "climate.set_temperature",
                                entity=self.cfg.system_climate,
                                temperature=setpoint)
                self._last_on = now
                self._log_snapshot(trigger="power_on")

        elif has_demand and is_on:
            if setpoint is not None:
                cur_sp = self._float(self.get_state(self.cfg.system_climate, attribute="temperature"))
                if cur_sp != setpoint:
                    self.vlog.event("SETPOINT", "update",
                                    previous=cur_sp, new=setpoint)
                    self.call_service("climate/set_temperature",
                        entity_id=self.cfg.system_climate, temperature=setpoint)
                    self.vlog.event("SERVICE", "climate.set_temperature",
                                    entity=self.cfg.system_climate,
                                    temperature=setpoint)

        elif not has_demand and is_on:
            if self._last_on and (now - self._last_on).total_seconds() < self.cfg.min_on_time_s:
                self.vlog.event("POWER", "stop blocked — min-on not elapsed",
                                elapsed_s=int((now - self._last_on).total_seconds()),
                                required_s=self.cfg.min_on_time_s)
                return
            self.vlog.transition("POWER", "on", "off", reason="no demand")
            self.call_service("climate/set_hvac_mode",
                entity_id=self.cfg.system_climate, hvac_mode="off")
            self.vlog.event("SERVICE", "climate.set_hvac_mode",
                            entity=self.cfg.system_climate, hvac_mode="off")
            self._last_off = now
            self._auto_resolved = None
            self._log_snapshot(trigger="power_off")

    # ==================================================================
    # FR7 + FR11: Damper Control & Volume-Based Spill
    # ==================================================================

    def _calc_dampers(self, demands: dict[str, bool]) -> dict[str, bool]:
        """FR7: Base damper states from demand + enabled."""
        states = {}
        for zk in self.cfg.zone_keys():
            enabled = self.get_state(self.cfg.zone_enabled_entity(zk)) == "on"
            if not enabled:
                states[zk] = False
            elif demands.get(zk, False):
                states[zk] = True
            else:
                states[zk] = False
        return states

    def _enforce_volume(self, dampers: dict[str, bool], demands: dict[str, bool],
                        eff_mode: Optional[str] = None) -> dict[str, bool]:
        """
        FR11: Volume-based minimum open zones (continuous pre-staging).
        Enforced in every orchestration path — including solar boost.
        """
        return self._enforce_volume_always(dampers, demands)

    def _enforce_volume_always(self, dampers: dict[str, bool],
                               demands: Optional[dict[str, bool]] = None) -> dict[str, bool]:
        """FR11: Enforce minimum open volume. Called in every path."""
        min_vol = self.cfg.min_open_volume_m3
        current_vol = sum(
            self.cfg.zone_volume(zk) for zk, open_ in dampers.items() if open_
        )
        if current_vol >= min_vol:
            # Check for transitions OUT of spill (zones that were forced but no longer are)
            zones_no_longer_forced = self._spill_forced_open - set(dampers.keys())
            for zk in zones_no_longer_forced:
                self.log(f"FR11: Spill — released {zk} (volume now sufficient)")
            self._spill_forced_open.clear()
            return dampers

        result = dict(dampers)
        # FR11a: Dynamic spill priority
        # Rule 1: Just-satisfied zones (over-run)
        # Rule 2: Largest volume zone — enabled state is ignored for spill.
        # Airflow safety is non-negotiable; duct pressure does not respect
        # user zone enable/disable preferences. All zones are candidates.
        candidates = [
            zk for zk in self.cfg.zone_keys()
            if not result.get(zk, False)
        ]
        # Sort by volume descending for spill
        candidates.sort(key=lambda z: self.cfg.zone_volume(z), reverse=True)

        newly_forced = set()
        for zk in candidates:
            if current_vol >= min_vol:
                break
            result[zk] = True
            current_vol += self.cfg.zone_volume(zk)
            self._set_status(zk, "Forced Open")
            newly_forced.add(zk)

        # Log only on transitions (new zones forced open)
        for zk in newly_forced:
            if zk not in self._spill_forced_open:
                self.log(f"FR11: Spill — forced open {zk} (disabled zone overridden, vol now {current_vol}m³)")
                self.vlog.event("SPILL", f"forced open {zk}",
                                zone=zk, zone_vol=self.cfg.zone_volume(zk),
                                total_vol=current_vol, min_vol=min_vol)
        
        # Log zones that are no longer forced
        for zk in self._spill_forced_open - newly_forced:
            self.log(f"FR11: Spill — released {zk} (volume requirement no longer met)")
            self.vlog.event("SPILL", f"released {zk}",
                            zone=zk, reason="volume_no_longer_needed")
        
        self._spill_forced_open = newly_forced
        return result

    # ==================================================================
    # FR11b: Make-Before-Break Damper Transitions
    # ==================================================================

    def _process_pending_closes(self):
        """FR11b: Process deferred damper closes."""
        now = datetime.datetime.now()
        completed = []
        for zk, info in self._pending_closes.items():
            waiting_on = info.get("waiting_on")
            opened_at = info.get("opened_at")
            delay = self.cfg.transition_delay_s
            if not opened_at:
                completed.append(zk)
                continue
            elapsed = (now - opened_at).total_seconds()
            replacement_on = self.get_state(self.cfg.zone_damper(waiting_on)) == "on" \
                if waiting_on else True
            if replacement_on and elapsed >= delay:
                self._vlog(f"FR11b: Executing deferred close for {zk}")
                self._set_damper(zk, False)
                completed.append(zk)
            elif elapsed > delay * 10:
                self.log(f"FR11b: Timeout — cancelling pending close for {zk}")
                completed.append(zk)
        for zk in completed:
            self._pending_closes.pop(zk, None)

    # ==================================================================
    # Damper Actuation
    # ==================================================================

    def _actuate(self, dampers: dict[str, bool]):
        """FR11b: Make-before-break. Opens are commanded first. A close waits in
        _pending_closes until its replacement damper reads open for
        transition_delay_s. A close with no replacement happens at once."""
        now = datetime.datetime.now()
        openers = []
        for zk, should_open in dampers.items():
            if not should_open:
                continue
            self._pending_closes.pop(zk, None)
            if self.get_state(self.cfg.zone_damper(zk)) != "on":
                self._set_damper(zk, True)
                openers.append(zk)
        for zk, should_open in dampers.items():
            if should_open:
                continue
            if self.get_state(self.cfg.zone_damper(zk)) != "on":
                self._pending_closes.pop(zk, None)
                continue
            if zk in self._pending_closes:
                continue
            if openers:
                self._pending_closes[zk] = {"waiting_on": openers[0], "opened_at": now}
                self._vlog(f"FR11b: close of {zk} queued behind {openers[0]}")
            else:
                self._set_damper(zk, False)

    def _set_damper(self, zk: str, open_: bool):
        """Set a single damper with echo suppression tracking."""
        entity = self.cfg.zone_damper(zk)
        svc = "switch/turn_on" if open_ else "switch/turn_off"
        self._our_damper_ts[entity] = datetime.datetime.now()
        self.call_service(svc, entity_id=entity)
        self.vlog.event("DAMPER", f"{zk} → {'on' if open_ else 'off'}",
                        entity=entity, action=svc)

    # ==================================================================
    # FR19: Big Ass Fan Auto Comfort
    # ==================================================================

    def _on_baf(self, entity, attr, old, new, kwargs):
        self._vlog(f"BAF change: {entity} = {new}")
        self._run()

    def _baf(self, eff_mode: str, demands: dict[str, bool]):
        """FR19: BAF Auto Comfort coordination."""
        if self.get_state(self.cfg.BAF_LINK_TOGGLE) != "on":
            self.set_state("sensor.hatouch_baf_status", state="unlinked",
                attributes={"friendly_name": "BAF Auto Comfort Status",
                    "linkage_enabled": False, "icon": "mdi:fan"})
            return
        has_demand = any(demands.values())
        if not has_demand or eff_mode not in ("cooling", "heating"):
            self.set_state("sensor.hatouch_baf_status", state="unlinked",
                attributes={"friendly_name": "BAF Auto Comfort Status",
                    "icon": "mdi:fan", "reason": "No active demand or wrong mode"})
            return
        targets = [
            self._float(self.get_state(self.cfg.zone_target_entity(zk)))
            for zk, d in demands.items() if d
        ]
        targets = [t for t in targets if t is not None]
        if not targets:
            return
        if eff_mode == "cooling":
            baf_tgt = round(min(targets) + self.cfg.baf_offset_cool, 1)
            baf_mode = "cool"
        else:
            baf_tgt = round(max(targets) + self.cfg.baf_offset_heat, 1)
            baf_mode = "heat"

        # Reachability guard — skip service calls and silence log spam when
        # the BAF is powered off at the wall or otherwise unavailable.
        baf_state = self.get_state(self.cfg.baf_auto_comfort)
        reachable = baf_state not in ("unavailable", "unknown", None)

        if not reachable:
            if self._baf_reachable is not False:
                self.log("FR19: BAF unreachable — skipping coordination")
                self.vlog.transition("BAF", "reachable", "unreachable",
                                     reason="entity unavailable")
                self._baf_reachable = False
            self.set_state(
                "sensor.hatouch_baf_status", state="unreachable",
                attributes={"friendly_name": "BAF Auto Comfort Status",
                            "reason": "BAF entity unavailable",
                            "icon": "mdi:fan-off"}
            )
            return

        if self._baf_reachable is False:
            self.log("FR19: BAF reachable again — resuming coordination")
            self.vlog.transition("BAF", "unreachable", "reachable",
                                 reason="entity available")
        self._baf_reachable = True

        self.call_service("climate/set_hvac_mode",
            entity_id=self.cfg.baf_auto_comfort, hvac_mode=baf_mode)
        self.call_service("climate/set_temperature",
            entity_id=self.cfg.baf_auto_comfort, temperature=baf_tgt)
        self.set_state("sensor.hatouch_baf_status", state="active",
            attributes={"friendly_name": "BAF Auto Comfort Status",
                "mode": baf_mode, "target": baf_tgt, "icon": "mdi:fan-chevron-up"})

        # Log only on change, not every cycle
        baf_fp = (baf_mode, baf_tgt)
        if not self.vlog.silent_if_unchanged("baf_state", baf_fp):
            self.vlog.event("BAF", f"set to {baf_mode} @ {baf_tgt}°C",
                            mode=baf_mode, target=baf_tgt)

    # ==================================================================
    # Off / Passthrough Handlers
    # ==================================================================

    def _handle_off(self):
        """FR1: System off. Respect enabled zones. Enforce volume. Don't touch BAF."""
        self._update_all_zone_temps()
        cur = self.get_state(self.cfg.system_climate)
        if cur not in ("off", "unavailable", "unknown", None):
            self.call_service("climate/set_hvac_mode",
                entity_id=self.cfg.system_climate, hvac_mode="off")
            self._last_off = datetime.datetime.now()
            self._auto_resolved = None

        dampers = {}
        for zk in self.cfg.zone_keys():
            if self.get_state(self.cfg.zone_enabled_entity(zk)) == "on":
                dampers[zk] = True
                self._get_zone_temp(zk)
                if zk in self._fallback_active:
                    self._set_status(zk, "Sensor Warning")
                else:
                    self._set_status(zk, "Idle")
            else:
                dampers[zk] = False
                self._set_status(zk, "Off")

        dampers = self._enforce_volume_always(dampers)
        self._actuate(dampers)
        self._pub_off(dampers)

    def _handle_passthrough(self, mode: str):
        """FR2: Dry/Fan passthrough. Enforce volume. Don't touch BAF."""
        self._update_all_zone_temps()
        dk_mode = MODE_MAP_TO_DAIKIN.get(mode)
        if dk_mode:
            cur = self.get_state(self.cfg.system_climate, attribute="hvac_mode")
            if cur != dk_mode:
                self.call_service("climate/set_hvac_mode",
                    entity_id=self.cfg.system_climate, hvac_mode=dk_mode)

        dampers = {}
        for zk in self.cfg.zone_keys():
            if self.get_state(self.cfg.zone_enabled_entity(zk)) == "on":
                dampers[zk] = True
                self._get_zone_temp(zk)
                if zk in self._fallback_active:
                    self._set_status(zk, "Sensor Warning")
                else:
                    self._set_status(zk, "Idle")
            else:
                dampers[zk] = False
                self._set_status(zk, "Off")

        dampers = self._enforce_volume_always(dampers)
        self._actuate(dampers)
        self._pub_off(dampers, mode)

    # ==================================================================
    # State Publishing
    # ==================================================================

    def _publish(self, eff_mode, demands, has_demand, setpoint, dampers):
        """Publish all state entities for dashboard (active mode)."""
        self.set_state("sensor.hatouch_system_demand",
            state="on" if has_demand else "off",
            attributes={"friendly_name": "HATouch System Demand",
                "demanding_zones": [z for z, d in demands.items() if d],
                "icon": "mdi:thermostat" if has_demand else "mdi:thermostat-off"})
        self.set_state("sensor.hatouch_effective_setpoint",
            state=str(setpoint) if setpoint else "N/A",
            attributes={"friendly_name": "HATouch Effective Setpoint",
                "unit_of_measurement": "°C", "icon": "mdi:target"})
        self.set_state("sensor.hatouch_system_status",
            state="running" if has_demand else "idle",
            attributes={"friendly_name": "HATouch System Status",
                "master_mode": self._get_mode(), "effective_mode": eff_mode,
                "auto_resolved": self._auto_resolved, "icon": "mdi:hvac"})
        oc = sum(1 for v in dampers.values() if v)
        self.set_state("sensor.hatouch_open_zones", state=str(oc),
            attributes={"friendly_name": "Open Zones",
                "open_zones": [z for z, o in dampers.items() if o], "icon": "mdi:door-open"})
        for zk, d in demands.items():
            self.set_state(self.cfg.zone_demand_entity(zk),
                state="on" if d else "off",
                attributes={"friendly_name": f"{self.cfg.zone_display_name(zk)} Demand",
                    "icon": "mdi:fire" if d else "mdi:snowflake-off"})

    def _publish_solar_boost(self, dampers: dict[str, bool]):
        """Publish coordinator state entities while solar boost is active."""
        oc = sum(1 for v in dampers.values() if v)
        boost_sp = self.get_state(HATouchConfig.SOLAR_BOOST_SETPOINT)
        self.set_state("sensor.hatouch_system_status",
            state="solar_boost",
            attributes={"friendly_name": "HATouch System Status",
                "master_mode": "solar_boost",
                "effective_mode": self.get_state(
                    HATouchConfig.SOLAR_BOOST_STATE, attribute="boost_mode"
                ),
                "solar_boost_setpoint": boost_sp,
                "auto_resolved": None,
                "icon": "mdi:solar-power"})
        self.set_state("sensor.hatouch_system_demand", state="on",
            attributes={"friendly_name": "HATouch System Demand",
                "demanding_zones": [], "icon": "mdi:solar-power"})
        self.set_state("sensor.hatouch_effective_setpoint",
            state=boost_sp if boost_sp else "N/A",
            attributes={"friendly_name": "HATouch Effective Setpoint",
                "unit_of_measurement": "°C", "icon": "mdi:target"})
        self.set_state("sensor.hatouch_open_zones", state=str(oc),
            attributes={"friendly_name": "Open Zones",
                "open_zones": [z for z, o in dampers.items() if o], "icon": "mdi:door-open"})
        for zk in self.cfg.zone_keys():
            self.set_state(self.cfg.zone_demand_entity(zk), state="off",
                attributes={"friendly_name": f"{self.cfg.zone_display_name(zk)} Demand",
                    "icon": "mdi:solar-power"})

    def _pub_off(self, dampers, mode="off"):
        """Publish state entities for off/passthrough modes."""
        oc = sum(1 for v in dampers.values() if v)
        self.set_state("sensor.hatouch_open_zones", state=str(oc),
            attributes={"friendly_name": "Open Zones",
                "open_zones": [z for z, o in dampers.items() if o], "icon": "mdi:door-open"})
        self.set_state("sensor.hatouch_system_demand", state="off",
            attributes={"friendly_name": "HATouch System Demand",
                "demanding_zones": [], "icon": "mdi:thermostat-off"})
        self.set_state("sensor.hatouch_effective_setpoint", state="N/A",
            attributes={"friendly_name": "HATouch Effective Setpoint",
                "unit_of_measurement": "°C", "icon": "mdi:target"})
        self.set_state("sensor.hatouch_system_status",
            state=mode if mode != "off" else "off",
            attributes={"friendly_name": "HATouch System Status",
                "master_mode": mode, "effective_mode": None,
                "auto_resolved": None, "icon": "mdi:hvac"})
        link = self.get_state(self.cfg.BAF_LINK_TOGGLE)
        self.set_state("sensor.hatouch_baf_status", state="unlinked",
            attributes={"friendly_name": "BAF Auto Comfort Status",
                "linkage_enabled": link == "on",
                "reason": "System off or passthrough", "icon": "mdi:fan"})
        for zk in self.cfg.zone_keys():
            self.set_state(self.cfg.zone_demand_entity(zk), state="off",
                attributes={"friendly_name": f"{self.cfg.zone_display_name(zk)} Demand",
                    "icon": "mdi:snowflake-off"})

    # ==================================================================
    # Zone Status Helper
    # ==================================================================

    def _set_status(self, zk: str, status: str):
        icons = {"Idle": "mdi:sleep", "Demanding": "mdi:fire",
            "Forced Open": "mdi:arrow-expand-all", "Off": "mdi:power-off",
            "Sensor Warning": "mdi:alert-circle-outline"}
        self.set_state(self.cfg.zone_status_entity(zk), state=status,
            attributes={"friendly_name": f"{self.cfg.zone_display_name(zk)} Status",
                "icon": icons.get(status, "mdi:help-circle-outline")})

    # ==================================================================
    # Verbose Snapshot Helpers
    # ==================================================================

    def _log_snapshot(self, trigger: str):
        """
        Dump a full sensor snapshot to the verbose log.
        Cheap when verbose is off — all data gathering skipped.
        """
        if not self.vlog.enabled():
            return

        sections: dict = {}

        # Mode and resolved state
        sections["MODE"] = {
            "master": self._get_mode(),
            "auto_resolved": self._auto_resolved,
            "faulted": self._faulted,
        }

        # Per-zone rows (one indented line per zone)
        zone_lines = []
        for zk in self.cfg.zone_keys():
            enabled = self.get_state(self.cfg.zone_enabled_entity(zk)) == "on"
            temp = self._get_zone_temp(zk)
            target = self._get_target(zk)
            status = self.get_state(self.cfg.zone_status_entity(zk))
            damper = self.get_state(self.cfg.zone_damper(zk))
            zone_lines.append(
                f"{zk:<8} {'ENABLED' if enabled else 'disabled':<9} "
                f"temp={temp}  target={target}  "
                f"damper={damper}  status={status}"
            )
        sections["ZONES"] = zone_lines

        # System climate entity
        sys_state = self.get_state(self.cfg.system_climate, attribute="all")
        if sys_state:
            attrs = sys_state.get("attributes", {})
            sections["CLIMATE"] = {
                "state": sys_state.get("state"),
                "setpoint": attrs.get("temperature"),
                "current": attrs.get("current_temperature"),
                "fan_mode": attrs.get("fan_mode"),
                "hvac_action": attrs.get("hvac_action"),
            }

        # Faikin telemetry (direct compressor / airflow signals)
        sections["FAIKIN"] = {
            "fanfreq_Hz": self.get_state("sensor.e4b323f8b458_fanfreq"),
            "liquid_C": self.get_state("sensor.e4b323f8b458_liquid"),
            "inlet_C": self.get_state("sensor.e4b323f8b458_inlet"),
            "ac_target": self.get_state("sensor.e4b323f8b458_ac_target"),
            "ac_home": self.get_state("sensor.e4b323f8b458_ac_home"),
        }

        # Enphase power state (local MQTT stream)
        sections["ENPHASE"] = {
            "prod_kW": self.get_state("sensor.envoy_mqtt_production_kw"),
            "cons_kW": self.get_state("sensor.envoy_mqtt_consumption_kw"),
            "batt_kW": self.get_state("sensor.envoy_mqtt_battery_kw"),
            "soc_pct": self.get_state(
                "sensor.envoy_122324113742_total_battery_percentage"
            ),
        }

        # Solar boost status
        sections["SOLAR"] = {
            "state": self.get_state(HATouchConfig.SOLAR_BOOST_STATE),
            "setpoint": self.get_state(HATouchConfig.SOLAR_BOOST_SETPOINT),
            "avg_power": self.get_state(HATouchConfig.SOLAR_BOOST_AVG_POWER),
        }

        self.vlog.snapshot(trigger, sections)

    def _log_demands_detail(self, eff_mode, demands: dict[str, bool]):
        """Log per-zone demand decisions with temp/target/hysteresis context."""
        if not self.vlog.enabled():
            return
        delta = self.cfg.hysteresis
        for zk, d in demands.items():
            enabled = self.get_state(self.cfg.zone_enabled_entity(zk)) == "on"
            temp = self._get_zone_temp(zk)
            target = self._get_target(zk)
            if not enabled:
                reason = "disabled"
            elif temp is None or target is None:
                reason = "no sensor data"
            elif eff_mode == "heating":
                if temp < target - delta:
                    reason = f"below band ({round(target - delta, 2)}°C)"
                elif temp >= target + delta:
                    reason = f"above band ({round(target + delta, 2)}°C)"
                else:
                    reason = "in band"
            elif eff_mode == "cooling":
                if temp > target + delta:
                    reason = f"above band ({round(target + delta, 2)}°C)"
                elif temp <= target - delta:
                    reason = f"below band ({round(target - delta, 2)}°C)"
                else:
                    reason = "in band"
            else:
                reason = "unknown mode"
            self.vlog.event(
                "DEMAND", f"{zk}: {'ON' if d else 'off'}",
                temp=temp, target=target, reason=reason
            )

    # ==================================================================
    # Verbose Logging
    # ==================================================================

    def _update_verbose(self):
        self._verbose = self.get_state(self.cfg.VERBOSE_TOGGLE) == "on"

    def _vlog(self, msg: str):
        """Legacy method — delegates to structured VerboseLogger.
        New code should call self.vlog.event() / .transition() / .snapshot()
        directly with a category tag for grep-friendly output."""
        self.vlog.raw(msg)

    # ==================================================================
    # Utilities
    # ==================================================================

    @staticmethod
    def _float(val) -> Optional[float]:
        if val is None or val in ("unavailable", "unknown", ""):
            return None
        try:
            return float(val)
        except (ValueError, TypeError):
            return None