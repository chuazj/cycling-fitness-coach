# Workflow: Training Plan Creation & Weekly Review

Covers **Create Plan** and **Weekly Review & Adaptation**. The SKILL.md → Workflow Dispatch table is the authoritative router.

---

## Create Training Plan

When user requests a training plan ("create a training plan", "start a macro plan", "build me a plan"):

**Step 0:** Check if `plans/active_plan.md` exists. If yes, ask user: archive it (rename to `plans/archived_{date}_{plan_type}.md`) or overwrite? Do not create a second plan file.

**Step 1:** Read `references/block_templates.md` for block selection rules and progression tables. If the plan may involve concurrent strength, heat adaptation (tropical / indoor athlete), or a long-duration target event (>2h), also read `references/durability_strength.md`.

**Step 2:** Gather/confirm athlete profile:
- FTP (current, last test date)
- Weight
- **Menstrual status** (female athletes) — ask once, respectfully: natural cycle vs hormonal contraceptive, cycle regularity, any training-affecting symptoms. Default to standard periodization + symptom-based autoregulation, and screen the amenorrhea / RED-S red flag — see `references/menstrual_cycle_training.md`.
- Available training days (default: Tue, Thu, Sat + 1 flex). After Step 3, check `training_day_pattern` from bootstrap output — if it matches, confirm; if it differs, present the detected pattern and ask the athlete to choose.
- **Goal** — pick from the 5-goal taxonomy in `references/block_templates.md` → Block Selection Logic. If unclear, ask the athlete: *"Are you targeting a specific event in the next 12 weeks? If yes, what kind (gravel/sportive, criterium, time trial)? If no, do you want to raise FTP or build aerobic base?"*

  | Goal ID | When to pick |
  |---|---|
  | `ftp_improvement` *(default)* | No event; just want to get fitter |
  | `gravel_endurance` | Long mixed-surface event (gran fondo, gravel race, sportive) in next 12 wk |
  | `criterium` | Short repeated-attack racing (40-90 min crits) |
  | `tt` | Time trial / hill climb (20-60 min sustained) |
  | `base` | Off-season; no event in next 12 wk |

  Save goal in `plans/active_plan.md` → Athlete Profile → Goal field. Used downstream by the Weekly Review workflow to interpret peak-power deltas in goal-appropriate context.

**Step 2b (Validation Gate — Coaching Process Rule 1):** Present your athlete assessment and get confirmation before proceeding:
- Summarize what you know: current fitness level, training history, strengths/limiters
- State the training approach you intend to take and why
- Flag zone confidence level:
  - **validated**: FTP from intervals.icu profile AND last test <8 weeks ago
  - **stale**: FTP from intervals.icu but last test >8 weeks ago
  - **self-reported**: FTP provided by athlete without test documentation
  - **unknown**: No FTP available
- If zones are `stale`, `self-reported`, or `unknown` → inform the athlete that Week 1-2 will include a field test (per Coaching Process Rule 4), and power targets are provisional until then
- **Wait for athlete confirmation before proceeding to Step 3**

**Step 3:** Bootstrap PMC from intervals.icu:
```bash
python3 scripts/pmc_calculator.py --bootstrap --days 90
```
This provides: current CTL/ATL/TSB, 4-week average weekly TSS, peak powers, and daily TSS history.

If zone confidence is not `validated`, insert a field test session into Week 1 (preferred) or Week 2 using the protocol from `references/block_templates.md` → FTP Test Protocols.

**Step 4:** Design the block structure:
- Look up the goal in `references/block_templates.md` → Block Selection Logic → Goal taxonomy table:
  - `ftp_improvement` → FTP Builder block (4 weeks)
  - `gravel_endurance` → Endurance Block + extended Sat long ride; 6-12 weeks keyed to event date
  - `criterium` → VO2max Block with sprint/NM secondary work; 4 weeks (repeat 2-3 cycles for crit season)
  - `tt` → FTP Builder + extended Threshold intervals; 4-6 weeks
  - `base` → Polarized Block (or Endurance for <6h/wk volume); 8-12 weeks continuous, no taper
- Set baseline weekly TSS from bootstrap data (`weekly_tss_avg_last_4`)
- Apply fitness-state modifiers (Block Selection Logic → Fitness-state modifiers): CTL-based, TSB-based, FTP-recency-based, training-history-based
- Build week-by-week TSS targets using the block template
- Note the **key metric** for the goal in the plan summary (e.g., for `gravel_endurance` → track Sat long-ride NP and durability; for `criterium` → track 1-min and 5-min peaks)

