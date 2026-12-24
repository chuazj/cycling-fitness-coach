# Workflow: Zwift Workout Generation

Covers one workout or a full week. The SKILL.md → Workflow Dispatch table is the authoritative router.

**Validation gate (compact form of Coaching Process Rule 1):** confirm the FTP source and the zone confidence (validated / stale / self-reported / unknown). `coach.py zwo` prints both. If the FTP is over 8 weeks old, self-reported or unknown, call the watts **provisional** and recommend a baseline assessment (Rule 4). A full athlete assessment is not needed for one workout.

---

## ZWO Generation

**Step 1: Requirements.** Type, total time and any specific targets. Ask only if the type or the time is missing. `coach.py zwo` finds the FTP itself: `--ftp`, else the active plan, else intervals.icu.

**Step 2: Design.**
- **Warm-up and cool-down**: the example below holds the standard ones (`references/block_templates.md` → Warmup and Cooldown Standards). For threshold or harder, add a 1-2 min opener at FTP.
- **Main set**: match the workout type and the athlete's block progression. Zone boundaries and cadence: `references/training_zones.md`. Progressions: `references/block_templates.md`.
- **FTP test sessions**: the test effort MUST be `free 20m avg`, never `steady`, because ERG would hold the rider at the current FTP. Put "FTP Test" in the name, which sets the test flag. See `references/zwo_format.md` → FTP Test Attribute.
- **Flex-day workouts**: check whether the block still needs its one sim-mode or free-ride session (`references/block_templates.md` → FTP Builder block notes; registry: `references/rule_registry.md`).

**Step 3: Generate, validate and lint in one command.** One step per line, power in % FTP. Start each workout with a `workout FILE_NAME | Name | Description` line, and repeat that for a full week:

```bash
python3 <skill>/scripts/coach.py zwo - <<'EOF'
workout W2_D3_SweetSpot_2x20 | Sweet Spot 2x20 | 60 min. Purpose, cadence and target RPE in one or two sentences.
warmup 5m 40-65
steady 2m 75 @90
ramp 2m 75-95
steady 1m 50
steady 20m 90 @85-95 | 10s Rep 1 of 2: settle in, 85-95 rpm | 15m Last 5 minutes. Too hard? Tap intensity down 3-5%
steady 5m 55
steady 20m 90 @85-95 | 10s Rep 2 of 2: same target, relax your shoulders
cooldown 5m 55-35
EOF
```

- `@` sets cadence. Each `| 10s Text` is an on-screen cue, timed from the start of its step.
- Other steps: `intervals 5x 4m/4m 110/45` (work/rest, no cues), `free 20m avg` (FTP test effort with average power on screen), `max 30s`.
- Do not look for the folder or its setting yourself. The command uses `--out DIR`, else `ZWIFT_WORKOUT_DIR`, and prints which one. With neither, it stops and lists the folders it found: confirm one with the athlete, then pass `--out`. Never write into the repo.
- Nothing is written when validation fails. An existing file is never replaced without `--force`.
- File name: `W[week]_D[day]_[Type]_[Detail]`, or `[Type]_[Detail]` outside a plan.
- A JSON file in the `workout_from_dict()` format also works: `coach.py zwo week.json`.

**Step 4: Rules.** The command enforces the first group. Check the second group yourself.

| Check | Rule | Enforced by |
|-------|------|-----------|
| Power range | FTP fractions, 0.0-2.0 | `generate_zwo.py` |
| Warmup / cooldown direction | Warmup `power_low` ≤ `power_high`; cooldown `power_low` ≥ `power_high` (`power_low` is the start value) | `generate_zwo.py` |
| Duration | Whole seconds, > 0 | `generate_zwo.py` |
| IntervalsT cues | No cues inside `intervals`. Write `steady` pairs to add cues | `generate_zwo.py` |
| ERG long-rep design | Reps at ≥1.05 FTP of ≤2 min are flagged | `check_erg_design`, lint W6 |
| Lint pass | 0 errors, review the warnings | `zwo_lint.py` |
| Text events | 3-5 per workout; `timeoffset` inside its interval; write "tap intensity down ~N%", not "drop to X W" (ERG ignores it) | you |
| Cadence | Matches the workout type (`references/training_zones.md`) | you |
| Recovery intervals | VO2max reps: equal to work time @ 40-50% FTP. SS and Threshold reps: ~5min @ 50-55% FTP | you |

**Step 5: Report.**

```
## Workout: [Name]
**Duration**: Xmin | **Est. TSS**: X | **Target IF**: X.XX
| Segment | Time | Target (% FTP and W) |
**Why**: [adaptation and link to the goal]
**Execution**: [cadence, target RPE, what to do if it is too hard]
**File**: [path]
```

Tell the athlete to restart Zwift if it is open, because Zwift does not reload `.zwo` files.

### Other routes

- Validate an existing or hand-edited file: `python3 scripts/zwo_lint.py <file.zwo> --ftp <FTP>`.
- Single and batch scripts (`generate_zwo.py`, `batch_generate_zwo.py`, with `--dry-run`): `references/cli_reference.md`.
- Direct XML: `references/zwo_format.md` and `assets/template_sweetspot.zwo`. Always write UTF-8, then lint.

### Error Handling

- **`Nothing written`**: the message names the line or interval. Correct it and run again.
- **Zwift does not show the workout**: restart Zwift, then check the folder.
- **intervals.icu unreachable**: pass `--ftp <watts>`. Generation needs no API.
