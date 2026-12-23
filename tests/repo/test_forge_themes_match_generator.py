"""The committed Forge theme JSONs are what ``generate:themes`` would write.

The generator overwrites them from ``theme-registry.js``; a palette edited only in the
JSON (NAVIG Dark's navy) was one regeneration away from being undone.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_FORGE = Path(__file__).resolve().parents[3] / "tools" / "forge"

_SCRIPT = """
const fs = require('fs'), path = require('path')
const { buildThemeJson } = require('./scripts/theme-build')
const { REGISTRY } = require('./scripts/theme-registry')
let stale = []
for (const entry of REGISTRY) {
  for (const variant of Object.keys(entry.palette)) {
    const dir = path.join('themes', entry.dir, 'themes')
    const file = fs.readdirSync(dir).find((f) => f.endsWith(`-${variant}-color-theme.json`))
    const committed = JSON.parse(fs.readFileSync(path.join(dir, file), 'utf8'))
    const built = buildThemeJson(entry, variant)
    const same = require('util').isDeepStrictEqual(JSON.parse(JSON.stringify(built)), committed)
    if (!same) stale.push(`${entry.dir}/${file}`)
  }
}
console.log(REGISTRY.length + ' ' + stale.join(' '))
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="the generator is a Node script")
def test_committed_themes_are_the_generators_output() -> None:
    if not (_FORGE / "scripts" / "theme-registry.js").is_file():
        pytest.skip("tools/forge is not part of this checkout")
    run = subprocess.run(
        [shutil.which("node"), "-e", _SCRIPT],
        cwd=_FORGE,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    count, *stale = run.stdout.split()
    assert int(count) > 1, "the theme registry came back empty"
    assert not stale, f"regenerating would change {stale}: update theme-registry.js with them"