**Step 5:** Generate Week 1 detailed schedule:
- Assign sessions to each training day following TSS distribution rules
- Select interval progressions appropriate for athlete's level
- Calculate per-session target TSS
- Tag the week's single most important session by appending `[KEYSTONE]` to its `Session` cell — this arms adaptation override 5 (`references/adaptation_rules.md`: a keystone is downgraded only on red; yellow preserves it). Repeat when writing each new week's schedule in Weekly Review

**Checks applied — block design** (registry: `references/rule_registry.md`):

- [ ] **Stimulus rotation** — check the last 2-3 blocks in `plans/block_history.md`. 2+ consecutive FTP Builder (or sweet-spot-dominant) blocks → do NOT auto-route to another; present a VO2max or Polarized rotation option with rationale (`references/block_templates.md` → Block Selection Logic → Fitness-state modifiers → Block-history rotation).
- [ ] **Polarized volume gate** — a Polarized block needs ≥6 h/week; below that the Z2 sessions are too short to adapt — use an FTP Builder block instead (`references/block_templates.md` → Polarized Block).
- [ ] **Tropical / indoor athlete** — athlete trains primarily indoors in a hot-humid climate → proactively offer a Heat Adaptation overlay, and surface the offer in the Step 9 plan summary (`references/block_templates.md` → Block Selection Logic → Fitness-state modifiers → Tropical / indoor-climate athletes; protocol detail in `references/durability_strength.md` → Heat Adaptation).
- [ ] **ERG variety** — at least one Flex-day session this block is scheduled as sim-mode or free-ride, not ERG (`references/block_templates.md` → FTP Builder block notes).
- [ ] **Progression cap** — no interval type advances more than one progression level versus the prior week; no level-skipping (`references/block_templates.md` → Progressive Overload Tables).

**Log RPE forecasts (W5 validation loop):** for each hard session (Sweet Spot / Threshold / Over-Unders / VO2max) in the Week 1 schedule, log an RPE-at-IF prediction:
```bash
python3 scripts/prediction_tracker.py --mode predict --type rpe_at_if --if {target IF} --slot morning --session-date {YYYY-MM-DD} --session-type {type}
```
The predicted value is **internal** — it is reconciled later against the athlete's actual RPE; do not show it to the athlete pre-ride (it would prime the rating). See `references/prediction_calibration.md`.

**Step 6:** Write `plans/active_plan.md` following `references/plan_state_schema.md`:
- All sections: Athlete Profile, Plan Overview, Block Structure, Current Week Schedule, PMC Snapshot, PMC History, Weekly Review Log, Peak Power Trends, Adaptation Log

**Step 7:** Generate Week 1 workout files:
- Write all sessions in the step format of `workflows/generate.md` → Step 3, then validate, generate and lint them in one command:
```bash
python3 scripts/coach.py zwo {week_steps.txt or -} --out "<ZWIFT_WORKOUTS_DIR>/week1/" --ftp {FTP}
# <ZWIFT_WORKOUTS_DIR> = user's Zwift custom workouts folder (see references/setup.md → Zwift Workout Directory). Confirm path with user first.
```

**Step 8:** Save plan summary to Obsidian vault:
- Write to: `<CYCLING_VAULT_PATH>/training-plans/YYYY-MM-DD {Plan Name}.md` (naming and frontmatter: `references/obsidian_templates.md`)
- Include: plan overview, block structure table, Week 1 schedule, PMC baseline, peak power baseline
- Open in Obsidian with the path from the vault root (`references/obsidian_templates.md` → CLI Commands)

