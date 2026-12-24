"""Host update visibility — pending OS packages and unpinned container images, read-only.

NAVIG does not apply OS updates (unattended-upgrades does that well); it makes them visible:
how many packages are pending and how many are security fixes, whether a reboot has been
waiting, and which containers run on a tag that can change under them (``:latest``). One
shared summary feeds ``navig update system`` and the daily ``release_updates`` notice.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

#: A reboot that has waited longer than this is worth telling the operator about.
REBOOT_NAG_DAYS = 7.0


@dataclass
class HostUpdates:
    host: str
    manager: str | None = None
    upgradable: int | None = None
    security: int | None = None
    reboot_required: bool = False
    reboot_age_days: float | None = None
    containers: int | None = None
    docker: bool = True
    unpinned: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def attention(self) -> list[str]:
        """What deserves a notice (empty = nothing to say)."""
        out = []
        if self.security:
            out.append(f"{self.security} security update{'s' if self.security != 1 else ''}")
        if self.reboot_required and (self.reboot_age_days or 0) >= REBOOT_NAG_DAYS:
            out.append(f"reboot pending {self.reboot_age_days:g} days")
        if self.unpinned:
            out.append(f"{len(self.unpinned)} container image{'s' if len(self.unpinned) != 1 else ''} unpinned")
        return out

    def fingerprint(self) -> str:
        return "|".join([self.host, str(self.security or 0), str(self.reboot_required), ",".join(sorted(self.unpinned))])

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host, "manager": self.manager, "upgradable": self.upgradable,
            "security": self.security, "reboot_required": self.reboot_required,
            "reboot_age_days": self.reboot_age_days, "containers": self.containers,
            "docker": self.docker, "unpinned": list(self.unpinned), "errors": list(self.errors),
            "attention": self.attention,
        }


def summarize(host: str, samples: Sequence[Any], failures: Sequence[Any]) -> HostUpdates:
    h = HostUpdates(host=host)
    for s in samples:
        m, v = s.metric, s.value
        if m == "packages.manager":
            h.manager = str(v)
        elif m == "packages.upgradable":
            h.upgradable = int(v)
        elif m == "packages.security":
            h.security = int(v)
        elif m == "packages.reboot_required":
            h.reboot_required = bool(int(v))
        elif m == "packages.reboot_age_days":
            h.reboot_age_days = float(v)
        elif m == "containers.running":
            h.containers = int(v)
        elif m == "containers.docker" and v == "absent":
            h.docker = False
        elif m.startswith("container.") and m.endswith(".unpinned_image"):
            name = m[len("container."):-len(".unpinned_image")]
            h.unpinned.append(f"{name} ({v})")
    for f in failures:
        h.errors.append(f"{f.check}: {f.reason}")
    return h


async def collect_host_updates(host: str | None, config: Any = None) -> HostUpdates:
    from navig.monitoring.checks import _local_label, collect_with_errors

    samples, failures = await collect_with_errors(host, ("packages", "containers"), config=config)
    label = samples[0].host if samples else (host or _local_label(None))
    return summarize(label, samples, failures)


def collect_many(hosts: Sequence[str | None], config: Any = None) -> list[HostUpdates]:
    async def _all():
        return await asyncio.gather(*(collect_host_updates(h, config) for h in hosts))

    return list(asyncio.run(_all()))
