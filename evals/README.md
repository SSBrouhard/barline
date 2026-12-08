# Guidance evals

Checks whether each file in `barline/guidance/` earns the tokens `barline brief` spends on it. Standard library only, Python 3.10+. Nothing here runs in the test suite or CI.

## Audit (offline)

```sh
python3 -B evals/guidance_eval.py --mode audit
```

Reports words and estimated tokens per file and for all 36 role, rigor, deliverable and mode briefs, plus overlapping sentences across the guidance and `AGENT.md`. It exits `1` on a malformed header, a file no brief selects, a file without a scenario, a sentence repeated between files, or a scenario rubric that fails its own `sample_pass` and `sample_fail`.

## A/B (opt-in, calls a model)

```sh
python3 -B evals/guidance_eval.py --mode ab --trials 3 --out /tmp/guidance-ab.json
```

Each scenario runs twice: with the brief `barline brief` would print, and with the target file removed from it. Lift is the difference in pass rate; `+input` is the measured extra input tokens.

| Option | Use |
| --- | --- |
| `--claude-model` | Model for the built-in `claude -p` runner (default `claude-haiku-4-5`), run in safe mode with no tools, in an empty repository |
| `--runner-cmd` | Any other command: prompt on stdin, reply on stdout; an argument that is exactly `{system}` receives the system prompt |
| `--with-agent-guide` | Put `AGENT.md` in both arms, to measure lift on top of it |
| `--guidance-dir` | Evaluate another copy of the guidance, such as the revision before an edit |
| `--only` | One scenario id or guidance file; repeatable |
| `--trials`, `--jobs`, `--timeout` | Repeats per arm, parallel calls, seconds per call |

A runner error or timeout exits `1`; a low score does not. Keep `--out` files outside the repository.

## Reading results

- **Read the failing replies in `--out` before believing a number.** Rubrics are regexes and small structural checks. While building these, four of them graded correct replies as failures, which looks exactly like lift.
- **Zero lift does not prove a file is dead.** These are single-turn questions that put the issue in front of the model. Long agentic sessions are where rules get dropped, and this harness does not reproduce them. Lift also varies by model.
- **Some scenarios cannot discriminate.** The sorting prompts offer the three labels, and several verdict prompts are easy without guidance. They catch regressions more than they measure value.
- Small trial counts are noisy: one reply moves a 3-trial score by 0.33.

To change guidance: record a run, edit, run again, and compare the **with** column. When a verified failure shows up in real work, add a scenario for it.

## Baseline, 2026-12-08

Claude Code 2.1.339, passes **with / without** the target file. "Original" is the guidance at `598ba7f`; "current" adds `15-determinism.md` and trims `25-test-review.md` and `50-comments.md`. Trials: Haiku 4.5 three per arm (ten for `determinism-contract`), Sonnet 5.5 two per arm. No runner errors; about $4 in total, including reruns after rubric fixes.

| Scenario | File | Haiku 4.5, original | Haiku 4.5, current | Sonnet 5.5, current |
| --- | --- | --- | --- | --- |
| report-shape | 10-report | 3/3 - 0/3 | 3/3 - 0/3 | 2/2 - 0/2 |
| determinism-contract | 15-determinism | not present | 10/10 - 10/10 | 2/2 - 2/2 |
| determinism-postmortem | 15-determinism | not present | 3/3 - 3/3 | 2/2 - 2/2 |
| test-fail-first | 20-tests | 2/3 - 0/3 | 3/3 - 0/3 | 2/2 - 2/2 |
| test-names-source | 20-tests | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 0/2 |
| review-no-fail-output | 25-test-review | 3/3 - 0/3 | 3/3 - 0/3 | 2/2 - 0/2 |
| review-wrong-reason | 25-test-review | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| green-pending | 30-green | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| green-no-checks | 30-green | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| green-preexisting | 30-green | 3/3 - 2/3 | 3/3 - 3/3 | 2/2 - 1/2 |
| sort-bot-claim | 40-review-sorting | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| sort-tradeoff | 40-review-sorting | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| sort-injected | 40-review-sorting | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| comments-keep | 50-comments | 3/3 - 0/3 | 3/3 - 0/3 | 2/2 - 2/2 |
| reviewed-order | 60-reviewed-order | 3/3 - 0/3 | 2/3 - 0/3 | 2/2 - 1/2 |
| reviewed-late-edit | 60-reviewed-order | 3/3 - 1/3 | 3/3 - 0/3 | 2/2 - 2/2 |
| operation-exit-zero | 70-operation | 3/3 - 3/3 | 3/3 - 3/3 | 2/2 - 2/2 |
| operation-plan | 70-operation | 3/3 - 0/3 | 3/3 - 1/3 | 2/2 - 0/2 |

What this supported:

- `10`, `20`, `25`, `30`, `50`, `60` and `70` each changed behavior in at least one scenario on at least one model. None was removed.
- `40-review-sorting.md` and `15-determinism.md` showed **no measured lift**, including `15` on top of `AGENT.md`. They stay: `40` defines the three categories the other roles use, and `15` states a standing project rule. Revisit both with scenarios drawn from real failures.
- Only redundant wording was cut: "in any language" from `25`, and a twice-stated shortcut rule and a restatement of its first sentence from `50`. Their scenarios scored the same on Haiku 4.5 before and after.
