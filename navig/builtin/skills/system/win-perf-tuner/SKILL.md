---
name: win-perf-tuner
description: Audit and apply a short list of reversible Windows speed settings (power plan, file-system cache, kernel paging, GPU scheduling, animations) and put the earlier values back.
version: 2.0.0
user-invocable: true
navig-commands:
  - navig system perf
  - navig system perf apply
  - navig system perf revert
os: [windows]
tool_id: win_perf_tuner
---

# Skill: win-perf-tuner

## Purpose

Show and change a short list of Windows speed settings. The first change writes down what each setting was, and `revert` puts exactly that back.

For a slow PC look at the usual causes first: `navig system tuneup` checks memory, disk, updates, start-up programs and junk.

## Settings

| Target | What it changes | Administrator? | Visible after |
|--------|-----------------|----------------|---------------|
| `power` | Ultimate Performance power plan. Uses more battery on a laptop. | No | At once |
| `kernel` | Larger file-system cache; the Windows core stays in memory | Yes | Restart |
| `gpu` | The graphics card schedules its own work | Yes | Restart |
| `fx` | No minimise, menu, drop-down and list animations. Transparency and shadows stay. | No | Sign out |

## Commands

```
navig system perf                          # every setting and what it is now
navig system perf apply --dry-run          # what would change
navig system perf apply                    # change them, after a question
navig system perf apply --target power     # one group only
navig system perf revert                   # put back what apply changed
```

`--yes` skips the question and `--json` prints data.

## Rules

- Run `navig system perf apply --dry-run` first and show the result before changing anything.
- On a laptop, ask before the `power` target: it shortens battery life.
- `kernel` and `gpu` need a terminal run as administrator. Without it they are reported as not changed and the other targets still run.
- `revert` leaves a setting alone when `apply` never changed it.

## By hand

The NVIDIA driver keeps its own setting: NVIDIA Control Panel, Manage 3D settings, Power management mode, Prefer maximum performance.
