"""Compare web readers on the fixture corpus: correctness first, then time and memory.

    cd core
    py -3.13 tests/benchmarks/bench_adaptive_read.py run --mode adaptive --moli PATH --out a.json
    py -3.13 tests/benchmarks/bench_adaptive_read.py report a.json b.json ...

Modes: ``legacy`` (browser_fetch as shipped, switch off) · ``playwright`` (the new reader without a
light engine) · ``adaptive`` (HTTP, then Moli, then Playwright) · ``light`` (HTTP, then Moli: what
web_fetch gets) · ``moli`` / ``obscura`` (the engine alone, straight at the URL).

Every mode gets the same pages, a 30 s budget and no cache. Repetition 0 is reported as "cold" and
kept out of the statistics. Memory is the peak, sampled every 40 ms, of the processes a read
STARTED; the Python host is excluded because it is common to every mode. ``rss`` counts pages
shared between Chromium's processes once per process; ``private`` (Windows commit, Linux USS) does
not, so both are printed. A renderer that ended between two samples is "unknown", never zero.

Run one mode at a time on a quiet machine. Not collected by pytest.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import statistics
import sys
import threading
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "web"))

from read_site.pages import PAGES, Page  # noqa: E402
from read_site.server import ReadSite  # noqa: E402

from navig.browser.light_engine import (  # noqa: E402
    LightEngineError,
    LightRequest,
    MoliEngine,
    run_bounded,
)
from navig.net.ssrf import SsrfPolicy  # noqa: E402
from navig.tools import adaptive_read as ar  # noqa: E402

BUDGET = 30.0
LOCAL = SsrfPolicy(allow_private_network=True)


class TreeMeter(threading.Thread):
    """Peak memory and CPU time of every process started below this one."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.rss = self.private = 0
        self.cpu: dict[tuple[int, float], float] = {}
        self.done = threading.Event()
        self.me = psutil.Process()

    def run(self) -> None:
        while not self.done.wait(0.04):
            rss = private = 0
            for proc in self.me.children(recursive=True):
                try:
                    memory = proc.memory_info()
                    rss += memory.rss
                    private += getattr(memory, "private", None) or proc.memory_full_info().uss
                    times = proc.cpu_times()
                    self.cpu[(proc.pid, proc.create_time())] = times.user + times.system
                except psutil.Error:
                    continue
            self.rss, self.private = max(self.rss, rss), max(self.private, private)

    def stop(self) -> dict[str, float | None]:
        self.done.set()
        self.join()
        return {"rss_mb": round(self.rss / 2**20, 1), "private_mb": round(self.private / 2**20, 1),
                "cpu_s": round(sum(self.cpu.values()), 3)}


def _reader(mode: str, moli: str, obscura: str, sandbox: bool):
    engine = MoliEngine(moli, unsafe_no_sandbox=not sandbox)
    ar._light_engine = lambda: engine if mode in ("adaptive", "light") else None

    if mode in ("adaptive", "light", "playwright"):
        def read(url: str) -> dict:
            r = asyncio.run(ar.read_page(ar.ReadRequest(
                url, allow_browser=mode != "light", mode="text", policy=LOCAL, use_cache=False,
                deadline_s=BUDGET)))
            return {"claims": r.ok, "text": r.content, "final": r.final_url,
                    "bytes": sum(a.bytes_in for a in r.attempts),
                    "route": " > ".join(f"{a.engine}:{a.outcome}" for a in r.attempts)}
    elif mode == "legacy":
        import navig.tools.browser_fetch as legacy

        legacy.policy_from_config = lambda: LOCAL
        ar.adaptive_enabled = lambda: False

        def read(url: str) -> dict:
            r = asyncio.run(asyncio.wait_for(legacy.BrowserFetchTool().run({"url": url}), BUDGET))
            out = r.output or {}
            return {"claims": r.success, "text": out.get("content", ""), "final": out.get("url", ""),
                    "bytes": None, "route": out.get("method", "error")}
    elif mode == "moli":
        def read(url: str) -> dict:
            try:
                shot = engine.read(LightRequest(url, BUDGET, allow_private=True), threading.Event())
            except LightEngineError as exc:
                return {"claims": False, "text": "", "final": "", "bytes": None, "route": exc.code}
            text = ar._snapshot_text(shot.html, "text")
            return {"claims": bool(text) and (shot.status or 0) < 400, "text": text,
                    "final": shot.final_url, "bytes": shot.bytes_out, "route": "moli"}
    else:
        def read(url: str) -> dict:
            env = {"SYSTEMROOT": os.environ.get("SYSTEMROOT", "")} if os.name == "nt" else {}
            try:
                done = run_bounded(
                    [obscura, "fetch", "--dump", "html", "--allow-private-network", url], stdin=b"",
                    env=env, cwd=os.getcwd(), timeout_s=BUDGET, max_stdout=4 * 2**20,
                    max_rss=2**30, cancel=threading.Event())
            except LightEngineError as exc:
                return {"claims": False, "text": "", "final": "", "bytes": None, "route": exc.code}
            text = ar._snapshot_text(done.stdout.decode("utf-8", "replace"), "text")
            urls = re.findall(rb"https?://[^\s\"']+", done.stderr)
            return {"claims": done.returncode == 0 and bool(text), "text": text,
                    "final": urls[-1].decode() if urls else "", "bytes": len(done.stdout),
                    "route": "obscura"}
    return read


