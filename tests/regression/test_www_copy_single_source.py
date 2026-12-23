"""navig.run components take their wording from ``content/copy.ts``.

The hero headline, the install box's buttons and screen-reader messages, the install
method descriptions and two pages' metadata were literals in components, so editing the
site's copy file did not change what visitors read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_WWW = Path(__file__).resolve().parents[3] / "web" / "www"

_MOVED = {
    "components/home/hero.tsx": ("Your AI operator.", "Your machines."),
    "components/home/install-box.tsx": (
        "Install command copied",
        "Or hand it to your AI coding agent.",
        "Copy prompt",
        "Press Ctrl+C",
    ),
    "components/home/install.tsx": ("Install command copied", "Press Ctrl+C"),
    "components/marketing/quick-install.tsx": (
        "Bootstraps Python and NAVIG",
        "Works on any machine with",
        "no Python needed'",
    ),
    "app/buy/page.tsx": ("secure checkout", "Pick your NAVIG Harbor tier"),
    "app/clients/page.tsx": ("NAVIG for every coding client", "One loopback endpoint"),
}


@pytest.mark.parametrize("relative", sorted(_MOVED))
def test_component_takes_its_wording_from_the_copy_file(relative: str) -> None:
    path = _WWW / relative
    if not path.is_file():
        pytest.skip("web/www is not part of this checkout")
    source = path.read_text(encoding="utf-8")
    copy = (_WWW / "content" / "copy.ts").read_text(encoding="utf-8")
    assert "@/content/copy" in source
    for text in _MOVED[relative]:
        assert text not in source, f"{relative} hardcodes {text!r}; move it to content/copy.ts"
        assert text.rstrip("'") in copy, f"{text!r} is missing from content/copy.ts"
