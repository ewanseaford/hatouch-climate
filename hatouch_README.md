# HATouch — Custom Climate Control System

A hands-on Home Assistant automation project implementing AirTouch 5-style ducted climate control with zone dampers, solar energy optimization, and intelligent demand-driven HVAC coordination.

**Status:** Active development (v7.1 coordinator / v1.2 solar boost)

## Working With Claude

## Before Each Session

**Claude's job:**
1. Read latest code from GitHub (Project Knowledge synced)
2. Check current system state from HA (MCP connection to 192.168.1.9)
3. Review code changes before deployment
4. Write HANDOFF document after session

**Ewan's job:**
1. Tell Claude what needs fixing or testing
2. Turn system on/off as needed
3. Test proposals on the Pi
4. Provide feedback

## Claude's Data Sources

**Before session starts, Claude checks:**
- **GitHub:** https://github.com/ewanseaford/hatouch-climate (linked to Project Knowledge)
- **Home Assistant:** MCP connection to 192.168.1.9:8123
  - Live entity states (zones, temps, demands, setpoints)
  - System logs and diagnostics
  - AppDaemon status



---

## System Overview

### Hardware
- **HVAC:** Daikin reverse-cycle ducted system (AP69299)
- **Controller:** Faikin ESP32 (MQTT via BRC24Z4B9 wired controller)
- **Zones:** 7 damper-controlled zones (Master, Lottie, Saxon, Pixie, Family, Living, Study)
- **Sensors:** SONOFF Zigbee temperature sensors per zone
- **Solar/Battery:** Enphase Envoy IQ battery monitoring
- **Ceiling Fan:** Big Ass Fans Haiku with Auto Comfort link
- **Platform:** Home Assistant OS on Raspberry Pi 5, AppDaemon for automation logic

### Key Features
- **Demand-driven operation** — zones vote, coordinator decides heating/cooling/off
- **Solar boost** — exploits solar generation + battery state to maximize cheap cooling
- **Hysteresis logic** — prevents short-cycling, balances comfort vs efficiency
- **Dashboard** — Lovelace UI with Mushroom cards, zone sliders, solar state display
- **Eco mode** — (designed, not yet deployed) gradual setpoint reduction for efficiency

---

## Project Structure

```
hatouch/
├── hatouch_coordinator.py      # Main AppDaemon app — zone logic, mode selection, setpoint control
├── hatouch_solar_boost.py      # Solar boost automation — battery/generation monitoring
├── hatouch_admin.py            # Admin panel API server (port 5050)
├── hatouch_admin.html          # Admin UI (Mushroom + CSS grid layout)
├── hatouch_config.py           # Configuration constants
├── zone_config.json            # Zone definitions (single source of truth)
├── apps.yaml                   # AppDaemon app configuration
├── HATouch.yaml                # Main automation & helper definitions
├── hatouch_dashboard.yaml       # Lovelace dashboard
├── HANDOFF_DDMMYY.md           # Session handoff (current state, known issues, next steps)
├── DEPLOY.md                   # Deployment instructions
└── README.md                   # This file
```
Source code BLOB url's

https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/hatouch_config.py https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/hatouch_admin.py https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/DEPLOY.md 
https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/apps.yaml 
https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/hatouch_admin.py https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/hatouch_coordinator.py https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/hatouch_solar_boost.py https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch/zone_config.json
https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch_dashboard.yaml
https://github.com/ewanseaford/hatouch-climate/blob/main/hatouch_admin.html
https://github.com/ewanseaford/hatouch-climate/blob/main/HATouch.yaml

---

## Current Issues & Backlog

### Active Issues
- **Bedroom sleep-mode floor setpoint collapse** (v7.1)
  - Saxon/Lottie low setpoints (21.5°C) pull floor down, preventing daytime boost
  - Design issue in `_calc_floor_setpoint` — needs zone-in-hysteresis exclusion
  - Options A–F documented in HANDOFF

### Parked Features
- **Coordinator verbose logging redesign** — suppress repeats, source attribution, rotating file
- **Admin panel guardrails** — three-tier threshold validation (green/yellow/red)
- **Eco mode** — approach 1 selected (shadow setpoint override)
- **Fan speed inline control** — more-info dialog is current compromise
- **Live setpoint dragging** — slider shows `current → target` after release

### Known Workarounds
- **Fan mode case:** Faikin requires `"Auto"` not `"auto"` (fixed via sed)
- **Zone voting flaw:** Cooler bedrooms can vote heating on warm afternoons (Option D+F redesign pending)
- **Duplicate imports:** Rare syntax errors in AppDaemon deployments (fixed via sed)

---

## Setup & Deployment

### Prerequisites
1. Home Assistant OS running on Raspberry Pi (or similar)
2. AppDaemon add-on installed and configured
3. Faikin ESP32 integrated (MQTT climate entity: `climate.faikinair`)
4. SONOFF Zigbee temperature sensors (pattern: `sensor.{zone}_temp_temperature`)
5. Enphase Envoy integration (solar/battery data)

### Installation
1. Clone this repo to a local machine
2. Copy files to your Pi:
   ```bash
   scp -r hatouch/ pi@192.168.1.9:/config/apps/
   scp hatouch_dashboard.yaml pi@192.168.1.9:/config/lovelace/
   ```
3. Update `zone_config.json` with your zone names and damper entity IDs
4. Restart AppDaemon in HA: Settings → Add-ons → AppDaemon → Restart
5. Check logs at `http://192.168.1.9:5050` (AppDaemon web UI)