def _score(page: Page, got: dict, site: ReadSite) -> dict:
    facts = sum(fact in got["text"] for fact in page.facts)
    final = got["final"] == site.url(page.final or page.path)
    if page.expect == "abstain":
        return {"correct": not got["claims"], "false_success": got["claims"], "facts": 0, "final": None}
    whole = facts == len(page.facts)
    return {"correct": got["claims"] and whole and final, "false_success": got["claims"] and not whole,
            "facts": facts, "final": final}


def run(args: argparse.Namespace) -> None:
    read = _reader(args.mode, args.moli, args.obscura, args.sandbox)
    kinds = set(args.kinds.split(","))
    samples = []
    with ReadSite() as site:
        for repetition in range(args.runs + 1):
            for page in (p for p in PAGES if p.kind in kinds):
                before, meter, started = site.hits(page.path), TreeMeter(), time.perf_counter()
                meter.start()
                try:
                    got = read(site.url(page.path))
                except Exception as exc:  # noqa: BLE001 - a reader that raises is a missed page
                    got = {"claims": False, "text": "", "final": "", "bytes": None,
                           "route": type(exc).__name__}
                wall = (time.perf_counter() - started) * 1000
                samples.append({
                    "page": page.path, "kind": page.kind, "rep": repetition, "ms": round(wall, 1),
                    "route": got["route"], "bytes": got["bytes"], "wanted": len(page.facts),
                    "hits": site.hits(page.path) - before, **meter.stop(),
                    **_score(page, got, site)})
    from importlib.metadata import version

    host = {"os": platform.platform(), "python": platform.python_version(), "cores": psutil.cpu_count(),
            "ram_gb": round(psutil.virtual_memory().total / 2**30), "cpu": platform.processor(),
            "playwright": version("playwright"), "sandbox": args.sandbox}
    Path(args.out).write_text(json.dumps({"mode": args.mode, "host": host, "samples": samples}))


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]


def _memory(rows: list[dict], key: str) -> str:
    """Median MB. A renderer that ended between two samples was not measured, so it is not 0."""
    seen = [s[key] for s in rows if s[key] or s["route"].startswith("httpx:") and " > " not in s["route"]
            or s["route"] == "httpx"]
    return f"{statistics.median(seen):.0f}" if len(seen) >= len(rows) / 2 else "unknown"


def report(args: argparse.Namespace) -> None:
    print("| Mode | Pages | n | Correct | False success | Facts | Median ms | p95 ms | Cold median ms "
          "| RSS MB | Private MB | CPU s | s per correct page | Fallback |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for name in args.files:
        data = json.loads(Path(name).read_text())
        for kind in ("static", "js", "layout", "terminal"):
            rows = [s for s in data["samples"] if s["kind"] == kind]
            warm, cold = [s for s in rows if s["rep"]], [s for s in rows if not s["rep"]]
            if not warm:
                continue
            right = sum(s["correct"] for s in warm)
            wanted = sum(s["wanted"] for s in warm)
            spent = sum(s["ms"] for s in warm) / 1000
            both = sum("moli" in s["route"] and "playwright" in s["route"] for s in warm)
            print(f"| {data['mode']} | {kind} | {len(warm)} | {right}/{len(warm)} "
                  f"| {sum(s['false_success'] for s in warm)} | {sum(s['facts'] for s in warm)}/{wanted} "
                  f"| {statistics.median(s['ms'] for s in warm):.0f} | {_p95([s['ms'] for s in warm]):.0f} "
                  f"| {statistics.median(s['ms'] for s in cold):.0f} "
                  f"| {_memory(warm, 'rss_mb')} "
                  f"| {_memory(warm, 'private_mb')} "
                  f"| {statistics.mean(s['cpu_s'] for s in warm):.2f} "
                  f"| {f'{spent / right:.2f}' if right else 'none correct'} | {both}/{len(warm)} |")
        wrong = sorted({s["page"] for s in data["samples"] if not s["correct"]})
        print(f"\n{data['mode']} wrong on: {', '.join(wrong) or 'nothing'} · {data['host']}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(required=True)
    r = sub.add_parser("run")
    r.add_argument("--mode", required=True,
                   choices=["legacy", "playwright", "adaptive", "light", "moli", "obscura"])
    r.add_argument("--moli", default="")
    r.add_argument("--obscura", default="")
    r.add_argument("--sandbox", action="store_true", help="bubblewrap, as in production (Linux)")
    r.add_argument("--runs", type=int, default=5)
    r.add_argument("--kinds", default="static,js,layout,terminal")
    r.add_argument("--out", required=True)
    r.set_defaults(go=run)
    s = sub.add_parser("report")
    s.add_argument("files", nargs="+")
    s.set_defaults(go=report)
    args = parser.parse_args()
    args.go(args)


if __name__ == "__main__":
    main()
