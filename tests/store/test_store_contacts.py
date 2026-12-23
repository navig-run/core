"""Tests for store/contacts.py — pure helpers and ContactStore CRUD."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from navig.store.contacts import (
    ContactStore,
    _parse_route_string,
    normalize_phone,
)

# ──────────────────────────────────────────────────────────────────────────────
# normalize_phone
# ──────────────────────────────────────────────────────────────────────────────


class TestNormalizePhone:
    def test_strips_hyphens(self):
        assert normalize_phone("123-456-7890") == "1234567890"

    def test_strips_spaces(self):
        assert normalize_phone("123 456 7890") == "1234567890"

    def test_strips_parens(self):
        assert normalize_phone("(123)456-7890") == "1234567890"

    def test_preserves_leading_plus(self):
        assert normalize_phone("+33 6 12 34 56 78") == "+33612345678"

    def test_empty_string(self):
        assert normalize_phone("") == ""

    def test_none_returns_empty(self):
        assert normalize_phone(None) == ""  # type: ignore[arg-type]

    def test_only_non_digits(self):
        assert normalize_phone("---") == ""

    def test_plain_digits_unchanged(self):
        assert normalize_phone("0612345678") == "0612345678"

    # -- a "+" that is not the very first character ------------------------
    # These used to lose the country code entirely: the old test was
    # `raw.startswith("+")`, so "(+33)6…" normalised to "336…" — a different,
    # undialable number that also never de-duplicated against "+336…".

    def test_plus_inside_parentheses_is_still_international(self):
        assert normalize_phone("(+33)612345678") == "+33612345678"

    def test_tel_uri_prefix_is_still_international(self):
        assert normalize_phone("tel:+33612345678") == "+33612345678"

    def test_double_zero_international_prefix_becomes_plus(self):
        """"00" is the international prefix; storing "0033…" made a duplicate
        of "+33…" that could never be recognised as the same number."""
        assert normalize_phone("00 33 6 12 34 56 78") == "+33612345678"

    # -- dialling instructions are not part of the number ------------------

    def test_extension_is_dropped(self):
        assert normalize_phone("+1-555-123-4567 ext. 99") == "+15551234567"

    def test_x_extension_is_dropped(self):
        assert normalize_phone("+1 555 1234 x99") == "+15551234"

    def test_extension_touching_the_last_digit_is_dropped(self):
        """`\\b` never matches between a digit and a letter, so a marker written
        flush against the number welded the extension onto it."""
        assert normalize_phone("+1-555-123-4567ext.99") == "+15551234567"
        assert normalize_phone("+1-555-123-4567x99") == "+15551234567"
        assert normalize_phone("+1-555-123-4567EXT99") == "+15551234567"

    def test_dtmf_pause_is_dropped(self):
        assert normalize_phone("+33612345678,123") == "+33612345678"

    # -- digits that are not ASCII -----------------------------------------

    def test_non_ascii_digits_are_transliterated(self):
        r"""`re.sub(r"\D", ...)` is Unicode-aware, so Arabic-Indic numerals
        passed straight through and were stored as an undialable "number"."""
        assert normalize_phone("٠٦١٢") == "0612"

    # -- E.164 has a maximum length ----------------------------------------

    def test_too_long_is_refused(self):
        assert normalize_phone("+123456789012345678901") == ""

    def test_the_longest_valid_number_is_kept(self):
        assert normalize_phone("+" + "1" * 15) == "+" + "1" * 15

    def test_a_letters_only_string_is_refused(self):
        assert normalize_phone("not a phone") == ""


# ──────────────────────────────────────────────────────────────────────────────
# _parse_route_string
# ──────────────────────────────────────────────────────────────────────────────


class TestParseRouteString:
    def test_simple(self):
        network, address = _parse_route_string("whatsapp:+33612345678")
        assert network == "whatsapp"
        assert address == "+33612345678"

    def test_lowercases_network(self):
        network, _ = _parse_route_string("Discord:123456789")
        assert network == "discord"

    def test_no_colon_raises(self):
        with pytest.raises(ValueError, match="network:address"):
            _parse_route_string("nodivider")

    def test_empty_network_raises(self):
        with pytest.raises(ValueError):
            _parse_route_string(":address")

    def test_empty_address_raises(self):
        with pytest.raises(ValueError):
            _parse_route_string("network:")

    def test_colon_in_address_kept(self):
        # telegram:user:123 → network=telegram, address=user:123
        network, address = _parse_route_string("telegram:user:123")
        assert network == "telegram"
        assert address == "user:123"

    def test_strips_whitespace(self):
        network, address = _parse_route_string("  email : alice@example.com ")
        assert network == "email"
        assert address == "alice@example.com"

    def test_canonicalises_phone_for_phone_network(self):
        # A phone address on a phone network is normalised at the parse choke point
        # so CLI / YAML / routes[] writes match the deck's normalised form.
        assert _parse_route_string("sms:+1 (555) 123-4567") == ("sms", "+15551234567")
        assert _parse_route_string("whatsapp:+33 6 12 34 56 78") == ("whatsapp", "+33612345678")

    def test_does_not_normalise_non_phone_networks(self):
        # normalize_phone would DESTROY an email (→ ""); non-phone networks are verbatim.
        assert _parse_route_string("email:a.b@c.com") == ("email", "a.b@c.com")
        assert _parse_route_string("discord:123456789") == ("discord", "123456789")
        assert _parse_route_string("matrix:@user:server.org") == ("matrix", "@user:server.org")

    def test_phone_network_non_phone_address_is_preserved(self):
        # A WhatsApp group id / handle (has letters or '@') on a phone network must
        # NOT be phone-normalised — it would be mangled/blanked.
        assert _parse_route_string("whatsapp:12345-678@g.us") == ("whatsapp", "12345-678@g.us")

    def test_phone_normalisation_never_blanks_the_address(self):
        # normalize_phone("()") == "" — but a route address must never become empty.
        assert _parse_route_string("sms:()") == ("sms", "()")


# ──────────────────────────────────────────────────────────────────────────────
# ContactStore
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def store(tmp_path):
    return ContactStore(db_path=tmp_path / "contacts.db")


class TestContactStoreAdd:
    def test_add_returns_contact(self, store):
        c = store.add_contact("alice", "Alice Dupont")
        assert c.alias == "alice"
        assert c.display_name == "Alice Dupont"

    def test_add_with_routes(self, store):
        c = store.add_contact(
            "bob", "Bob", routes=["whatsapp:+33600000000", "discord:99999"]
        )
        assert len(c.routes) == 2
        networks = {r.network for r in c.routes}
        assert "whatsapp" in networks
        assert "discord" in networks

    def test_add_strips_at_prefix(self, store):
        c = store.add_contact("@charlie", "Charlie")
        assert c.alias == "charlie"

    def test_add_with_default_network(self, store):
        c = store.add_contact("dave", routes=["telegram:@dave"], default_network="telegram")
        assert c.default_network == "telegram"

    def test_duplicate_alias_raises(self, store):
        store.add_contact("eve", "Eve")
        with pytest.raises(Exception):
            store.add_contact("eve", "Eve Duplicate")

    def test_phone_route_dedups_across_formats(self, store):
        # Adding the SAME number in two formats must collapse to ONE route: both
        # canonicalise to +15551234567, so the UNIQUE(contact_id,network,address)
        # constraint dedups them (before this fix they stored as two routes).
        store.add_contact("frank", "Frank")
        store.add_route("frank", "sms:+1 (555) 123-4567")
        store.add_route("frank", "sms:+15551234567")
        routes = store.resolve_alias("frank").routes
        sms = [r for r in routes if r.network == "sms"]
        assert len(sms) == 1
        assert sms[0].address == "+15551234567"

    def test_two_spellings_of_one_number_in_add_contact_store_one_route(self, store):
        # A plain bulk INSERT hit UNIQUE after the contact row committed, which
        # raised and left the contact with no routes at all.
        c = store.add_contact(
            "bob", "Bob", routes=["sms:+1 (555) 123-4567", "sms:+15551234567"]
        )
        assert [(r.network, r.address) for r in c.routes] == [("sms", "+15551234567")]


class TestLegacyPhoneRouteMigration:
    """A v2 book can hold phone routes stored before addresses were canonicalised."""

    def _legacy_book(self, tmp_path):
        path = tmp_path / "contacts.db"
        s = ContactStore(db_path=path)
        s.add_contact("frank", "Frank")
        s.add_contact("gina", "Gina")
        s.close()
        conn = sqlite3.connect(path)
        frank, gina = (conn.execute("SELECT id FROM contacts WHERE alias = ?", (a,))
                       .fetchone()[0] for a in ("frank", "gina"))
        conn.executemany(
            "INSERT INTO contact_routes (contact_id, network, address, priority, meta_json) "
            "VALUES (?, ?, ?, ?, '{}')",
            [(frank, "sms", "+1 (555) 123-4567", 0),
             (gina, "sms", "+15550001111", 0),
             (gina, "whatsapp", "+1 555 000 1111", 1),
             (gina, "sms", "+1 555 000-1111", 2),
             (gina, "discord", "12 34", 3)],
        )
        conn.execute("UPDATE schema_version SET version = 2")
        conn.commit()
        conn.close()
        return path

    def test_open_canonicalises_and_dedups_legacy_routes(self, tmp_path):
        path = self._legacy_book(tmp_path)
        s = ContactStore(db_path=path)
        gina = {(r.network, r.address, r.priority) for r in s.resolve_alias("gina").routes}
        assert gina == {("sms", "+15550001111", 0), ("whatsapp", "+15550001111", 1),
                        ("discord", "12 34", 3)}
        # The legacy row is removable by the string it was written with.
        assert s.remove_route("frank", "sms:+1 (555) 123-4567") is True
        assert s.resolve_alias("frank").routes == []
        s.close()
        conn = sqlite3.connect(path)
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] \
            == ContactStore.SCHEMA_VERSION
        conn.close()

    def test_the_migration_is_idempotent(self, tmp_path):
        from navig.store.contacts import canonicalize_phone_routes

        path = self._legacy_book(tmp_path)
        ContactStore(db_path=path).close()
        conn = sqlite3.connect(path)
        assert canonicalize_phone_routes(conn) == 0
        conn.close()


class TestContactStoreResolve:
    def test_resolve_existing(self, store):
        store.add_contact("frank", "Frank")
        c = store.resolve_alias("frank")
        assert c is not None
        assert c.display_name == "Frank"

    def test_resolve_missing_returns_none(self, store):
        assert store.resolve_alias("ghost") is None

    def test_resolve_case_insensitive(self, store):
        store.add_contact("grace", "Grace")
        c = store.resolve_alias("GRACE")
        assert c is not None

    def test_resolve_strips_at(self, store):
        store.add_contact("hank", "Hank")
        c = store.resolve_alias("@hank")
        assert c is not None


class TestContactStoreRemove:
    def test_remove_existing(self, store):
        store.add_contact("ivan", "Ivan")
        assert store.remove_contact("ivan") is True
        assert store.resolve_alias("ivan") is None

    def test_remove_missing_returns_false(self, store):
        assert store.remove_contact("nobody") is False


class TestContactStoreList:
    def test_empty_list(self, store):
        assert store.list_contacts() == []

    def test_lists_added_contacts(self, store):
        store.add_contact("jack", "Jack")
        store.add_contact("kate", "Kate")
        contacts = store.list_contacts()
        aliases = {c.alias for c in contacts}
        assert "jack" in aliases
        assert "kate" in aliases

    def test_ordered_by_alias(self, store):
        store.add_contact("zebra", "Z")
        store.add_contact("alpha", "A")
        contacts = store.list_contacts()
        assert contacts[0].alias == "alpha"
        assert contacts[1].alias == "zebra"


class TestContactStoreSearch:
    def test_search_by_alias(self, store):
        store.add_contact("louis", "Louis")
        store.add_contact("laura", "Laura")
        results = store.search("loui")
        assert any(c.alias == "louis" for c in results)

    def test_search_by_display_name(self, store):
        store.add_contact("mike", "Michael Scott")
        results = store.search("Michael")
        assert any(c.alias == "mike" for c in results)

    def test_search_no_match(self, store):
        assert store.search("xyznomatch") == []


class TestContactStoreUpdate:
    def test_update_display_name(self, store):
        store.add_contact("nina", "Nina")
        updated = store.update_contact("nina", display_name="Nina Updated")
        assert updated is True
        c = store.resolve_alias("nina")
        assert c.display_name == "Nina Updated"

    def test_update_nonexistent_returns_false(self, store):
        updated = store.update_contact("ghost_user", display_name="X")
        assert updated is False


# ──────────────────────────────────────────────────────────────────────────────
# routes record what they ARE, not only where they go
# ──────────────────────────────────────────────────────────────────────────────


class TestRouteIdentifiers:
    """
    A route says where a message goes; an identifier says what the address IS.
    Recording both is what lets an address-book import recognise a contact that
    was added by hand, instead of filing the same person a second time.
    """

    def _store(self, tmp_path):
        return ContactStore(db_path=tmp_path / "contacts.db")

    def test_add_contact_records_an_identifier_per_route(self, tmp_path):
        store = self._store(tmp_path)
        store.add_contact(alias="alice", routes=["sms:+33612345678",
                                                 "email:alice@example.com"])
        with closing(sqlite3.connect(tmp_path / "contacts.db")) as conn:
            got = sorted(conn.execute(
                "SELECT kind, value_norm FROM contact_identifiers").fetchall())
            assert got == [("email", "alice@example.com"), ("phone", "+33612345678")]

    def test_add_route_records_one_too(self, tmp_path):
        store = self._store(tmp_path)
        store.add_contact(alias="alice")
        store.add_route("alice", "telegram:alice_tg")
        with closing(sqlite3.connect(tmp_path / "contacts.db")) as conn:
            assert conn.execute(
                "SELECT kind, value_norm FROM contact_identifiers").fetchall() == [
                    ("telegram", "alice_tg")]

    def test_a_telegram_handle_with_or_without_at_is_one_identifier(self, tmp_path):
        """"@Alice" and "alice" are the same handle, so one merge key."""
        store = self._store(tmp_path)
        store.add_contact(alias="alice", routes=["telegram:@Alice", "telegram:alice"])
        conn = sqlite3.connect(tmp_path / "contacts.db")
        assert conn.execute(
            "SELECT kind, value_norm FROM contact_identifiers").fetchall() == [
                ("telegram", "alice")]

    def test_transports_sharing_one_number_make_one_identifier(self, tmp_path):
        """sms, whatsapp, signal and imessage are all the same phone number."""
        store = self._store(tmp_path)
        store.add_contact(alias="alice", routes=[
            "sms:+33 6 12 34 56 78", "whatsapp:+33612345678",
            "signal:+33612345678"])
        with closing(sqlite3.connect(tmp_path / "contacts.db")) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM contact_routes").fetchone()[0] == 3
            assert conn.execute(
                "SELECT kind, value_norm FROM contact_identifiers").fetchall() == [
                    ("phone", "+33612345678")], "one address, however many transports"

    def test_a_network_that_is_not_an_address_kind_makes_no_identifier(self, tmp_path):
        """A discord tag identifies someone on discord, not an address we model."""
        store = self._store(tmp_path)
        store.add_contact(alias="alice", routes=["discord:alice#1234"])
        with closing(sqlite3.connect(tmp_path / "contacts.db")) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM contact_identifiers").fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM contact_routes").fetchone()[0] == 1

    def test_two_contacts_may_share_a_number_and_both_keep_their_route(self, tmp_path):
        """
        A household landline is legitimate. The identifier belongs to one of them
        — that is what makes it a merge key — but the route must not be refused,
        or a real case breaks to protect a bookkeeping rule.
        """
        store = self._store(tmp_path)
        store.add_contact(alias="alice", routes=["sms:+33612345678"])
        store.add_contact(alias="bob", routes=["sms:+33612345678"])

        assert [(r.network, r.address) for r in store.resolve_alias("bob").routes] == [
            ("sms", "+33612345678")]
        with closing(sqlite3.connect(tmp_path / "contacts.db")) as conn:
            owners = conn.execute(
                "SELECT c.alias FROM contact_identifiers i JOIN contacts c "
                "ON c.id = i.contact_id WHERE i.value_norm = '+33612345678'").fetchall()
            assert owners == [("alice",)], "the first to claim it keeps it"

    def test_an_unusable_phone_makes_no_identifier(self, tmp_path):
        store = self._store(tmp_path)
        store.add_contact(alias="alice")
        store.add_route("alice", "sms:notaphone")
        with closing(sqlite3.connect(tmp_path / "contacts.db")) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM contact_identifiers").fetchone()[0] == 0
