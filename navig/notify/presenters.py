"""Plain words for messages whose producer writes them for a machine.

A few senders live outside this repository (a shell script calling ``navig notify send``)
and put raw fields in the text. Changing them means changing the operator's servers, so
their known shapes are read here. Only an exact shape is rewritten; anything else passes
through untouched, and the original text stays on the Feed row as ``raw_body``.
"""

from __future__ import annotations

import re
from typing import Any

#: ``autofix/<branch> · tests=N · commit=<sha>[ · <anything>]``
_AUTOFIX = re.compile(
    r"^(?P<branch>\S+/\S+)\s+·\s+tests=(?P<tests>\d*)\s+·\s+commit=(?P<commit>[0-9a-f]{0,40})(?P<rest>.*)$",
    re.DOTALL,
)


def _t(key: str, **fields: Any) -> str:
    from navig.core import i18n

    return i18n.t(key, **fields)


def present(
    type_key: str, title: str, body: str, data: dict[str, Any]
) -> tuple[str, str, dict[str, Any]]:
    if type_key != "autofix":
        return title, body, data
    m = _AUTOFIX.match((body or "").strip())
    if m is None:
        return title, body, data
    # "tests=0" has been seen on real pushes and nothing says whether it means "none ran"
    # or "none failed", so it is reported as what it is: no result.
    n = int(m["tests"] or 0)
    result = _t("tg.autofix.tests", n=n) if n else _t("tg.autofix.no_tests")
    lines = [_t("tg.autofix.pushed", result=result), m["branch"]]
    if m["commit"]:
        lines[1] += f" · {m['commit'][:8]}"
    lines.append(_t("tg.autofix.not_merged"))
    rest = m["rest"].strip(" ·\n")
    if rest:
        lines.append(rest)
    return title, "\n".join(lines), {**data, "raw_body": body}
