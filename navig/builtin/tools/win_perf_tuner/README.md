# win_perf_tuner

A few Windows speed settings: power plan, file-system cache, kernel paging, GPU scheduling, animations.
The command is `navig system perf`; the settings live in `navig/platform/perf_tuner.py`.

- `schema.json`: interface
- `tool.py`: one call per process
- `worker.py`: JSON lines in, JSON lines out
