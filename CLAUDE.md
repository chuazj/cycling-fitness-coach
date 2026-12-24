# CLAUDE.md

Guidance for Claude Code when it changes this repository.

## Project

A **Claude Code skill**, not an application: intervals.icu ride analysis, readiness checks, training plans and Zwift `.zwo` workouts. The entry point is `SKILL.md`.

- **Source:** `~/OneDrive/code/claude_skill/Personal/cycling-fitness-coach/`, branch `master`, origin `github.com/chuazj/cycling-fitness-coach`.
- **Push:** HTTPS through `gh`, no SSH key. If `gh auth status` shows logged out, ask the user to run `gh auth login`.
- **Deploy:** only the user, with `/skill-ship cycling-fitness-coach`. Never edit or copy files into `~/.claude/skills/cycling-fitness-coach/`.
- **Deployed copy:** `.ship.json` keeps personal data out of it. Its `plans/` and `.env` are links to this folder, so there is only one plan. skill-ship reports the `.env` link as a leak: keep it.

## Commands

```bash
python3 -m unittest discover tests   # 734 tests across 9 files, ~0.1s, offline. Run before AND after any script change
python3 scripts/coach.py today       # live smoke test, needs .env
```

A test compares the test count above, in `README.md` and in `references/cli_reference.md` with the live count. Update all three.

## Read first

| Task | File |
|---|---|
| Run any script | `references/cli_reference.md` |
| Change analysis, wellness, readiness or FTP detection | `references/internals.md` |
| Add or change a coaching rule | `references/rule_registry.md` |
| Change `.zwo` output | `references/zwo_format.md` |
| Add an output file | `governance/artifacts.md` |
| Change the plan file format | `references/plan_state_schema.md` |
| Set up credentials, vault or Zwift folder | `references/setup.md` |
| Find any other coaching topic | `SKILL.md`, Reference Files table |

## Architecture

```
SKILL.md                  Router: start commands, coaching gates, workflow dispatch, reference index
workflows/                analyze, plan, generate, advise: steps and approval gates
scripts/
  coach.py                Front door: ride/today/week briefs, save-ride/save-week/zwo writes
  intervals_icu/          API package: api_client, metrics (pure), activity, wellness, readiness, cli
  intervals_icu_api.py    CLI and re-export facade: keep `from intervals_icu_api import ...` working
  pmc_calculator.py       PMC bootstrap (90 days) and weekly update: CTL, ATL, TSB
  generate_zwo.py, batch_generate_zwo.py, zwo_lint.py     .zwo writers and linter
  fit_ingest.py           Local .fit fallback, same JSON shape as the API path (needs fitparse)
  rpe_trend.py, prediction_tracker.py, sparkline.py       Weekly review helpers
references/               One source per coaching rule, format and threshold
governance/, audits/      Citations, quarterly audit protocol, output index, dated audits
evals/                    evals.json, trigger_eval.json, files/ (eval inputs): add entries, do not edit old ones
plans/                    Active plan, history, forecasts: personal data, gitignored
tests/                    unittest suite, mock API responses in fixtures/
```

- **Ride:** `coach.py ride` prints a brief, Claude adds judgement, `save-ride` writes the vault note and the plan row.
- **Week:** `coach.py week` prints a brief, Claude proposes, `save-week` writes the review. After approval, Claude edits the plan and runs `coach.py zwo`.
- **New plan:** `pmc_calculator.py --bootstrap`, block design from `references/block_templates.md`, `plans/active_plan.md`, then `coach.py zwo`.

## Rules

### Personal data

- **The entire `plans/` directory is gitignored**, except `.gitkeep`. It holds FTP, weight and training history. Never commit it, or `.env`. Stage files by name, not with `git add .`.
- **Script output at the repo root** is ignored only when the name matches `/output*.json`, `/wellness*.json`, `/readiness*.json`, `/rpe_trend*.json`, `/summary*.json`, `/trend*.json` or `/prediction_report*.json`. Name new outputs to match, or extend `.gitignore`.
- **Generated `.zwo` files** go to the Zwift folder, never into the repo.

