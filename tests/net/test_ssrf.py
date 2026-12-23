"""
tests/net/test_ssrf.py
──────────────────────
Tests for navig.net.ssrf — SSRF guard (Item 6).

No network I/O: DNS resolution is monkeypatched throughout.
"""
from __future__ import annotations

import socket
from unittest.mock import patch

import pytest

from navig.net.ssrf import (
    SsrfBlockedError,
    SsrfPolicy,
    _is_blocked,
    _parse_ip,
    check_url,
    is_safe_url,
    resolve_host,
)

# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────


def _mock_resolve(ip: str):
    """Patch resolve_host to always return a single IP."""
    return patch("navig.net.ssrf.resolve_host", return_value=[ip])


# ──────────────────────────────────────────────────────────────────────────────
# _parse_ip
# ──────────────────────────────────────────────────────────────────────────────


class TestParseIp:
    def test_ipv4(self):
        from ipaddress import IPv4Address
        assert _parse_ip("1.2.3.4") == IPv4Address("1.2.3.4")

    def test_ipv6(self):
        from ipaddress import IPv6Address
        assert _parse_ip("::1") == IPv6Address("::1")

    def test_invalid_returns_none(self):
        assert _parse_ip("not-an-ip") is None


# ──────────────────────────────────────────────────────────────────────────────
# _is_blocked
# ──────────────────────────────────────────────────────────────────────────────


class TestIsBlocked:
    @pytest.mark.parametrize("ip", [
        "127.0.0.1",
        "127.255.255.255",
        "10.0.0.1",
        "10.255.255.255",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "169.254.0.1",        # cloud metadata
        "100.64.0.1",         # shared address space
        "::1",                # IPv6 loopback
        "fe80::1",            # IPv6 link-local
        "fc00::1",            # IPv6 unique local
    ])
    def test_blocked_ips(self, ip):
        addr = _parse_ip(ip)
        assert addr is not None
        assert _is_blocked(addr), f"{ip} should be blocked"

    @pytest.mark.parametrize("ip", [
        "8.8.8.8",
        "1.1.1.1",
        "93.184.216.34",   # example.com
        "2600:1f18::1",    # AWS public IPv6
    ])
    def test_public_ips_not_blocked(self, ip):
        addr = _parse_ip(ip)
        assert addr is not None
        assert not _is_blocked(addr), f"{ip} should NOT be blocked"


class TestIpv6EmbeddedIpv4Bypass:
    """An IPv6 address that TUNNELS a private IPv4 (IPv4-mapped / 6to4 / Teredo / NAT64) is a
    classic SSRF bypass: the IPv6 matches no blocked net, yet the connection reaches the
    embedded internal IPv4. The embedded IPv4 must be unwrapped and re-checked."""

    @pytest.mark.parametrize("ip,why", [
        ("2002:7f00:0001::", "6to4 -> 127.0.0.1 loopback"),
        ("2002:a9fe:a9fe::", "6to4 -> 169.254.169.254 cloud metadata"),
        ("64:ff9b::a9fe:a9fe", "NAT64 -> 169.254.169.254 cloud metadata"),
        ("64:ff9b::7f00:1", "NAT64 -> 127.0.0.1 loopback"),
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", "Teredo -> TEST-NET client 192.0.2.45"),
        ("::ffff:127.0.0.1", "IPv4-mapped loopback"),
        ("::ffff:169.254.169.254", "IPv4-mapped cloud metadata"),
    ])
    def test_tunneled_private_ipv4_is_blocked(self, ip, why):
        addr = _parse_ip(ip)
        assert addr is not None
        assert _is_blocked(addr), f"{ip} ({why}) must be blocked"

    @pytest.mark.parametrize("ip,why", [
        ("2002:0808:0808::", "6to4 embedding PUBLIC 8.8.8.8 — no false positive"),
        ("2606:4700:4700::1111", "plain public IPv6 (Cloudflare) — no false positive"),
    ])
    def test_public_embedded_or_plain_ipv6_allowed(self, ip, why):
        addr = _parse_ip(ip)
        assert addr is not None
        assert not _is_blocked(addr), f"{ip} ({why}) must NOT be blocked"


class TestOperatorNat64Prefix:
    """NAT64 deployments may use an operator-specific Pref64 instead of 64:ff9b::/96. A
    hostname resolving into that prefix reaches the embedded IPv4 through the translator,
    so a configured prefix must be unwrapped and re-checked like the well-known one."""

    def test_configured_96_prefix_tunnelling_metadata_is_blocked(self):
        policy = SsrfPolicy(nat64_prefixes=("2001:db8:64::/96",))
        with _mock_resolve("2001:db8:64::a9fe:a9fe"):
            with pytest.raises(SsrfBlockedError):
                check_url("http://rebind.example/", policy)

    def test_configured_64_prefix_uses_rfc6052_layout(self):
        # /64: IPv4 bits sit in bytes 9..12 (byte 8 is the reserved "u" octet).
        policy = SsrfPolicy(nat64_prefixes=("2001:db8:1:2::/64",))
        with _mock_resolve("2001:db8:1:2:a9:fea9:fe00:0"):
            with pytest.raises(SsrfBlockedError):
                check_url("http://rebind.example/", policy)

    def test_configured_prefix_embedding_public_ipv4_is_allowed(self):
        policy = SsrfPolicy(nat64_prefixes=("2001:db8:64::/96",))
        with _mock_resolve("2001:db8:64::808:808"):  # → 8.8.8.8
            check_url("http://public.example/", policy)

    def test_unconfigured_prefix_is_not_unwrapped(self):
        with _mock_resolve("2001:db8:64::808:808"):
            check_url("http://public.example/")  # default policy: no false positive

    def test_invalid_prefix_length_fails_loudly(self):
        with pytest.raises(ValueError):
            SsrfPolicy(nat64_prefixes=("2001:db8::/80",))


