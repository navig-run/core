"""Windows context-menu manager — shared engine behind the CLI, the MCP tools and
the NAVIG OS page.

Public surface (everything throws :class:`~navig.contextmenu.transaction.Refused`
rather than writing when a precondition fails):

::

    from navig.contextmenu import audit, plan, apply, verify, rollback

    inv = audit()                        # read-only discovery
    plan_ = plan("developer-optimized")  # dry-run diff, nothing written
    tx = apply(plan_, confirm=True)      # snapshot → write → verify
    rollback(tx.id)                      # inverse, verified
"""

from __future__ import annotations

from navig.contextmenu.inventory import Inventory, audit, find_entry
from navig.contextmenu.model import (
    CONTEXT_LABELS,
    Capability,
    Context,
    Edit,
    EditAction,
    Entry,
    HandlerKind,
    Operation,
    OpKind,
    RegistryRef,
    Risk,
)
from navig.contextmenu.policy import (
    BUILTIN_PROFILES,
    Intent,
    Profile,
    load_profile,
    resolve,
    save_custom_profile,
)
from navig.contextmenu.transaction import (
    ApplyResult,
    Plan,
    Refused,
    Transaction,
    apply,
    build_plan,
    history,
    rollback,
    status,
    verify,
)

__all__ = [
    "BUILTIN_PROFILES",
    "CONTEXT_LABELS",
    "ApplyResult",
    "Capability",
    "Context",
    "Edit",
    "EditAction",
    "Entry",
    "HandlerKind",
    "Intent",
    "Inventory",
    "OpKind",
    "Operation",
    "Plan",
    "Profile",
    "Refused",
    "RegistryRef",
    "Risk",
    "Transaction",
    "apply",
    "audit",
    "build_plan",
    "find_entry",
    "history",
    "load_profile",
    "resolve",
    "rollback",
    "save_custom_profile",
    "status",
    "verify",
]
