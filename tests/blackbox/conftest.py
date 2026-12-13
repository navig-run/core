"""The blackbox engine ships as an optional extra, so this suite is conditional.

`navig.blackbox` raises on import when `navig_blackbox` is missing, and every module in
this directory imports it at module level — so on a runner that installed only `.[dev]`
pytest aborted the whole session with 10 collection errors (exit code 2) before a single
test ran. Ignoring the suite here keeps the rest of the run honest, and CI installs
`.[dev,blackbox]` so these tests still execute where the engine is available.
"""

from __future__ import annotations

import importlib.util

collect_ignore_glob = [] if importlib.util.find_spec("navig_blackbox") else ["test_*.py"]