# ──────────────────────────────────────────────────────────────────────────────
# check_url
# ──────────────────────────────────────────────────────────────────────────────


class TestCheckUrl:
    def test_public_ip_ok(self):
        with _mock_resolve("8.8.8.8"):
            check_url("https://example.com/path")  # no exception

    def test_loopback_blocked(self):
        with _mock_resolve("127.0.0.1"):
            with pytest.raises(SsrfBlockedError) as exc_info:
                check_url("http://internal.corp/api")
            assert "127.0.0.1" in str(exc_info.value)

    def test_private_ip_blocked(self):
        with _mock_resolve("10.0.0.5"):
            with pytest.raises(SsrfBlockedError):
                check_url("https://secret.corp/data")

    def test_non_http_raises_value_error(self):
        with pytest.raises(ValueError, match="only permits http"):
            check_url("ftp://example.com/file")

    def test_missing_host_raises_value_error(self):
        with pytest.raises(ValueError, match="no host"):
            check_url("https:///no-host")

    def test_allow_private_network_bypasses_block(self):
        with _mock_resolve("10.0.0.1"):
            policy = SsrfPolicy(allow_private_network=True)
            check_url("http://internal.corp/", policy)  # must not raise

    def test_domain_allowlist_bypasses_block(self):
        with _mock_resolve("127.0.0.1"):
            policy = SsrfPolicy(allowed_domains=("internal.corp",))
            check_url("http://internal.corp/", policy)  # must not raise

    def test_domain_allowlist_does_not_bypass_other_hosts(self):
        with _mock_resolve("127.0.0.1"):
            policy = SsrfPolicy(allowed_domains=("safe.example.com",))
            with pytest.raises(SsrfBlockedError):
                check_url("http://other.corp/", policy)

    def test_default_policy_used_when_none(self):
        with _mock_resolve("192.168.1.1"):
            with pytest.raises(SsrfBlockedError):
                check_url("http://router.local/")

    def test_host_resolving_to_nat64_metadata_is_blocked(self):
        # The realistic attack: a hostname resolves to an IPv6 that NAT64-tunnels the cloud
        # metadata endpoint. check_url must block it via the embedded-IPv4 unwrap.
        with _mock_resolve("64:ff9b::a9fe:a9fe"):
            with pytest.raises(SsrfBlockedError):
                check_url("https://evil.example/steal-creds")


# ──────────────────────────────────────────────────────────────────────────────
# is_safe_url
# ──────────────────────────────────────────────────────────────────────────────


class TestIsSafeUrl:
    def test_public_true(self):
        with _mock_resolve("8.8.8.8"):
            assert is_safe_url("https://example.com/") is True

    def test_private_false(self):
        with _mock_resolve("10.0.0.1"):
            assert is_safe_url("http://private.corp/") is False

    def test_invalid_scheme_false(self):
        assert is_safe_url("ftp://example.com/") is False

    def test_unresolvable_host_returns_false_not_raise(self):
        # resolve_host raises socket.gaierror (an OSError). The non-raising filter must
        # return False (can't verify → treat as unsafe), never propagate the exception.
        with patch("navig.net.ssrf.resolve_host", side_effect=socket.gaierror("no such host")):
            assert is_safe_url("http://nope.invalid/") is False


# ──────────────────────────────────────────────────────────────────────────────
# resolve_host (real DNS — skipped in CI via monkeypatch or by OS)
# ──────────────────────────────────────────────────────────────────────────────


class TestResolveHost:
    def test_returns_list_of_strings(self):
        # Use a stable public host; if DNS unavailable the test is skipped
        try:
            results = resolve_host("dns.google")
        except socket.gaierror:
            pytest.skip("DNS not available in this environment")
        assert isinstance(results, list)
        assert all(isinstance(r, str) for r in results)


# ──────────────────────────────────────────────────────────────────────────────
# SsrfBlockedError attributes
# ──────────────────────────────────────────────────────────────────────────────


class TestSsrfBlockedError:
    def test_attributes(self):
        err = SsrfBlockedError("http://x.com", "192.168.1.1")
        assert err.url == "http://x.com"
        assert err.resolved_ip == "192.168.1.1"
        assert "http://x.com" in str(err)
        assert "192.168.1.1" in str(err)

    def test_no_ip(self):
        err = SsrfBlockedError("http://x.com")
        assert err.resolved_ip == ""
        assert "http://x.com" in str(err)
