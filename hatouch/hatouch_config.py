"""
HATouch Configuration Loader — v7.1
=====================================
Functional Design Reference: HATouch v7.1 + Solar Boost v1.0

Reads zone_config.json and provides typed access to all settings.
The JSON file is the single source of truth for zone definitions
and system parameters, managed via the AppDaemon admin panel (FR21).

Section 7: All parameters are centralised in the zone configuration JSON.
Solar Boost Section 9: Solar boost parameters appended below.
"""

from __future__ import annotations

import json
import os
import copy
from typing import Optional, Any

# Path to the zone configuration file (same directory as this module)
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_THIS_DIR, "zone_config.json")

# --- FR2: Valid operating modes ---
VALID_MODES = ["off", "cooling", "heating", "auto", "dry", "fan_only"]

# --- FR2: Daikin mode mapping ---
MODE_MAP_TO_DAIKIN = {
    "cooling": "cool",
    "heating": "heat",
    "auto": "heat_cool",
    "dry": "dry",
    "fan_only": "fan_only",
}

# --- FR2: Auto mode resolved sub-modes ---
AUTO_RESOLVED_COOLING = "cooling"
AUTO_RESOLVED_HEATING = "heating"

# --- FR15a: Unified colour language (hex codes) ---
COLOUR_IDLE = "#4CAF50"
COLOUR_DEMAND_COOL = "#2196F3"
COLOUR_DEMAND_HEAT = "#FF9800"
COLOUR_SENSOR_WARN = "#FF5722"
COLOUR_FORCED_OPEN = "#009688"
COLOUR_OFF = "#9E9E9E"
COLOUR_SOLAR_BOOST = "#009688"  # Solar Boost — teal, consistent with Forced Open

# --- FR6: Hysteresis options ---
HYSTERESIS_OPTIONS = [0.5, 1.0, 1.5, 2.0]

# --- Solar Boost: State values ---
SOLAR_BOOST_INACTIVE = "inactive"
SOLAR_BOOST_STARTING = "starting"
SOLAR_BOOST_MONITORING = "monitoring"
SOLAR_BOOST_HOLDING = "holding"
SOLAR_BOOST_SHUTDOWN = "shutdown"