**Step 9:** Present plan summary for user approval:
```
## Training Plan: {Plan Type}
**Duration**: {N} weeks ({start} → {end})
**Baseline**: CTL {X} | ATL {X} | TSB {X} | Avg Weekly TSS: {X}

### Block Structure
| Week | Phase | Focus | Target TSS |
|------|-------|-------|------------|
| ...  | ...   | ...   | ...        |

**Realistic gain:** an intermediate rider gains ~2-4% FTP per 4-week FTP Builder block. Targets above that are multi-block goals (budget 2-3 blocks) — read the eventual block result against this rate, not against the stretch target. See `references/block_templates.md` → FTP Builder → Block-level coaching notes.

### Week 1 Schedule
| Day | Session | Key Interval | Target TSS | Fuel |
|-----|---------|--------------|------------|------|
| ... | ...     | ...          | ...        | {one-line cue from fueling.md → Quick-Reference} |

**Workout files**: Generated in the user's Zwift custom workouts folder (e.g. `%LOCALAPPDATA%\Zwift\Workouts\<athlete_id>\week1\` on Windows) — see `references/setup.md` → Zwift Workout Directory
**Peak Power Baseline**: 5s: {X}W | 1min: {X}W | 5min: {X}W | 20min: {X}W
**Fueling reference**: see `references/fueling.md` → Quick-Reference for per-session cues; full pre/during/post detail in the rest of that doc.
{If the athlete trains primarily indoors in a hot-humid climate:}
**Heat Adaptation overlay available**: air-conditioned indoor training loses the free tropical-climate stimulus; a Heat Adaptation overlay recovers part of it, and the plasma-volume gain transfers partially to cool-condition performance. Offered as a standing option — see `references/durability_strength.md` → Heat Adaptation.
```

**Log the FTP-gain forecast (W5 validation loop):** after the athlete approves the plan, record the block's predicted FTP gain so it can be reconciled against the end-of-block FTP test:
```bash
python3 scripts/prediction_tracker.py --mode predict --type ftp_gain --start-ftp {current FTP} --block-label "{plan type}, {N}wk" --block-end {plan end date}
```

---

## Weekly Review & Adaptation

The normal path is in SKILL.md → Week. This section holds the detail behind it.

**Step 1: Fetch.** `python3 scripts/coach.py week [--start YYYY-MM-DD]`. One command replaces the separate PMC update, wellness, RPE trend and forecast calls. The brief holds:

| Block | Source and meaning |
|---|---|
| Planned vs actual | Plan rows matched to rides by date. Load comes from intervals.icu and includes rides that Strava blocks |
| Main sets | Rep power against the prescribed % FTP for each interval session |
| Fitness | CTL, ATL, TSB and ACWR as intervals.icu stores them, before and after the week |
| Readiness | Week averages and the flags at the end of the week, against a 21-day window |
| RPE trend | Last 2 weeks of training against the 2 before, anchored on the **last review**, not on today. Say so when that review is over 7 days old |
| Peak power | Against the last peak in the plan, with sparklines |
| Triggered rules | `references/weekly_adaptation.md` thresholds, sorted by Rule Priority |
| Forecast accuracy | Reconciled `plans/prediction_ledger.jsonl`. Absent when nothing was logged |

With no active plan the brief still shows the week. Say so and offer Create Plan.

**Step 2: Look closer only if needed.** `python3 scripts/coach.py ride <ID>` for one session that the brief cannot explain.

**Step 3: If intervals.icu is unreachable**, run the review from `plans/active_plan.md` and the athlete's notes, and flag that the load and wellness data are stale (`workflows/analyze.md` → Error Handling).

**Step 4: Judge the triggered rules.** Take the list from the brief, let the highest priority win, and drop a rule only with a stated reason. Read `references/weekly_adaptation.md` for a rule that needs its full tree, and always for illness, injury or an RPE escalation. What the athlete tells you (missed for work, travel, illness) outranks the thresholds.

**Checks applied: weekly adaptation** (registry: `references/rule_registry.md`). The brief evaluates these, except the FOR / NFOR / OTS tier, which needs the history of the last de-load:

- [ ] **Aerobic base-squeeze** — if Z1-Z2 fell below ~55% of weekly time, the aerobic base is being squeezed; flag it and protect easy-day volume next week (`references/block_templates.md` → FTP Builder block notes).
- [ ] **5-min peak continuity** — 5-min peak up >5% week-over-week → VO2max is responding well; maintain or progress the VO2max work (`references/weekly_adaptation.md` → Performance Indicators).
- [ ] **FOR / NFOR / OTS tier** — if elevated RPE has NOT resolved after a completed 5-day FOR de-load, escalate the tier: NFOR → a full easy week (or two) at ~40-50% volume; symptoms persisting beyond ~3 weeks of genuine rest → suspected OTS, stop structured training and advise a medical review (`references/weekly_adaptation.md` → RPE Trend Escalation).
- [ ] **3+ missed sessions** — 3 or more sessions skipped this week → treat as involuntary rest: shift the remaining block forward by one week, do NOT compress. If post-week ACWR <0.8, ease back at 50% volume for 3 days before resuming (`references/weekly_adaptation.md` → Training Load Adaptation).
- [ ] **ACWR safe zone** — when ACWR lands 0.8-1.3, state "safe zone, no load intervention needed" explicitly so the athlete isn't left guessing (`references/weekly_adaptation.md` → Workload Ratio).
- [ ] **eFTP divergence** — if intervals.icu eFTP has run >~5% above the set FTP for 2+ weeks, flag an FTP retest (or propose eFTP/CP as the working threshold); do not silently raise FTP (`references/weekly_adaptation.md` → Performance Indicators; `references/block_templates.md` → Critical Power (CP) / eFTP).