### For Updates
- See `DEPLOY.md` for surgical fix instructions (sed commands preferred)
- Always commit changes before testing
- Use `HANDOFF_DDMMYY.md` to track state between sessions

---

## How It Works

### Coordinator Logic (v7.1)
1. **Zone Demand Calculation** (FR6)
   - Each zone: is `current_temp` outside `[target - hysteresis, target + hysteresis]`?
   - Demand: `heating` / `cooling` / `off`

2. **System Mode Selection** (FR7)
   - Count heating vs cooling demands
   - If tied: stay in current mode (hysteresis)
   - Otherwise: switch to majority demand

3. **Floor Setpoint Calculation** (FR8)
   - **Heating:** max of all zone targets (satisfy the coldest zone)
   - **Cooling:** min of all zone targets (satisfy the hottest zone)
   - **Issue:** Bedroom sleep-mode setpoints (21.5°C) dominate, collapsing boost window

4. **Zone Dampers** (FR9)
   - Binary: open (demand met) or closed (hold at current)
   - Coordinator sets `switch.daikinap69299_{zone}` based on demand vs floor setpoint

### Solar Boost Logic (v1.2)
1. **Rolling Average Power** (fixed v1.2)
   - Battery: 60s rolling window (prevent IQ regulation spikes)
   - Consumption: same pattern for smooth comparison
2. **Boost Activation**
   - Active only if: generation + battery discharge > consumption + headroom
   - Locked for 3 min after compressor shutdown (manufacturer guidance)
3. **Setpoint Override**
   - Temporary lower setpoint to increase cooling demand
   - Reverts when power budget exhausted

---

## Configuration

### `zone_config.json` (single source of truth)
Defines all zones. Example:
```json
{
  "zones": {
    "master": {
      "friendly_name": "Master Bedroom",
      "damper_entity": "switch.daikinair_master",
      "temp_sensor": "sensor.master_temp_temperature",
      "default_target": 22.0,
      "hysteresis": 0.5
    }
  },
  "system": {
    "floor_setpoint_modes": ["heating", "cooling"],
    "lockout_duration_sec": 180
  }
}
```

### AppDaemon Config (`apps.yaml`)
```yaml
hatouch_coordinator:
  class: HaTouchCoordinator
  module: hatouch_coordinator
  log_level: INFO

hatouch_solar_boost:
  class: HaTouchSolarBoost
  module: hatouch_solar_boost
  log_level: INFO
```

---

## Troubleshooting

### System Won't Turn On
1. Check: `input_select.hatouch_master_mode` is not `off`
2. Check: At least one zone has demand (temp outside hysteresis)
3. Check: AppDaemon logs at `http://192.168.1.9:5050/api/appdaemon/logs`

### Solar Boost Stuck in "Locked"
1. Normal behavior: locks for 3 min after compressor shutdown
2. Check: `sensor.hatouch_solar_boost_state` for reason in attributes
3. Manual reset: Call `input_boolean.toggle` on `hatouch_solar_boost_enabled`

### Zone Not Responding
1. Check Zigbee sensor: `sensor.{zone}_temp_temperature` state
2. If unavailable: re-pair in Zigbee2MQTT dashboard
3. Check damper switch: `switch.daikinap69299_{zone}` (manual override possible)

### Verbose Logging
Enable at runtime:
```
Settings → Helpers → input_boolean.hatouch_verbose_logging → Toggle On
```
Logs appear at `http://192.168.1.9:5050` and `/config/appdaemon/logs/`

---

## Development Workflow

### Before Each Session
1. Export latest from HA: Settings → System → Diagnostics → Download
2. Attach: `HANDOFF_DDMMYY.md` (from previous session)
3. Pull latest from GitHub

### After Each Session
1. Commit changes:
   ```bash
   git add hatouch_*.py zone_config.json HATouch.yaml hatouch_dashboard.yaml
   git commit -m "Brief description of change (e.g., 'Fix zone-voting floor setpoint collapse')"
   git push
   ```
2. Write `HANDOFF_DDMMYY.md` with:
   - What changed (file, line, why)
   - What works / what's broken
   - Next steps & parked options
   - Any code review notes

---

## Claude Session & Deployment Guardrails
Detailed session workflow, source-of-truth rules, and strict deployment steps are defined in `CLAUDE.md` (also committed to this repo).  
Always follow the guardrails in `CLAUDE.md` when working with Claude.

---

## Key Design Decisions

- **Zone config in JSON:** Survives code redeployments, easy to edit via UI
- **AppDaemon over HA automations:** Better for complex state machines, easier to debug
- **Hysteresis logic:** Prevents oscillation, respects user comfort (not just efficiency)
- **Solar boost as separate app:** Cleanly decoupled from main coordinator
- **Admin HTML panel:** Avoids Lovelace card complexity, easier to debug network issues

---

## References

- **Functional Design:** `HATouch_Functional_Design_v7_1.docx` (detailed FR1–FR15)
- **Solar Boost Spec:** `HATouch_SolarBoost_Spec_v1_0.docx`
- **FAQ:** `climate_faq.md`

---

## Contact & Support

Issues / feature requests → GitHub Issues  
Code review / design discussions → HANDOFF handoff docs (session-based)

---

**Last updated:** 2026-04-18  
**Current version:** Coordinator v7.1 / Solar Boost v1.2  
**Maintainer:** Ewan Seaford
