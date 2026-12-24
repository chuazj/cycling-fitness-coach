# Workflow: Activity Analysis & Weekly Summary

The normal path is in SKILL.md → Ride and Week. This file holds the gates, the special cases and the manual fallbacks. The SKILL.md → Workflow Dispatch table is the authoritative router.

**Validation gates** (Coaching Process Rule 1: Validate Before Prescribing):

| Step | Gate | What gets confirmed |
|------|------|---------------------|
| Step 3 | (read-only) | The analysis is presented. No prescription yet, so no gate fires. |
| Step 6 | **FTP Change Gate** | The athlete confirms or overrides the proposed FTP before `plans/active_plan.md` is edited. Hard gate: never skip. |
| Step 7 | **Forward-Cascade Gate** | The athlete answers `yes` / `no` / `modify` before the next 1-2 session rows are edited. All-green analyses skip this gate. |

Steps 6 and 7 change FUTURE state, so neither acts silently. If zones are unvalidated (Rule 2), say so and do not rate execution against unreliable targets.

---

## Activity Analysis (API-First)

**Step 1: Fetch.** `python3 scripts/coach.py ride <latest|TYPE|ID|URL> [--rpe N]`. TYPE, such as `threshold`, takes the newest ride of that type. The brief holds the ride card, intervals against the plan target, readiness that morning, fitness, drift, similar past rides, the four adaptation signals, the proposed cascade, the next session and its fuel cue. FTP and weight default to the values stored with the ride.

**Step 2: Data quality first.** Obey every `WARNING`, `DATA WARNING` and `ESTIMATED POWER` line before you interpret numbers.

**Fallback: activity not on intervals.icu.** Rides that reach intervals.icu only through Strava are not readable through its API. The brief says so. Offer both fixes: connect the recording source (Zwift, Garmin, Wahoo) directly in intervals.icu, or analyse the local file with `~/.venvs/cycling/bin/python scripts/coach.py ride --fit <ride.fit> --ftp <FTP> --weight <W>` (setup: `references/setup.md`, Dependencies).

**Step 3: Coaching analysis.** Use the reply template in SKILL.md → Ride. Score with `references/workout_analysis.md` → Session Rating Framework (the brief prints it). Always emit the Ride Card with at most 4 lines. The Takeaway is the headline of the analysis, not a separate verdict.

**HR-only variant** (`ESTIMATED POWER`): the card shows `Effort: Avg HR · Max HR · HR-zone estimate` and `Distance · elevation` instead of Load and Zone time. Judge effort level, cardiac response and duration. Do not rate intervals and do not discuss FTP. State that NP, IF, TSS and zones are unreliable. RPE matters most here: without RPE and the intent of the ride, give no score and save nothing before the answer (`references/workout_analysis.md` → Execution Score).

**Step 4: Save the review.** `coach.py save-ride` (SKILL.md → Ride) writes the note once and complete: file name, frontmatter with the WHOOP values of that morning, tables and your text. It refuses to replace an existing review. `rpe` may stay empty until the athlete answers, then `save-ride <ID> --rpe N` fills it. Naming and frontmatter: `references/obsidian_templates.md`. Empty `whoop_*` values are correct only when WHOOP did not sync that day.

**Step 5: Record the session in the plan.** `save-ride` also does this when the active plan covers the date: it sets the row to `completed` (or `modified`), adds one line under `**Completed session notes:**`, and appends a row for an unplanned ride. It never touches future rows. If the athlete opted out of the note, make the same two edits by hand (`references/plan_state_schema.md`), because a stale plan causes wrong targets later.

**Step 6: FTP Change Propagation** (only when the brief prints `FTP TEST DETECTED`):

When the analysis script detects an FTP test, propagate the new FTP into the active plan. Zones are %FTP-relative (see `references/training_zones.md`) so no static watts table needs recalculation — workouts auto-scale on the next ZWO regeneration. **Always confirm with the athlete before making changes.**

1. **Present the result and ask for confirmation:**
   ```
   FTP Test Detected: {20min_avg}W × 0.95 = {estimated_ftp}W
   Current FTP: {old_ftp}W → Proposed: {new_ftp}W ({+/-X%})

   Confirm new FTP, or override? (e.g., "set 200W" / "yes" / "keep current")
   ```
   - If ramp test: use `estimated_ftp_ramp` (1min × 0.75) instead. The 0.75 multiplier is a population average — the true range is 0.72–0.80, and athletes with a high VO2max relative to FTP can be overestimated 5–15% (`references/block_templates.md` → FTP Test Protocols → Ramp Test). Cross-check the estimate against session RPE before locking it in.
   - If athlete overrides (e.g., rounds up based on training data), use their value
   - **Implausible jump (>~8%)**: if the proposed change exceeds ~8%, flag it as suspect (mislabeled max effort, power spike, stale prior FTP) and recommend a dedicated confirming test before applying — do not lock in a large jump on a single detection (`references/block_templates.md` → Mid-Plan FTP Update → Implausible-jump guardrail).
   - If athlete says "keep current" → skip all updates below

2. **After confirmation, update `plans/active_plan.md`:**

   **A. Athlete Profile section** — update three fields:
   - `FTP` → new value (e.g., `200W`)
   - `FTP Last Tested` → activity date (`YYYY-MM-DD`)
   - If a `W/kg` field exists in the table, recompute as `new_ftp / weight` to 2 decimals

   **B. FTP Test History section** — append a row (create the section if missing, see schema in `references/plan_state_schema.md` → FTP Test History):
   ```
   | {date} | {protocol: 20min/ramp} | {raw_avg}W | {formula_estimate}W | {confirmed}W | {pacing notes / fade %} |
   ```
   If the athlete overrode the formula value, note the rationale in the pacing-notes column.

   **C. (Optional) intervals.icu profile sync** — remind the athlete to update their FTP at https://intervals.icu/settings so future `--use-athlete-profile` calls pick up the new value. The skill does NOT write to intervals.icu.

