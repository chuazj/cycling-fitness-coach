# Setup — credentials, Obsidian vault, Zwift workout directory

Per-user setup that doesn't change per-session. Read this only when a command reports that credentials, the vault or the Zwift folder are missing.

## Dependencies

**Required:** Python 3.9+. No packages: every script uses the standard library only.

**Optional:** `fitparse`, installed in a virtual environment (`python3 -m venv ~/.venvs/cycling && ~/.venvs/cycling/bin/pip install fitparse`, then run the script with that Python). Required only for `scripts/fit_ingest.py`, the `.fit`-file analysis fallback used when an activity has not synced to intervals.icu.

---

## intervals.icu API Integration

This skill queries the intervals.icu API directly to fetch activity data, intervals, power streams, and power curves.

### Credentials

Stored in `.env` at the skill root — the directory containing `SKILL.md` (loaded automatically by the script):
```
INTERVALS_ICU_ATHLETE_ID=your_athlete_id
INTERVALS_ICU_API_KEY=your_key_here
```

API key is permanent — no token refresh needed. Get yours from https://intervals.icu/settings.

### URL Pattern

intervals.icu links: `https://intervals.icu/activities/i[numeric_id]` or `https://intervals.icu/activities/[numeric_id]`
Extract ID with: `intervals\.icu/activities/(i?\d+)` (also accepts plain numeric IDs like `17478304236`)

### Subjective Wellness Scale Convention

`wellness_summary()` flags elevated subjective fatigue/soreness/stress when the value is **≥4** on intervals.icu's default 1-4 scale (where 1=best, 4=worst). intervals.icu lets athletes flip the direction (4=best, 1=worst) in their wellness settings — if you have flipped it, the flags will not fire correctly (your "worst" 1 would never satisfy `≥4`). Either keep the default direction OR update `wellness_summary` thresholds locally to match your scale.

This convention does NOT affect Whoop-synced fields (Recovery, RHR, HRV, sleep, respiration, SpO2) which use Whoop's absolute bands regardless of user preference.

## Obsidian Integration

Workout analyses, training plans, and weekly reviews are saved to the Obsidian vault for persistent tracking.

> **Note on env vars below**: `scripts/coach.py` reads `CYCLING_VAULT_PATH` and `ZWIFT_WORKOUT_DIR` from the environment or `.env`. The older scripts take paths as arguments and ignore both.

### Vault Location

Claude reads `CYCLING_VAULT_PATH` for your Obsidian vault subfolder for cycling notes (e.g., `<vault>/🚴🏼cycling-fitness-coach/`; the variable points at that folder itself, emoji prefix included). If unset, `coach.py` looks for that folder in the vaults that Obsidian has registered on this Mac. If it finds none, or more than one, Claude asks for the path.

### Zwift Workout Directory

Generated `.zwo` files are written **directly to the user's Zwift custom workout folder** (NOT to `plans/workouts/` in the repo). Default locations:

- **Windows**: `%LOCALAPPDATA%\Zwift\Workouts\<athlete_id>\`
- **macOS/Linux**: `~/Documents/Zwift/Workouts/<athlete_id>/`

Set `ZWIFT_WORKOUT_DIR` to make one folder the standing choice. If it is unset, always confirm the target path with the user before writing — Zwift custom workout folder layout depends on the local install. After writing, mention the full path so the user can find them in Zwift's "Custom Workouts" list.

### Folder Structure

```
🚴🏼cycling-fitness-coach/
  workout-reviews/     ← Individual workout analyses
  training-plans/      ← Training plan summaries
  weekly-reviews/      ← Weekly review reports
```

### Writing Notes

`coach.py save-ride` and `save-week` write reviews. For plan summaries, use the `Write` tool in the vault folder. Obsidian auto-detects changes. For frontmatter templates and CLI commands, see `references/obsidian_templates.md`.
