# HATouch v7.0 — Deployment Instructions

## What's in this folder

| File | Purpose |
|------|---------|
| `apps.yaml` | AppDaemon app registration (replaces your existing apps.yaml) |
| `hatouch_config.py` | Configuration loader — reads zone_config.json |
| `hatouch_coordinator.py` | v7 coordinator — demand logic, dampers, BAF, BRC24Z4B9 |
| `hatouch_admin.py` | Admin panel — web UI served by AppDaemon |
| `zone_config.json` | Zone definitions — the single source of truth |

## What was wrong before

Your project files had **mismatched filenames** — the v7 code existed but was saved
under wrong names (e.g. the coordinator was in `rollback.sh`, the config loader was in
`migrate_v6_to_v7.sh`). The old v6 coordinator was still in `hatouch_coordinator.py`.

The admin panel HTML also had **broken JavaScript escape sequences** — `\\'` was
double-escaped in Python string literals, causing the zone Edit/Delete buttons and
sensor picker to crash the browser's JS engine. This has been fixed by using
`addEventListener` instead of inline `onclick` handlers with escaped quotes.

## Deployment Steps

### Step 1 — Back up your current apps folder
```bash
cp -r /config/apps /config/apps_backup_$(date +%Y%m%d)
```

### Step 2 — Copy ALL 5 files to /config/apps/
```
/config/apps/
├── apps.yaml
├── hatouch_config.py
├── hatouch_coordinator.py
├── hatouch_admin.py
└── zone_config.json
```

**Important:** Remove or rename the old files. There should be NO `hatouch_config.py`
with the old `ZONES = {...}` dict-based config. The new `hatouch_config.py` uses
`HATouchConfig` class that reads from `zone_config.json`.

### Step 3 — Restart AppDaemon
Go to **Settings → Add-ons → AppDaemon → Restart**

### Step 4 — Check the log
In the AppDaemon add-on, click **Log** and look for:
```
INFO hatouch_coordinator: HATouch Coordinator v7.0 — initialising
INFO hatouch_coordinator: Loaded 6 zones from config
INFO hatouch_admin: HATouch Admin Panel v7.0 — initialising
INFO hatouch_admin: Admin panel ready — browse to /api/appdaemon/hatouch_admin
```

### Step 5 — Open the admin panel
Browse to:
```
http://192.168.1.9:5050/api/appdaemon/hatouch_admin
```

Since `admin_auth_required` is set to `false` in zone_config.json, you'll skip the
auth screen and go straight to the panel. You should see:
- Global Settings card (hysteresis, volume, delay, echo)
- Zones card showing all 6 zones with Edit/Delete buttons
- A green status bar saying "Connected — 6 zones, X sensors found"

## Troubleshooting

**Blank page or JSON text instead of HTML:**
AppDaemon might be wrapping the response. Try clearing browser cache and hard-refreshing.
If you see raw JSON like `{"response": "<!DOCTYPE..."}`, this is an AppDaemon version
issue — let me know and we'll switch to a static HTML file approach.

**"Load failed" toast after page loads:**
The HTML loaded but API calls failed. Open browser DevTools (F12 → Console) and check
for errors. Common cause: the API endpoints aren't registered (check AppDaemon log for
any errors during hatouch_admin initialization).

**Import error on startup:**
If you see `ModuleNotFoundError: No module named 'hatouch_config'`, ensure all .py files
are in the same directory (`/config/apps/`) and there's no subdirectory nesting.

## Next Steps (after POC confirmed working)

1. **Set room volumes** — Edit each zone in the admin panel and enter the room volume
   in m³ (length × width × height). The volume-based spill logic (FR11) needs real
   values to work.

2. **Generate HA package YAML** — Click "Generate YAML" in the admin panel, save the
   file to `/config/packages/hatouch.yaml`, then restart HA. This creates all the
   input_boolean, input_number, and template sensor entities.

3. **Enable auth** — Once working, edit zone_config.json and set
   `"admin_auth_required": true`, then use an HA long-lived access token to log in.