3. **Print a change summary:**
   ```
   FTP Updated: {old}W → {new}W (+{X}W / +{X}%)
   W/kg: {old} → {new}
   plans/active_plan.md updated | FTP Test History appended
   Reminder: update FTP at intervals.icu/settings
   Post-test: 2-3 days easy riding before resuming structured work at the new FTP
   ```

4. **Reconcile the FTP-gain forecast (W5 validation loop):** if a `ftp_gain` prediction is open for the block that just ended, reconcile it against this test result —
   ```bash
   python3 scripts/prediction_tracker.py --mode reconcile --vault-path "<CYCLING_VAULT_PATH>/workout-reviews" --new-ftp {confirmed FTP} --ftp-test-date {test date}
   ```
   If the report's `ftp_trigger` is `recalibration_needed`, raise it at the next weekly review as a propose-and-confirm update to the athlete's FTP-gain rate (`references/prediction_calibration.md`). Skip silently if `plans/prediction_ledger.jsonl` does not exist.

**IMPORTANT:** Do NOT skip confirmation. The athlete may want to round up/down based on training context, or keep the current FTP if the test was compromised.

**Step 7: Adapt forward** (propose and confirm). The brief scores the signals and lists the proposed cascade with the protections of `references/adaptation_rules.md` applied. Read that file only when you need the full rule.

1. **All green:** no presentation needed. One line is enough: "Adaptation check: all signals green, no cascade needed."
2. **Yellow or red:** show the signals and the proposed change per session, with the reason, then ask `yes` / `no` / `modify`. Use context that the script cannot see, such as heat, illness or a mislabelled ride.
3. On `yes` / `modify`: edit the next 1-2 session rows in `plans/active_plan.md` → `## Current Week Schedule` (or `## Week N+1 Schedule (Preview)`), and add one entry to `## Adaptation Log` (format: `adaptation_rules.md` §7). On `no`: edit nothing and record "Adaptation proposed but declined."
4. **Upside:** only after 2+ consecutive on-plan sessions at power ≥ prescribed (`adaptation_rules.md` §6), never after one session.

**IMPORTANT:** Step 7 modifies FUTURE sessions only. Never edit past rows here.

**List recent activities:** `python3 scripts/intervals_icu_api.py --list-recent 10`. **Full JSON of one ride:** `python3 scripts/intervals_icu_api.py --activity {ID} -o output.json`.

**IMPORTANT:** Always use the scripts for intervals.icu calls. Do NOT write inline Python to query the API: it bypasses encoding, error handling and credential loading.

### Fallback: Manual Data Entry

If the API is unavailable, ask for screenshots or pasted stats.

### Analysis Checklist

- **Hit power targets?** Within ±3% is acceptable. Consistent undershoot may mean that FTP is set too high.
- **Pacing appropriate?** Fading power means that the start was too hard. Under 5% fade across sets is good.
- **HR normal?** Higher HR at the same power signals fatigue, heat, dehydration or lost fitness. Compare with the similar past rides in the brief.

**Checks applied** (registry: `references/rule_registry.md`). The brief prints the first two when they fire:

- **VO2max session, RPE/HR gate:** RPE ≥9 on the work intervals, or HR below the expected VO2max range → the next VO2max session drops one progression level (`references/block_templates.md` → VO2max Block). The brief judges the reps at or above FTP, so sweet spot reps in a mixed session do not count.
- **Long ride (>90 min), durability:** NP of the final third against the first third. A meaningful decline flags a durability limiter (`references/durability_strength.md` → Durability). Track it especially for `gravel_endurance` goals.
- **Heat-adaptation block active, abort criteria:** HR drift >10 bpm at matched power across consecutive sessions, RPE +2 at matched power, or body-weight drop >2% despite hydration (`references/durability_strength.md` → Heat Adaptation → Monitoring & Abort Criteria). The script cannot see this overlay, so check it yourself.

### Error Handling

- **Authentication (401)**: check the API key at https://intervals.icu/settings and `INTERVALS_ICU_API_KEY` in `.env`.
- **Not found (404)**: invalid activity ID. Check for a missing `i` prefix or extra characters.
- **Not readable (Strava)**: see the fallback in Step 2. A retry does not help.
- **Rate limited (429) / Server error (5xx)**: the client retries 3 times with backoff. If it still fails, wait a few minutes.
- **Network/timeout**: check the connection and retry once, then use manual data entry.
- **HTTP 403 `Access denied`**: the ride belongs to another athlete. Ask for a link to the athlete's own ride.
- **HTTP 403 `error code: 1010`**: Cloudflare rejected the client name. The scripts send `cycling-fitness-coach/1.0`. Check that no code path bypasses `api_client.py`.
- **Empty/missing data**: say what is missing and analyse what is there.

---

## Weekly Training Summary

For numbers only ("weekly summary", "training summary"): run `python3 scripts/coach.py week` and present volume, load, zone distribution and peak powers. Do not save a review.

For the last 7 days with W/kg categories and rider type, use `python3 scripts/intervals_icu_api.py --weekly-summary --use-athlete-profile -o summary.json`:
- `week_peaks`: peak watts per duration.
- `power_profile`: W/kg, category and rider type. It needs the athlete's weight. If it is absent, leave those columns out and say why.

If auto-detection suggests an FTP update, flag it and never apply it directly:
```
FTP Update Flagged: 20min best {X}W → provisional estimate {X}W (+{X}% vs current {FTP}W)
⚠ Unpaced training peak. Schedule a dedicated FTP test to confirm before you change FTP.
```