class HATouchConfig:
    """
    Loads and provides typed access to the HATouch configuration.
    Reload-safe: call load() to re-read from disk.
    """

    def __init__(self, config_path: str = CONFIG_PATH):
        self._path = config_path
        self._data: dict = {}
        self.load()

    def load(self):
        """Load or reload configuration from JSON file."""
        with open(self._path, "r") as f:
            self._data = json.load(f)

    def save(self):
        """Write current configuration back to JSON file."""
        with open(self._path, "w") as f:
            json.dump(self._data, f, indent=2)

    @property
    def raw(self) -> dict:
        """Raw config dict for admin panel serialisation."""
        return copy.deepcopy(self._data)

    # ======================================================================
    # Section 7.1 — Comfort / Hysteresis
    # ======================================================================

    @property
    def hysteresis(self) -> float:
        """FR6: Global symmetric hysteresis ± value (°C)."""
        return float(self._data.get("global", {}).get("hysteresis", 1.0))

    @hysteresis.setter
    def hysteresis(self, value: float):
        if value not in HYSTERESIS_OPTIONS:
            raise ValueError(f"Hysteresis must be one of {HYSTERESIS_OPTIONS}")
        self._data.setdefault("global", {})["hysteresis"] = value

    @property
    def satisfaction_lockout_s(self) -> int:
        """Section 7.1: Satisfaction lockout in seconds."""
        return int(self._data.get("global", {}).get("satisfaction_lockout_s", 240))

    # ======================================================================
    # Section 7.2 — Airflow and Safety
    # ======================================================================

    @property
    def min_open_volume_m3(self) -> float:
        """FR11: AC minimum open zone volume (m³)."""
        return float(self._data.get("global", {}).get("min_open_volume_m3", 50.0))

    @min_open_volume_m3.setter
    def min_open_volume_m3(self, value: float):
        self._data.setdefault("global", {})["min_open_volume_m3"] = value

    @property
    def transition_delay_s(self) -> int:
        """FR11b: Make-before-break transition delay (seconds)."""
        return int(self._data.get("global", {}).get("transition_delay_s", 10))

    @transition_delay_s.setter
    def transition_delay_s(self, value: int):
        self._data.setdefault("global", {})["transition_delay_s"] = value

    # ======================================================================
    # Section 7.3 — Protection
    # ======================================================================

    @property
    def min_on_time_s(self) -> int:
        """FR12: Short-cycle protection — minimum on time (seconds)."""
        return int(self._data.get("global", {}).get("min_on_time_s", 300))

    @property
    def min_off_time_s(self) -> int:
        """FR12: Short-cycle protection — minimum off time (seconds)."""
        return int(self._data.get("global", {}).get("min_off_time_s", 300))

    # ======================================================================
    # Section 7.4 — Setpoint Coordination
    # ======================================================================

    @property
    def cooling_offset(self) -> float:
        """FR8: Cooling offset applied to effective setpoint."""
        return float(self._data.get("global", {}).get("cooling_offset", -0.5))

    @property
    def heating_offset(self) -> float:
        """FR8: Heating offset applied to effective setpoint."""
        return float(self._data.get("global", {}).get("heating_offset", 0.5))

    # ======================================================================
    # Section 7.5 — Big Ass Fan
    # ======================================================================

    @property
    def baf_offset_cool(self) -> float:
        """FR19: BAF Auto Comfort offset for cooling."""
        return float(self._data.get("global", {}).get("baf_offset_cool", 0.5))

    @property
    def baf_offset_heat(self) -> float:
        """FR19: BAF Auto Comfort offset for heating."""
        return float(self._data.get("global", {}).get("baf_offset_heat", -0.5))

    @property
    def baf_link_default(self) -> bool:
        """FR19: BAF linkage enabled by default."""
        return bool(self._data.get("global", {}).get("baf_link_default", True))

    # ======================================================================
    # BRC24Z4B9 — Echo suppression
    # ======================================================================

    @property
    def echo_grace_s(self) -> float:
        """FR20: Echo suppression grace period (seconds)."""
        return float(self._data.get("global", {}).get("echo_grace_s", 5.0))

    # ======================================================================
    # Section 2.1 — System Entity IDs
    # ======================================================================

    @property
    def system_climate(self) -> str:
        """FR1: System climate entity (Faikin)."""
        return self._data.get("system_entities", {}).get(
            "system_climate", "climate.faikinair"
        )

    @property
    def system_power_switch(self) -> str:
        return self._data.get("system_entities", {}).get(
            "system_power_switch", "switch.faikinair_power"
        )

    @property
    def daikin_controller(self) -> str:
        """FR20: BRC24Z4B9 / AirBase climate entity."""
        return self._data.get("system_entities", {}).get(
            "daikin_controller", "climate.daikinap69299"
        )

    @property
    def baf_fan(self) -> str:
        return self._data.get("system_entities", {}).get(
            "baf_fan", "fan.living_room"
        )

    @property
    def baf_auto_comfort(self) -> str:
        return self._data.get("system_entities", {}).get(
            "baf_auto_comfort", "climate.living_room_auto_comfort"
        )

    @property
    def baf_occupancy(self) -> str:
        return self._data.get("system_entities", {}).get(
            "baf_occupancy", "binary_sensor.living_room_occupancy"
        )

    # ======================================================================
    # Section 4.5 — Global Coordination Entity IDs (static)
    # ======================================================================

    MASTER_MODE = "input_select.hatouch_master_mode"
    BAF_LINK_TOGGLE = "input_boolean.hatouch_bigass_link_to_system"
    VERBOSE_TOGGLE = "input_boolean.hatouch_verbose_logging"

    # ======================================================================
    # Solar Boost — Static Entity IDs (Section 4.2 Solar Boost)
    # ======================================================================

    SOLAR_BOOST_ENABLED     = "input_boolean.hatouch_solar_boost_enabled"
    SOLAR_BOOST_STATE       = "sensor.hatouch_solar_boost_state"
    SOLAR_BOOST_SETPOINT    = "sensor.hatouch_solar_boost_setpoint"
    SOLAR_BOOST_AVG_POWER   = "sensor.hatouch_solar_boost_avg_power"

    # ======================================================================
    # Section 4.2 / 4.3 — Zone Definitions
    # ======================================================================

    @property
    def zones(self) -> dict[str, dict]:
        """
        FR21: All zone definitions from JSON.
        Returns dict of zone_key → zone config dict.
        """
        return self._data.get("zones", {})

    def zone_keys(self) -> list[str]:
        """Ordered list of zone keys."""
        return list(self.zones.keys())

    def zone(self, key: str) -> Optional[dict]:
        """Get a single zone config by key."""
        return self.zones.get(key)

    def zone_damper(self, key: str) -> str:
        """Get damper entity for a zone."""
        return self.zones[key]["damper"]

    def zone_sensors(self, key: str) -> list[str]:
        """Get temperature sensor entity IDs for a zone."""
        return self.zones[key].get("sensors", [])

    def zone_fallback(self, key: str) -> str:
        """Get fallback sensor entity for a zone."""
        return self.zones[key].get(
            "fallback_sensor", "sensor.faikinair_inside_temperature"
        )

    def zone_min_reliable(self, key: str) -> int:
        """Get minimum reliable sensor count for a zone."""
        return int(self.zones[key].get("min_reliable_sensors", 1))

    def zone_volume(self, key: str) -> float:
        """Get room volume (m³) for a zone."""
        return float(self.zones[key].get("volume_m3", 0))

    def zone_display_name(self, key: str) -> str:
        """Get display name for a zone."""
        return self.zones[key].get("display_name", key.title())

    def zone_icon(self, key: str) -> str:
        """Get MDI icon for a zone."""
        return self.zones[key].get("icon", "mdi:thermostat")

    def zone_is_multisensor(self, key: str) -> bool:
        """True if zone has more than one sensor linked."""
        return len(self.zone_sensors(key)) > 1

    def zone_window_sensor(self, key: str) -> Optional[str]:
        """Solar Boost: Legacy single window sensor accessor. Returns first sensor or None."""
        sensors = self.zone_window_sensors(key)
        return sensors[0] if sensors else None

    def zone_window_sensors(self, key: str) -> list:
        """Solar Boost: List of door/window binary sensors for this zone (may be empty).

        Supports both new array format ("window_sensors": [...]) and legacy single-string
        format ("window_sensor": "entity_id") so existing zone_config.json files load
        correctly without migration.
        """
        zone = self.zones[key]
        # New array format
        if "window_sensors" in zone:
            val = zone["window_sensors"]
            if isinstance(val, list):
                return [s for s in val if s]  # strip empty strings
            if isinstance(val, str) and val:
                return [val]
            return []
        # Legacy single-string format — transparent upgrade path
        legacy = zone.get("window_sensor")
        if legacy:
            return [legacy]
        return []

    # --- Helper entity ID patterns (Section 4.2) ---

    @staticmethod
    def zone_enabled_entity(key: str) -> str:
        """FR4: Zone enable/disable input_boolean."""
        return f"input_boolean.hatouch_zone_{key}_enabled"

    @staticmethod
    def zone_target_entity(key: str) -> str:
        """FR5: Zone target temperature input_number."""
        return f"input_number.hatouch_zone_{key}_target"

    @staticmethod
    def zone_demand_entity(key: str) -> str:
        """FR6: Zone demand sensor."""
        return f"sensor.hatouch_zone_{key}_demand"

    @staticmethod
    def zone_status_entity(key: str) -> str:
        """Section 4.2: Zone status sensor."""
        return f"sensor.hatouch_zone_{key}_status"

    @staticmethod
    def zone_temp_entity(key: str) -> str:
        """Zone computed temperature sensor (for multi-sensor zones)."""
        return f"sensor.hatouch_zone_{key}_temperature"

    # ======================================================================
    # Reverse maps (for BRC24Z4B9 integration)
    # ======================================================================

    def damper_to_zone_map(self) -> dict[str, str]:
        """FR20: Reverse map damper entity → zone key."""
        return {cfg["damper"]: key for key, cfg in self.zones.items()}

    # ======================================================================
    # Zone CRUD (FR21 — Admin Panel)
    # ======================================================================

    def add_zone(self, key: str, config: dict) -> None:
        """Add a new zone. Caller must restart HA for helpers."""
        if key in self.zones:
            raise ValueError(f"Zone '{key}' already exists")
        self._data.setdefault("zones", {})[key] = config
        self.save()

    def update_zone(self, key: str, config: dict) -> None:
        """Update an existing zone's configuration."""
        if key not in self.zones:
            raise ValueError(f"Zone '{key}' does not exist")
        self._data["zones"][key].update(config)
        self.save()

    def delete_zone(self, key: str) -> None:
        """Delete a zone. Caller must restart HA for cleanup."""
        if key not in self.zones:
            raise ValueError(f"Zone '{key}' does not exist")
        del self._data["zones"][key]
        self.save()

    def update_global(self, key: str, value: Any) -> None:
        """Update a global setting. Takes effect immediately."""
        self._data.setdefault("global", {})[key] = value
        self.save()

    # ======================================================================
    # Solar Boost — Section 9 Configuration Parameters
    # ======================================================================

    def _sb(self) -> dict:
        """Internal: return solar_boost config block, initialising if absent."""
        return self._data.setdefault("solar_boost", {})

    # --- Enphase sensor entities ---

    @property
    def sb_production_sensor(self) -> str:
        """Solar Boost: Real-time solar production entity (kW)."""
        return self._sb().get(
            "production_sensor",
            "sensor.envoy_122324113742_current_power_production"
        )

    @property
    def sb_net_consumption_sensor(self) -> str:
        """Solar Boost: Net household consumption entity (kW) — primary power guard."""
        return self._sb().get(
            "net_consumption_sensor",
            "sensor.envoy_122324113742_current_net_power_consumption"
        )

    @property
    def sb_battery_soc_sensor(self) -> str:
        """Solar Boost: Battery state of charge entity (%)."""
        return self._sb().get(
            "battery_soc_sensor",
            "sensor.envoy_122324113742_total_battery_percentage"
        )

    @property
    def sb_battery_power_sensor(self) -> str:
        """Solar Boost: Battery charge/discharge power entity (W) — secondary guard."""
        return self._sb().get(
            "battery_power_sensor",
            "sensor.enphase_cloud_current_battery_power"
        )

    # --- Activation thresholds ---

    @property
    def sb_battery_soc_threshold(self) -> float:
        """Solar Boost: Minimum battery SoC (%) to allow activation."""
        return float(self._sb().get("battery_soc_threshold", 90.0))

    @sb_battery_soc_threshold.setter
    def sb_battery_soc_threshold(self, value: float):
        self._sb()["battery_soc_threshold"] = value
        self.save()

    @property
    def sb_production_threshold_kw(self) -> float:
        """Solar Boost: Minimum solar production (kW, 5-min avg) to allow activation."""
        return float(self._sb().get("production_threshold_kw", 2.5))

    @sb_production_threshold_kw.setter
    def sb_production_threshold_kw(self, value: float):
        self._sb()["production_threshold_kw"] = value
        self.save()

    @property
    def sb_net_consumption_threshold_w(self) -> float:
        """Solar Boost: Maximum net consumption (W) considered 'within budget'."""
        return float(self._sb().get("net_consumption_threshold_w", 200.0))

    @sb_net_consumption_threshold_w.setter
    def sb_net_consumption_threshold_w(self, value: float):
        self._sb()["net_consumption_threshold_w"] = value
        self.save()

    @property
    def sb_battery_discharging_threshold_kw(self) -> float:
        """Solar Boost: Battery kW above this = discharging. Positive = discharging on this system."""
        return float(self._sb().get("battery_discharging_threshold_kw", 0.1))

    @sb_battery_discharging_threshold_kw.setter
    def sb_battery_discharging_threshold_kw(self, value: float):
        self._sb()["battery_discharging_threshold_kw"] = value
        self.save()

    @property
    def sb_max_temp_delta(self) -> float:
        """Solar Boost: Maximum zone delta (°C) from setpoint allowed for activation."""
        return float(self._sb().get("max_temp_delta", 6.0))

    @sb_max_temp_delta.setter
    def sb_max_temp_delta(self, value: float):
        self._sb()["max_temp_delta"] = value
        self.save()

    # --- Time window ---

    @property
    def sb_time_window_start(self) -> float:
        """Solar Boost: Activation window start (decimal hour, e.g. 9.5 = 09:30)."""
        return float(self._sb().get("time_window_start", 9))

    @sb_time_window_start.setter
    def sb_time_window_start(self, value: float):
        self._sb()["time_window_start"] = value
        self.save()

    @property
    def sb_time_window_end(self) -> float:
        """Solar Boost: Activation window end (decimal hour, e.g. 15.5 = 15:30, exclusive)."""
        return float(self._sb().get("time_window_end", 16))

    @sb_time_window_end.setter
    def sb_time_window_end(self, value: float):
        self._sb()["time_window_end"] = value
        self.save()

    # --- Step and timing ---

    @property
    def sb_step_size(self) -> float:
        """Solar Boost: Setpoint step size (°C) per check interval."""
        return float(self._sb().get("step_size", 0.5))

    @sb_step_size.setter
    def sb_step_size(self, value: float):
        self._sb()["step_size"] = value
        self.save()

    @property
    def sb_check_interval_s(self) -> int:
        """Solar Boost: Check interval in seconds (default 120 — 2x 64s sensor cycle)."""
        return int(self._sb().get("check_interval_s", 120))

    @sb_check_interval_s.setter
    def sb_check_interval_s(self, value: int):
        self._sb()["check_interval_s"] = value
        self.save()

    @property
    def sb_rolling_window_s(self) -> int:
        """Solar Boost: Rolling average window in seconds (default 600 = 10 min)."""
        return int(self._sb().get("rolling_window_s", 600))

    @sb_rolling_window_s.setter
    def sb_rolling_window_s(self, value: int):
        self._sb()["rolling_window_s"] = value
        self.save()

    @property
    def sb_overrun_shutdown_count(self) -> int:
        """Solar Boost: Consecutive overrun checks before shutdown (default 3 = ~6 min)."""
        return int(self._sb().get("overrun_shutdown_count", 3))

    @sb_overrun_shutdown_count.setter
    def sb_overrun_shutdown_count(self, value: int):
        self._sb()["overrun_shutdown_count"] = value
        self.save()

    # --- Lockout and back-off ---

    @property
    def sb_lockout_s(self) -> int:
        """Solar Boost: Lockout period after shutdown (seconds, default 1800 = 30 min)."""
        return int(self._sb().get("lockout_s", 1800))

    @sb_lockout_s.setter
    def sb_lockout_s(self, value: int):
        self._sb()["lockout_s"] = value
        self.save()

    @property
    def sb_backoff_s(self) -> int:
        """Solar Boost: Extended back-off after repeated manual offs (seconds, default 3600)."""
        return int(self._sb().get("backoff_s", 3600))

    @sb_backoff_s.setter
    def sb_backoff_s(self, value: int):
        self._sb()["backoff_s"] = value
        self.save()

    @property
    def sb_backoff_trigger_count(self) -> int:
        """Solar Boost: Manual offs within window before extended back-off (default 3)."""
        return int(self._sb().get("backoff_trigger_count", 3))

    @sb_backoff_trigger_count.setter
    def sb_backoff_trigger_count(self, value: int):
        self._sb()["backoff_trigger_count"] = value
        self.save()

    @property
    def sb_backoff_window_s(self) -> int:
        """Solar Boost: Window over which manual offs are counted (seconds, default 1800)."""
        return int(self._sb().get("backoff_window_s", 1800))

    @sb_backoff_window_s.setter
    def sb_backoff_window_s(self, value: int):
        self._sb()["backoff_window_s"] = value
        self.save()