**Step 4b (Skill maintenance check, coach-internal):** the brief reads `governance/bibliography.md` → Currency log and prints `Skill maintenance` when a quarterly audit is due. Pass it on as one line under `### Skill maintenance` and propose the audit per `governance/audit_protocol.md`. It repeats weekly until the audit lands. Leave it out when the brief has no such block.

**Step 5: Present the review.**
```
## Week {N} Review: {verdict in one sentence}

### Planned vs Actual
| Day | Session | Planned TSS | Actual TSS | Status |
{total row with completion %}

### What stood out
{2-4 findings: target against actual power, HR or RPE change against similar rides, likely cause}

### Fitness and readiness
CTL {prev} → {new} | ATL {prev} → {new} | TSB {prev} → {new} | ACWR {X.XX} ({zone})
{readiness status and active flags in one line; RPE trend flag if any}

### Adaptation Recommendations
{per triggered rule: the data behind it, the change, its physiological purpose, the link to the goal (Rule 3)}

### Proposed Week {N+1} Schedule
| Day | Session | Key Interval (% FTP and W) | Target TSS | Fuel |
```

- When yellow or red flags are present, weight the proposal toward recovery (Rule Priority 1-2 in `references/weekly_adaptation.md`).
- **Rising RPE at constant IF** is a **functional overreaching signal** that PMC and TSB cannot see, because TSS ignores RPE. Escalate per `references/weekly_adaptation.md` → RPE Trend Escalation.
- **Forecast Accuracy** goes in only when it asks for an action. On `RECALIBRATION`, propose and confirm: name the model artifact, show the supporting deltas, and wait for a yes before you edit `plans/athlete_calibration.md` (`references/prediction_calibration.md`).

**Step 5b (Mid-Plan FTP Change):** If an FTP test was detected in any analyzed activity this week (via `ftp_test` in Activity Analysis output):
1. Present the estimated new FTP and ask athlete to confirm — apply the **Implausible-jump guardrail** (`references/block_templates.md` → Mid-Plan FTP Update): a proposed jump >~8% is suspect; recommend a confirming test before locking it in
2. Follow `references/block_templates.md` → Mid-Plan FTP Update rules:
   - Update `active_plan.md` Athlete Profile (FTP value + Last Tested date)
   - If FTP change > 5%: recalculate remaining weeks' target TSS
   - Regenerate current week's pending ZWO files and all future weeks with new FTP
3. Log the FTP change in the Adaptation Log with rationale
4. Include the FTP update in the review summary presented in Step 5

**Step 6 (default, no approval needed): Save the review.** `coach.py save-week` (SKILL.md → Week) writes the tables of the brief plus your text to `<CYCLING_VAULT_PATH>/weekly-reviews/YYYY-MM-DD Week {N} Review.md`. It records what happened, so it does not wait for the approval in Step 7.
- **Opt-out**: skip only if the athlete says "don't save", "skip note" or similar. Mention the save in the reply so that they can object.

**Step 7:** Wait for user approval on the adaptation proposal.

**Step 8:** After approval, apply changes:
- Generate next week's ZWO files with `coach.py zwo` (step format: `workflows/generate.md` → Step 3)
- Update `plans/active_plan.md`: advance week, new schedule, PMC history, peak powers, review log, adaptation log
- **Block rollover** — if this review just completed the final week (`Current Week` = `Total Weeks`): do NOT advance past `Total Weeks`. Append the completed block's summary to `plans/block_history.md` (create the file on first rollover; entry format in `references/plan_state_schema.md` → Block History — the Create Plan stimulus-rotation check reads it), then archive the plan (Create Plan Step 0 convention) and offer to start the next block via Create Plan
- **Log RPE forecasts (W5):** for each hard session in the new week's schedule, log an RPE-at-IF prediction via `prediction_tracker.py --mode predict --type rpe_at_if` (same call as Create Plan → Step 5).
- If the athlete opted out of the note in Step 6, do not write it here.
