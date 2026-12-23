"""The Windows signing scripts, run for real against stubbed signer/verifier scripts.

Subjects (non-core, so ``scripts/ci-local.mjs`` carries the INVARIANT_GUARDS edge):
``packaging/signing/release-gate.ps1``, ``packaging/signing/Set-ProductionIdentity.ps1``
and ``apps/os/scripts/sign-release.ps1``. Each is copied into a throwaway repo layout;
no certificate, signing key or real signer is touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PWSH = shutil.which("pwsh")

pytestmark = pytest.mark.skipif(
    PWSH is None or os.name != "nt", reason="the signing scripts are Windows PowerShell 7"
)


def _layout(tmp_path: Path) -> Path:
    signing = tmp_path / "packaging" / "signing"
    signing.mkdir(parents=True)
    for name in ("release-gate.ps1", "Set-ProductionIdentity.ps1", "policy.json"):
        shutil.copy(REPO / "packaging" / "signing" / name, signing / name)
    return signing


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _run(script: Path, *args: str, env: dict[str, str] | None = None):
    return subprocess.run(
        [PWSH, "-NoProfile", "-File", str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **(env or {})},
        timeout=120,
    )


_UNSIGNED_VERIFIER = """param($Path, $Mode, [switch]$Json, $Policy)
'{"enforcement":"not-enforced","artifacts":[{"status":"UNSIGNED","pass":false,"problems":[],"isDevelopmentCert":false}]}'
exit 1
"""


@pytest.mark.parametrize(("block_unsigned", "exit_code"), [(True, 1), (False, 0)])
def test_the_gate_honours_block_unsigned_now_without_a_certificate(
    tmp_path: Path, block_unsigned: bool, exit_code: int
) -> None:
    signing = _layout(tmp_path)
    _stub(signing / "verify-signature.ps1", _UNSIGNED_VERIFIER)
    policy = json.loads((signing / "policy.json").read_text(encoding="utf-8"))
    assert policy["production"]["enforced"] is False  # the case under test
    policy["artifacts"]["directDownload"]["blockUnsignedNow"] = block_unsigned
    (signing / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "app-setup.exe").write_bytes(b"MZ unsigned")

    proc = _run(signing / "release-gate.ps1", "-Path", str(bundle), "-NoWrite")

    assert proc.returncode == exit_code, proc.stdout + proc.stderr


@pytest.mark.parametrize("have_key", [True, False])
def test_sign_release_finds_the_os_bundle_and_resigns_the_updater_signature(
    tmp_path: Path, have_key: bool
) -> None:
    signing = _layout(tmp_path)
    ok = "param($Path, $Mode, $Method, $Product)\nexit 0\n"
    _stub(signing / "verify-signature.ps1", ok)
    _stub(signing / "release-gate.ps1", ok)
    _stub(
        signing / "sign-artifact.ps1",
        "param($Path, $Mode, $Method)\nAdd-Content -LiteralPath $Path -Value 'authenticode'\nexit 0\n",
    )
    script = tmp_path / "apps" / "os" / "scripts" / "sign-release.ps1"
    script.parent.mkdir(parents=True)
    shutil.copy(REPO / "apps" / "os" / "scripts" / "sign-release.ps1", script)
    nsis = tmp_path / "apps" / "os" / "src-tauri" / "target" / "release" / "bundle" / "nsis"
    nsis.mkdir(parents=True)
    installer = nsis / "app-setup.exe"
    installer.write_bytes(b"MZ")
    sig = nsis / "app-setup.exe.sig"
    sig.write_text("stale", encoding="utf-8")
    # A stand-in for `cargo tauri signer sign <file>`: records the bytes it signed.
    bin_dir = tmp_path / "bin"
    _stub(bin_dir / "cargo.cmd", '@echo off\r\ncopy /y "%~4" "%~4.sig" >nul\r\n')
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TAURI_SIGNING_PRIVATE_KEY": "test-key" if have_key else "",
        "TAURI_SIGNING_PRIVATE_KEY_PATH": "",
    }

    # No -BundlePath: the default must resolve to apps/os, as release-os.yml calls it.
    proc = _run(script, env=env)

    if have_key:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert sig.read_bytes() == installer.read_bytes()  # signed AFTER Authenticode
    else:
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert not sig.exists()  # a stale signature never ships


def test_enrollment_proof_is_verified_against_the_proposed_subject(tmp_path: Path) -> None:
    signing = _layout(tmp_path)
    _stub(
        signing / "verify-signature.ps1",
        """param($Path, $Mode, [switch]$Json, $Policy)
if (-not $Policy) { $Policy = Join-Path $PSScriptRoot 'policy.json' }
$prefix = (Get-Content -LiteralPath $Policy -Raw | ConvertFrom-Json).production.expectedCertificateSubjectPrefix
$subject = 'CN=Example Legal Entity, C=FR'
$status = if ($subject -like "$prefix*") { 'SIGNED_AND_VERIFIED' } else { 'WRONG_PUBLISHER' }
@{ artifacts = @(@{ status = $status; signerSubject = $subject; signerThumbprint = 'AB'; problems = @() }) } | ConvertTo-Json -Depth 4
exit $(if ($status -eq 'SIGNED_AND_VERIFIED') { 0 } else { 1 })
""",
    )
    proof = tmp_path / "proof.exe"
    proof.write_bytes(b"MZ")

    proc = _run(
        signing / "Set-ProductionIdentity.ps1",
        "-Method", "artifact-signing",
        "-Endpoint", "https://weu.codesigning.azure.net",
        "-Account", "exampleaccount",
        "-Profile", "exampleprofile",
        "-ExpectedSubjectPrefix", "CN=Example Legal Entity",
        "-Artifact", str(proof),
        "-DryRun",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
