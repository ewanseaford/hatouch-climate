"""
HATouch Admin Panel — v7.1
===================================
FR21: JSON API endpoints for zone CRUD, sensor discovery, settings,
      HA helper toggles, YAML generation, v6 cleanup, and solar boost config.

HTML UI served from: http://<ha-ip>:5050/local/hatouch_admin.html

API endpoints:
  /api/appdaemon/hatouch_api_config        — GET/POST global settings
  /api/appdaemon/hatouch_api_zones         — GET all zones
  /api/appdaemon/hatouch_api_zone          — POST zone CRUD
  /api/appdaemon/hatouch_api_sensors       — GET auto-discovered temp sensors
  /api/appdaemon/hatouch_api_switches      — GET auto-discovered damper switches
  /api/appdaemon/hatouch_api_binsensors    — GET auto-discovered binary sensors (window)
  /api/appdaemon/hatouch_api_generate      — GET generated HA package YAML
  /api/appdaemon/hatouch_api_toggles       — GET verbose/BAF/solar boost toggle states
  /api/appdaemon/hatouch_api_toggle        — POST set verbose/BAF/solar boost toggle
  /api/appdaemon/hatouch_api_cleanup       — POST remove orphaned v6 entities
  /api/appdaemon/hatouch_api_solar_boost   — GET/POST solar boost config
"""

from __future__ import annotations

import appdaemon.plugins.hass.hassapi as hass
import json
import sys
import os

_this_dir = os.path.dirname(os.path.abspath(__file__))
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)

from hatouch_config import HATouchConfig, HYSTERESIS_OPTIONS


