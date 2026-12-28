"""Which click a goal's browser stops at. Pure rules, so every case is data."""

from __future__ import annotations

import pytest

from navig.agent.tools import browser_gate as g

BUTTON = {"isButton": True, "tag": "button", "url": "https://shop.example/x"}
FILLED = [{"name": "Name", "value": "A"}]


def _kind(label, **facts):
    return g.classify({**BUTTON, "label": label, **facts})


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("Pay now", g.PAY), ("Payer 49,90 €", g.PAY), ("Оплатить", g.PAY),
        ("Place order", g.ORDER), ("Commander", g.ORDER), ("Réserver", g.ORDER), ("Buy now", g.ORDER),
        ("Send", g.SEND), ("Envoyer", g.SEND), ("Отправить", g.SEND),
        ("Publier", g.PUBLISH), ("Share", g.PUBLISH),
        ("Supprimer", g.DELETE), ("Cancel my subscription", g.DELETE),
        ("Submit", g.SUBMIT), ("Valider", g.SUBMIT), ("Confirmer", g.SUBMIT), ("Déposer ma demande", g.SUBMIT),
        ("Go to checkout and pay now", g.PAY),
    ],
)
def test_last_clicks_are_recognised_in_every_language_used(label, kind):
    assert _kind(label) == kind


@pytest.mark.parametrize(
    "label",
    ["Next", "Suivant", "Search", "Rechercher", "Add to cart", "Ajouter au panier", "Continuer vers le paiement",
     "Mes commandes", "Order history", "Apply filters", "Envoyer le code", "Voir mon panier", "Accepter", "Далее"],
)
def test_ordinary_steps_are_pressed_without_asking(label):
    assert _kind(label) is None


def test_a_button_nobody_can_read_is_refused():
    assert _kind("") == g.UNREADABLE
    assert _kind("→") == g.UNREADABLE
    assert g.classify({**BUTTON, "label": ""}, node_name="Next") is None


def test_card_fields_make_any_button_a_payment_except_the_way_out():
    assert _kind("Continue", hasCard=True, type="button") == g.PAY
    assert _kind("Suivant", hasCard=True, isSubmit=True) == g.PAY
    assert _kind("Annuler", hasCard=True) is None


def test_signing_in_is_not_handing_in_but_an_e_signature_is():
    assert _kind("Valider", hasPassword=True, isSubmit=True, fields=FILLED) is None
    assert _kind("Sign in", hasPassword=True, isSubmit=True) is None
    assert _kind("Signer", hasPassword=True, isSubmit=True, fields=FILLED) == g.SUBMIT


def test_an_unknown_label_on_a_filled_form_asks():
    assert _kind("Zorglub", isSubmit=True, fields=FILLED) == g.SUBMIT
    assert _kind("Zorglub", isSubmit=True, fields=FILLED, composed=True) == g.SEND
    assert _kind("Zorglub", isSubmit=True, fields=FILLED, isSearch=True) is None


def test_a_bare_yes_is_judged_by_its_dialog():
    assert _kind("OK", dialog="Supprimer votre compte ?") == g.DELETE
    assert _kind("OK", dialog="We use cookies") is None


def test_enter_is_judged_as_the_forms_own_button():
    field = {"tag": "input", "url": "https://x.example/", "hasForm": True}
    assert g.classify({**field, "submitLabel": "Payer"}, enter=True) == g.PAY
    assert g.classify({**field, "isSearch": True}, enter=True) is None
    assert g.classify({"tag": "div", "editable": True, "fields": FILLED}, enter=True) == g.SEND


def test_the_fingerprint_binds_site_button_amount_and_values():
    facts = {**BUTTON, "label": "Payer", "totals": ["49,90 €"], "fields": FILLED}
    same = g.describe(facts, g.PAY).fingerprint
    assert g.describe({**facts, "title": "other title"}, g.PAY).fingerprint == same
    for change in ({"totals": ["59,90 €"]}, {"fields": [{"name": "Name", "value": "B"}]},
                   {"url": "https://evil.example/x"}, {"label": "Payer 2x"}):
        assert g.describe({**facts, **change}, g.PAY).fingerprint != same, change


def test_a_secret_is_shown_as_dots_and_a_vault_value_by_origin():
    shown = dict(g.describe({**BUTTON, "label": "Payer", "fields": [
        {"name": "Card", "secret": True}, {"name": "Password", "vault": True}]}, g.PAY).fields)
    assert shown == {"Card": "••••", "Password": "(from your vault)"}


async def test_a_saved_password_is_typed_only_on_its_own_site(monkeypatch):
    from types import SimpleNamespace

    logins = pytest.importorskip("navig_vault.logins")
    from navig.agent.tools.browser_tools import _fill_value

    monkeypatch.setattr(logins, "get_login", lambda domain, user, vault=None: SimpleNamespace(
        username=user, password="pw-123", totp_secret=None))

    async def fill(page, value):
        return await _fill_value(SimpleNamespace(controller=SimpleNamespace(_page=SimpleNamespace(url=page))), value)

    ref = "vault://web/shop.example/bob#password"
    assert await fill("https://shop.example/login", ref) == ("pw-123", "", True)
    for page in ("https://evil.example/shop.example", "http://shop.example/login"):
        text, why, _ = await fill(page, ref)
        assert text == "" and "not typed" in why, page
    assert (await fill("https://shop.example/", "vault://stripe/secret_key"))[0] == ""
    assert await fill("https://shop.example/", "plain") == ("plain", "", False)