### Coaching rules and docs

- **One source per value.** Do not copy zones (`training_zones.md`), block templates (`block_templates.md`), adaptation trees (`weekly_adaptation.md`, `adaptation_rules.md`), taper (`race_taper.md`), overlays (`durability_strength.md`) or PMC formulas (`pmc_calculator.py`) into other files.
- **`coach.py` mirrors thresholds:** `score_signals`, `cascade_text` and `day_intent_severity` follow `adaptation_rules.md`. `week_rules` follows `weekly_adaptation.md`. Change doc, code and `tests/test_coach.py` together. It reads fuel cues, the score guide and the audit log from their files, so edit only the file.
- **New standing rule:** add a row to `rule_registry.md` and wire its workflow surface point in the same change.
- **Wellness rule change:** update all five together: code (`wellness.py`, `readiness.py`), tests (`test_with_mocks.py`, `test_internal_helpers.py`), Fatigue Indicators (`training_zones.md`), `readiness_template.md`, and the "Gating?" table (`workflows/advise.md`, Mid-Week Check-In).
- **Adaptation requires approval.** `plans/active_plan.md` is the only plan state. Propose changes to future sessions, then wait for a yes. `save-ride` records only the completed ride.

### Code

- **Null handling:** the API returns `None`, not absent keys. Use `or 0` only where 0 means missing (`moving_time`, `distance`, `elapsed_time`, `elevation_gain`). Use `is not None` where 0 is a real value (IF, TSS, `average_watts`, `average_heartrate`, `icu_joules`).
- **Wellness keys:** raw records are camelCase (`restingHR`, `sleepSecs`, `spO2` with a capital O). `wellness_summary()` returns snake_case.
- **NP, IF, TSS, CTL, ATL:** use the intervals.icu values first, compute only as a fallback. The local CTL/ATL constant is `1 - exp(-1/n)`, as on the site. Do not go back to `1/n`.
- **FTP and weight:** never invent them. `coach.py` takes them from intervals.icu. For `intervals_icu_api.py`, pass `--use-athlete-profile`. Without values, that script and `fit_ingest.py` use 200 W / 70 kg and print a warning. Valid ranges are 50-500 W and 30-200 kg.
- **HTTP client:** keep the explicit `User-Agent` in `api_client.py`. Cloudflare blocks the urllib default (error 1010).
- **Encoding:** write files and stdout as UTF-8. Never use `.encode("ascii", "replace")`.
- **`.zwo`:** power is a fraction of FTP (0.0-2.0), duration is in seconds, the name tag is `<name>`, not `<n>`. A warm-up ramps up. In a cooldown, `power_low` is the start (higher) value.
- **Wellness tests:** `wellness_summary()` leaves today out of the baseline. Give N+1 daily records to test an N-day rule, or the rule never fires.
- **Dependencies:** standard library only, plus optional `fitparse` for `.fit` files. Do not add `requests` or other packages. Keep Python 3.9 syntax: also run the tests with `/usr/bin/python3` (3.9).
- **Test writes in a copy:** `save-ride`, `save-week` and `zwo` change the real vault, plan and Zwift folder. Copy the skill folder to scratch, and point `CYCLING_VAULT_PATH` and `ZWIFT_WORKOUT_DIR` at scratch folders.
- **`coach.py zwo` input stays plain text:** Claude Code does not auto-approve shell commands with quoted JSON in them.
- **Speed:** turns and loaded text cost the time, not the scripts. If a common request makes Claude open more files or run extra commands, add the missing fact to the `coach.py` brief.

## Eval harness limitations

`run_eval.py` from `skill-creator` cannot score description changes for this skill:

1. The deployed skill shadows the harness copy, so every positive scores `triggered=False`. To avoid it, rename the deployed folder during the run and restore it with a `trap`.
2. The harness counts any first tool call other than `Skill` or `Read` as no trigger. A clean description scored 0/10.

Judge description changes against the writing-skills rubric instead. Trace: commits `86dacdd`, `8a90a81`, `8e539d5`.