class HATouchAdmin(hass.Hass):
    """FR21: API backend for HATouch admin panel."""

    def initialize(self):
        self.log("HATouch Admin v7.1 — registering API endpoints")
        self.cfg = HATouchConfig()

        self.register_endpoint(self._api_config, "hatouch_api_config")
        self.register_endpoint(self._api_zones, "hatouch_api_zones")
        self.register_endpoint(self._api_zone, "hatouch_api_zone")
        self.register_endpoint(self._api_sensors, "hatouch_api_sensors")
        self.register_endpoint(self._api_switches, "hatouch_api_switches")
        self.register_endpoint(self._api_binsensors, "hatouch_api_binsensors")
        self.register_endpoint(self._api_generate, "hatouch_api_generate")
        self.register_endpoint(self._api_toggles, "hatouch_api_toggles")
        self.register_endpoint(self._api_toggle, "hatouch_api_toggle")
        self.register_endpoint(self._api_cleanup, "hatouch_api_cleanup")
        self.register_endpoint(self._api_solar_boost, "hatouch_api_solar_boost")

        self.log("Admin API ready — UI at http://<ha-ip>:5050/local/hatouch_admin.html")

    # ==================================================================
    # API: Global Config
    # ==================================================================

    def _api_config(self, data, kwargs):
        if isinstance(data, dict) and data.get("method") == "POST":
            body = data.get("body", {})
            if isinstance(body, str):
                body = json.loads(body)
            for key, val in body.items():
                if key == "hysteresis":
                    self.cfg.hysteresis = float(val)
                elif key in ("min_open_volume_m3", "transition_delay_s", "echo_grace_s"):
                    self.cfg.update_global(key, float(val) if "." in str(val) else int(val))
            self.cfg.save()
            return {"status": "ok"}, 200
        self.cfg.load()
        return json.dumps(self.cfg.raw.get("global", {})), 200

    # ==================================================================
    # API: Zone List
    # ==================================================================

    def _api_zones(self, data, kwargs):
        self.cfg.load()
        return json.dumps(self.cfg.raw.get("zones", {})), 200

    # ==================================================================
    # API: Single Zone CRUD
    # ==================================================================

    def _api_zone(self, data, kwargs):
        if not isinstance(data, dict):
            return {"error": "Invalid request"}, 400
        body = data.get("body", {})
        if isinstance(body, str):
            body = json.loads(body)
        action = body.get("action", "get")
        key = body.get("key", "")

        if action == "create":
            try:
                self.cfg.add_zone(key, body.get("config", {}))
                return {"status": "ok", "message": "Zone '%s' created. Restart HA to apply." % key}, 200
            except ValueError as e:
                return {"error": str(e)}, 400
        elif action == "update":
            try:
                self.cfg.update_zone(key, body.get("config", {}))
                return {"status": "ok", "message": "Zone '%s' updated." % key}, 200
            except ValueError as e:
                return {"error": str(e)}, 400
        elif action == "delete":
            try:
                self.cfg.delete_zone(key)
                return {"status": "ok", "message": "Zone '%s' deleted. Restart HA to apply." % key}, 200
            except ValueError as e:
                return {"error": str(e)}, 400
        return {"error": "Unknown action"}, 400

    # ==================================================================
    # API: Auto-discover temperature sensors
    # ==================================================================

    def _api_sensors(self, data, kwargs):
        all_entities = self.get_state()
        sensors = []
        for eid, state in all_entities.items():
            if not eid.startswith("sensor."):
                continue
            attrs = state.get("attributes", {}) if isinstance(state, dict) else {}
            dc = attrs.get("device_class", "")
            uom = attrs.get("unit_of_measurement", "")
            if dc == "temperature" or uom in ("\u00b0C", "\u00b0F"):
                sensors.append({
                    "entity_id": eid,
                    "friendly_name": attrs.get("friendly_name", eid),
                    "state": state.get("state", "unknown") if isinstance(state, dict) else str(state),
                })
        sensors.sort(key=lambda x: x["entity_id"])
        return json.dumps(sensors), 200

    # ==================================================================
    # API: Auto-discover damper switches
    # ==================================================================

    def _api_switches(self, data, kwargs):
        all_entities = self.get_state()
        switches = []
        for eid, state in all_entities.items():
            if eid.startswith("switch.daikinap69299_") and not eid.endswith("_power"):
                attrs = state.get("attributes", {}) if isinstance(state, dict) else {}
                switches.append({
                    "entity_id": eid,
                    "friendly_name": attrs.get("friendly_name", eid),
                    "state": state.get("state", "unknown") if isinstance(state, dict) else str(state),
                })
        switches.sort(key=lambda x: x["entity_id"])
        return json.dumps(switches), 200

    # ==================================================================
    # API: Auto-discover binary sensors (window/door sensors)
    # ==================================================================

    def _api_binsensors(self, data, kwargs):
        """Return all binary sensors suitable for window/door detection."""
        all_entities = self.get_state()
        sensors = []
        for eid, state in all_entities.items():
            if not eid.startswith("binary_sensor."):
                continue
            attrs = state.get("attributes", {}) if isinstance(state, dict) else {}
            dc = attrs.get("device_class", "")
            # Include door, window, opening, and generic binary sensors
            if dc in ("door", "window", "opening", "") or dc is None:
                sensors.append({
                    "entity_id": eid,
                    "friendly_name": attrs.get("friendly_name", eid),
                    "device_class": dc,
                    "state": state.get("state", "unknown") if isinstance(state, dict) else str(state),
                })
        sensors.sort(key=lambda x: x["entity_id"])
        return json.dumps(sensors), 200

    # ==================================================================
    # API: Toggle states
    # ==================================================================

    def _api_toggles(self, data, kwargs):
        verbose = self.get_state("input_boolean.hatouch_verbose_logging") or "off"
        baf = self.get_state("input_boolean.hatouch_bigass_link_to_system") or "off"
        solar_boost = self.get_state("input_boolean.hatouch_solar_boost_enabled") or "off"
        return json.dumps({
            "verbose": verbose,
            "baf_link": baf,
            "solar_boost": solar_boost,
        }), 200

    def _api_toggle(self, data, kwargs):
        if not isinstance(data, dict):
            return {"error": "Invalid request"}, 400
        body = data.get("body", {})
        if isinstance(body, str):
            body = json.loads(body)
        entity = body.get("entity", "")
        state = body.get("state", "off")

        entity_map = {
            "verbose": "input_boolean.hatouch_verbose_logging",
            "baf_link": "input_boolean.hatouch_bigass_link_to_system",
            "solar_boost": "input_boolean.hatouch_solar_boost_enabled",
        }
        eid = entity_map.get(entity)
        if not eid:
            return {"error": "Unknown toggle: %s" % entity}, 400

        svc = "input_boolean/turn_on" if state == "on" else "input_boolean/turn_off"
        self.call_service(svc, entity_id=eid)
        self.log("Admin: %s -> %s" % (eid, state))
        return {"status": "ok"}, 200

    # ==================================================================
    # API: Solar Boost Config GET/POST
    # ==================================================================

    def _api_solar_boost(self, data, kwargs):
        """GET solar boost config or POST to update it."""
        if isinstance(data, dict) and data.get("method") == "POST":
            body = data.get("body", {})
            if isinstance(body, str):
                body = json.loads(body)
            self.cfg.load()
            sb = self.cfg._data.setdefault("solar_boost", {})

            # String fields (entity IDs)
            for key in ("production_sensor", "net_consumption_sensor",
                        "battery_soc_sensor", "battery_power_sensor"):
                if key in body:
                    sb[key] = str(body[key])

            # Float fields (includes time window — supports half-hour granularity)
            for key in ("battery_soc_threshold", "production_threshold_kw",
                        "net_consumption_threshold_w", "battery_discharging_threshold_kw",
                        "max_temp_delta", "step_size",
                        "time_window_start", "time_window_end"):
                if key in body:
                    sb[key] = float(body[key])

            # Integer fields
            for key in ("check_interval_s", "rolling_window_s", "overrun_shutdown_count",
                        "lockout_s", "backoff_s", "backoff_trigger_count", "backoff_window_s"):
                if key in body:
                    sb[key] = int(body[key])

            self.cfg.save()
            self.log("Admin: solar boost config updated")
            return {"status": "ok", "message": "Solar boost config saved."}, 200

        # GET — return current solar boost config
        self.cfg.load()
        return json.dumps(self.cfg.raw.get("solar_boost", {})), 200

    # ==================================================================
    # API: Cleanup orphaned v6 entities
    # ==================================================================

    def _api_cleanup(self, data, kwargs):
        removed = []
        v6_patterns = [
            "input_boolean.hatouch_zone_enabled_",
            "input_number.hatouch_zone_target_",
            "sensor.hatouch_zone_temp_",
        ]
        all_entities = self.get_state()
        for eid in list(all_entities.keys()):
            for pat in v6_patterns:
                if pat in eid:
                    try:
                        self.call_service("homeassistant/remove_entity", entity_id=eid)
                        removed.append(eid)
                    except Exception:
                        pass
        return {"status": "ok", "removed": removed,
                "message": "Removed %d orphaned entities." % len(removed)}, 200

    # ==================================================================
    # API: Generate HA Package YAML
    # ==================================================================

    def _api_generate(self, data, kwargs):
        self.cfg.load()
        yaml_content = self._generate_package_yaml()
        return {"status": "ok", "yaml": yaml_content,
                "message": "Copy to packages/hatouch.yaml and restart HA."}, 200

    def _generate_package_yaml(self) -> str:
        """FR21: Generate hatouch.yaml package — helpers, templates, scenes, automations."""
        zones = self.cfg.zones
        lines = [
            "# ==========================================================================",
            "# HATouch v7.1 — HA Package (auto-generated from zone_config.json)",
            "# DO NOT EDIT MANUALLY — regenerate from admin panel after zone changes",
            "# ==========================================================================",
            "",
            "hatouch:",
            "",
            "  # --- Input Select ---",
            "  input_select:",
            "    hatouch_master_mode:",
            '      name: "HATouch Master Mode"',
            "      icon: mdi:hvac",
            "      options:",
            '        - "off"',
            '        - "cooling"',
            '        - "heating"',
            '        - "auto"',
            '        - "dry"',
            '        - "fan_only"',
            '      initial: "off"',
            "",
            "  # --- Input Booleans ---",
            "  input_boolean:",
        ]

        for zk, zcfg in zones.items():
            dn = zcfg.get("display_name", zk.title())
            ic = zcfg.get("icon", "mdi:thermostat")
            lines += [
                "    hatouch_zone_%s_enabled:" % zk,
                '      name: "%s Zone"' % dn,
                "      icon: %s" % ic,
                "",
            ]

        lines += [
            "    hatouch_bigass_link_to_system:",
            '      name: "Link BAF to System"',
            "      icon: mdi:fan-auto",
            "",
            "    hatouch_verbose_logging:",
            '      name: "HATouch Verbose Logging"',
            "      icon: mdi:text-box-search-outline",
            "",
            "    # Solar Boost — feature enable/disable toggle",
            "    hatouch_solar_boost_enabled:",
            '      name: "Solar Boost Enabled"',
            "      icon: mdi:solar-power",
            "",
            "  # --- Input Numbers ---",
            "  input_number:",
        ]

        for zk, zcfg in zones.items():
            dn = zcfg.get("display_name", zk.title())
            lines += [
                "    hatouch_zone_%s_target:" % zk,
                '      name: "%s Target Temp"' % dn,
                "      icon: mdi:thermometer",
                "      min: 16",
                "      max: 32",
                "      step: 0.5",
                '      unit_of_measurement: "\u00b0C"',
                "      mode: slider",
                "",
            ]

        lines += [
            "  # --- Template Sensors ---",
            "  template:",
            "    - sensor:",
            '        - name: "HATouch Mode Display"',
            "          unique_id: hatouch_mode_display",
            "          icon: mdi:hvac",
            "          state: >",
            "            {% set status = states('sensor.hatouch_system_status') %}",
            "            {% set mode = states('input_select.hatouch_master_mode') %}",
            "            {% set auto_resolved = state_attr('sensor.hatouch_system_status', 'auto_resolved') %}",
            "            {% if status == 'solar_boost' %}",
            "              Solar Boost",
            "            {% elif mode == 'auto' and auto_resolved %}",
            "              Auto ({{ auto_resolved | title }})",
            "            {% else %}",
            "              {{ mode | title }}",
            "            {% endif %}",
            "",
            '        - name: "HATouch Dashboard Summary"',
            "          unique_id: hatouch_dashboard_summary",
            "          icon: mdi:view-dashboard",
            "          state: >",
            "            {% set status = states('sensor.hatouch_system_status') %}",
            "            {% set demand = states('sensor.hatouch_system_demand') %}",
            "            {% set zones = states('sensor.hatouch_open_zones') %}",
            "            {% set boost_sp = states('sensor.hatouch_solar_boost_setpoint') %}",
            "            {% if status == 'faulted' %}FAULT",
            "            {% elif status == 'solar_boost' %}Solar Boost \u2014 {{ boost_sp }}\u00b0C \u2014 {{ zones }} zone(s)",
            "            {% elif status == 'off' %}System Off",
            "            {% elif demand == 'on' %}Running \u2014 {{ zones }} zone(s) open",
            "            {% else %}Idle{% endif %}",
            "",
            '        - name: "HATouch Solar Boost Display"',
            "          unique_id: hatouch_solar_boost_display",
            "          icon: mdi:solar-power",
            "          state: >",
            "            {% set s = states('sensor.hatouch_solar_boost_state') %}",
            "            {% if s == 'monitoring' %}Monitoring",
            "            {% elif s == 'holding' %}Holding",
            "            {% elif s == 'starting' %}Starting",
            "            {% elif s == 'shutdown' %}Shutdown",
            "            {% else %}Inactive{% endif %}",
            "",
        ]

        lines += [
            "  # --- Scenes (FR16) ---",
            "  scene:",
        ]
        scene_defs = [
            ("hatouch_scene_day", "HATouch Day", "mdi:weather-sunny", "auto",
             list(zones.keys()), "23.0"),
            ("hatouch_scene_night", "HATouch Night", "mdi:weather-night", "auto",
             [z for z in zones if z not in ("study", "family")], "21.0"),
            ("hatouch_scene_away", "HATouch Away", "mdi:home-export-outline", "auto",
             ["family"] if "family" in zones else [], "25.0"),
            ("hatouch_scene_off", "HATouch Off", "mdi:power-off", "off", [], "22.0"),
        ]
        for scene_id, scene_name, scene_icon, scene_mode, enabled_zones, default_target in scene_defs:
            lines += [
                "    - id: %s" % scene_id,
                '      name: "%s"' % scene_name,
                "      icon: %s" % scene_icon,
                "      entities:",
                "        input_select.hatouch_master_mode:",
                '          state: "%s"' % scene_mode,
            ]
            for zk in zones:
                state = "on" if zk in enabled_zones else "off"
                lines.append("        input_boolean.hatouch_zone_%s_enabled:" % zk)
                lines.append('          state: "%s"' % state)
            if scene_id != "hatouch_scene_off":
                lines.append("        input_boolean.hatouch_bigass_link_to_system:")
                baf_state = "on" if scene_mode != "off" and "family" in enabled_zones else "off"
                lines.append('          state: "%s"' % baf_state)
            for zk in zones:
                if zk in enabled_zones:
                    lines.append("        input_number.hatouch_zone_%s_target:" % zk)
                    lines.append('          state: "%s"' % default_target)
            lines.append("")

        lines += [
            "  # --- Scheduling Automations (FR17) ---",
            "  automation:",
            "    - id: hatouch_schedule_day",
            '      alias: "HATouch Schedule \u2014 Day"',
            "      trigger:",
            "        - platform: time",
            '          at: "06:30:00"',
            "      condition:",
            "        - condition: not",
            "          conditions:",
            "            - condition: state",
            "              entity_id: input_select.hatouch_master_mode",
            '              state: "off"',
            "      action:",
            "        - action: scene.turn_on",
            "          target:",
            "            entity_id: scene.hatouch_scene_day",
            "",
            "    - id: hatouch_schedule_night",
            '      alias: "HATouch Schedule \u2014 Night"',
            "      trigger:",
            "        - platform: time",
            '          at: "21:30:00"',
            "      condition:",
            "        - condition: not",
            "          conditions:",
            "            - condition: state",
            "              entity_id: input_select.hatouch_master_mode",
            '              state: "off"',
            "      action:",
            "        - action: scene.turn_on",
            "          target:",
            "            entity_id: scene.hatouch_scene_night",
        ]

        return "\n".join(lines)
