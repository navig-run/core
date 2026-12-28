"""The last-click gate: what an unattended browser may press without the operator.

A standing goal with a browser does the whole job on a website — signs in, searches,
fills, chooses, uploads, downloads — and stops at the one click that cannot be taken
back: paying, ordering, sending something to a person, publishing, deleting, or handing
in an official form. This module decides whether a click is that click.

It judges the ELEMENT, not what the agent calls it: :data:`FACTS_JS` reads the label,
the form around it, the values in that form and the prices shown, from the very element
about to be pressed. The page's text is untrusted, so the rules only ever err towards
asking: a control with no readable label is refused, a form that carries card fields is a
payment whatever its button says, and an unknown label that submits a filled-in form asks.

Everything here is pure (no browser, no store) except the JavaScript string, so the
rules are testable as data.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

PAY, ORDER, SEND, PUBLISH, DELETE, SUBMIT = "pay", "order", "send", "publish", "delete", "submit"
#: The control cannot be read, so it cannot be offered for approval either.
UNREADABLE = "unreadable"

#: Kinds in the order they win when a label matches several.
_KINDS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(rf"(?<!\w)(?:{words})(?!\w)", re.IGNORECASE))
    for kind, words in (
        (PAY, r"pay|pay\s+now|payer|payez|régler|regler|paiement|payment|donate|faire un don"
              r"|transfer|virement|withdraw|top[ -]?up|recharger|оплатить|оплата|перевести|bezahlen|pagar"),
        (DELETE, r"delete|remove|supprimer|effacer|retirer|résilier|resilier|terminate|unsubscribe"
                 r"|cancel (?:my |the )?(?:subscription|order|booking|account)"
                 r"|annuler (?:ma |mon |la |le |l['’])?(?:commande|abonnement|réservation|compte)"
                 r"|close (?:my )?account|удалить|löschen|eliminar"),
        (ORDER, r"buy|buy now|order|place\s+(?:my\s+)?order|purchase|book|book now|reserve|subscribe|rent"
                r"|acheter|commander|commande|réserver|reserver|souscrire|s['’]abonner|louer"
                r"|купить|заказать|забронировать|оформить заказ|kaufen|bestellen|comprar"),
        (PUBLISH, r"publish|post|tweet|share|publier|poster|partager|опубликовать|поделиться"
                  r"|veröffentlichen|publicar"),
        (SEND, r"send|send message|envoyer|envoi|transmettre|contacter|invite|inviter|отправить|senden|enviar"),
        (SUBMIT, r"submit|confirm|confirmer|valider|validate|apply|apply now|postuler|candidater|déposer"
                 r"|deposer|soumettre|finaliser|finalise|finalize|sign(?!\s*-?\s*(?:in|up|on|out)(?!\w))|signer"
                 r"|declare|déclarer|declarer|certifier|enroll|enrol|подтвердить|подать|подписать"
                 r"|absenden|bestätigen|confirmar"),
    )
)

#: Phrases that contain one of the words above and are not the last click.
_HARMLESS_PHRASES = re.compile(
    r"(?:proceed|go|continue)\s+to\s+(?:checkout|payment)|^\s*checkout\s*$"
    r"|(?:valider|voir)\s+(?:mon|le)\s+panier|(?:passer|continuer|accéder)\s+(?:au|vers le)\s+paiement"
    r"|(?:send|resend|envoyer|renvoyer|recevoir)\b.{0,24}\b(?:code|otp|sms)\b"
    r"|remove\s+(?:filter|filters)|(?:apply|appliquer)\s+(?:the\s+|les\s+)?(?:filter|filters|filtres?)"
    r"|(?:sort|order)\s+by|(?:order|purchase|payment)\s+history"
    r"|(?:mes|my)\s+(?:commandes|orders|bookings|réservations)|confirm(?:er)?\s+(?:my\s+|mon\s+)?(?:age|âge)"
    r"|valider\s+(?:les\s+|mes\s+)?(?:filtres?|cookies|choix de cookies)",
    re.IGNORECASE,
)

#: Words that hand something in even behind a password (an e-signature, a declaration).
_OFFICIAL = re.compile(
    r"(?<!\w)(?:sign(?!\s*-?\s*(?:in|up|on|out)(?!\w))|signer|declare|déclarer|declarer|certifier|soumettre"
    r"|déposer|deposer|postuler|candidater|apply|подписать|подать)(?!\w)",
    re.IGNORECASE,
)

#: Next to card fields these are the only buttons that do not pay.
_WAY_OUT = re.compile(
    r"(?<!\w)(?:close|cancel|back|edit|change|remove|fermer|annuler|retour|modifier|закрыть|отмена|назад)(?!\w)",
    re.IGNORECASE,
)

#: A bare agreement. What it agrees to is in the dialog around it.
_BARE_YES = re.compile(r"^\W*(?:ok|okay|yes|oui|да|ja|sí|si|d['’]accord|agree|accept|accepter)\W*$", re.IGNORECASE)

#: Labels that submit a form as an ordinary step of getting somewhere.
_STEP_LABELS = re.compile(
    r"(?<!\w)(?:next|continue|search|find|filter|save|log\s*-?in|login|sign\s*-?\s*(?:in|up|on|out)|register"
    r"|create (?:an? |my )?account|verify|start|add to (?:cart|basket|bag|wishlist)|update|refresh|show"
    r"|accept|reject|decline|agree|close|cancel|back|upload|download|edit|select|choose|go|calculate|estimate"
    r"|checkout|suivant|continuer|rechercher|chercher|trouver|filtrer|enregistrer|sauvegarder|se connecter|connexion"
    r"|s['’]inscrire|s['’]identifier|créer (?:un |mon )?compte|vérifier|commencer|démarrer"
    r"|ajouter au panier|actualiser|afficher|accepter|refuser|fermer|annuler|retour|précédent|modifier"
    r"|choisir|sélectionner|calculer|estimer|simuler|panier|paiement"
    r"|далее|продолжить|найти|поиск|войти|зарегистрироваться|сохранить|в корзину|назад|закрыть|отмена)(?!\w)",
    re.IGNORECASE,
)

#: Read from the element about to be pressed. Values stay in this process: they are
#: hashed into the fingerprint and shown to the operator, never returned to the model.
FACTS_JS = r"""
(el) => {
  const clean = (s, n) => String(s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const vis = (e) => !!(e && (e.offsetParent !== null || e.getClientRects().length));
  const labelOf = (e) => {
    const parts = [e.innerText, e.tagName === 'INPUT' && /^(submit|button|image|reset)$/i.test(e.type) ? e.value : '',
                   e.getAttribute('aria-label'), e.getAttribute('title'), e.getAttribute('alt')];
    const by = e.getAttribute('aria-labelledby');
    if (by) for (const id of by.split(/\s+/)) { const n = document.getElementById(id); if (n) parts.push(n.innerText); }
    for (const i of e.querySelectorAll('img[alt], svg title, [aria-label]'))
      parts.push(i.getAttribute('alt') || i.getAttribute('aria-label') || i.textContent);
    return clean([...new Set(parts.map((p) => clean(p, 160)).filter(Boolean))].join(' | '), 300);
  };
  const control = el.closest('button, a[href], input, select, textarea, summary, label, [role], [contenteditable]') || el;
  const tag = control.tagName.toLowerCase();
  const type = (control.getAttribute('type') || (tag === 'button' ? 'submit' : '')).toLowerCase();
  const form = control.form || control.closest('form');
  const scope = form || document;
  const secret = (f) => f.type === 'password' || /cc-|one-time-code/.test(f.autocomplete || '')
      || /card.?number|cardnum|cvc|cvv|iban|security.?code/i.test((f.name || '') + ' ' + (f.id || ''));
  const nameOf = (f) => clean((f.labels && f.labels[0] && f.labels[0].innerText) || f.getAttribute('aria-label')
      || f.getAttribute('placeholder') || f.name || f.id, 80);
  const fields = [];
  for (const f of scope.querySelectorAll('input, select, textarea, [contenteditable=""], [contenteditable="true"]')) {
    const t = (f.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(t)) continue;
    let v;
    if (t === 'checkbox' || t === 'radio') { if (!f.checked) continue; v = 'checked:' + (f.value || ''); }
    else if (t === 'file') v = [...(f.files || [])].map((x) => x.name + ' (' + x.size + ')').join(', ');
    else if (f.tagName === 'SELECT') v = [...f.selectedOptions].map((o) => clean(o.text, 200)).join(', ');
    else if (f.isContentEditable) v = f.innerText;
    else v = f.value;
    v = String(v || '');
    if (!v.trim()) continue;
    fields.push({ name: nameOf(f), type: f.isContentEditable ? 'text-area' : (f.tagName === 'TEXTAREA' ? 'text-area' : t),
                  value: secret(f) || f.hasAttribute('data-navig-vault') ? '' : v.slice(0, 20000), secret: secret(f), vault: f.hasAttribute('data-navig-vault') });
  }
  const priceRe = /(?:[€$£₽]\s?\d[\d\s.,\u00a0\u202f]*|\d[\d\s.,\u00a0\u202f]*\s?(?:€|\$|£|₽|EUR|USD|GBP|CHF|RUB)(?![A-Za-z]))/gi;
  const totals = [], prices = [];
  for (const line of String(document.body ? document.body.innerText : '').split('\n')) {
    const found = line.match(priceRe);
    if (!found) continue;
    const near = found.map((p) => clean(p, 40));
    prices.push(...near);
    if (/total|à payer|a payer|amount due|montant|to pay|итого|к оплате|summe/i.test(line)) totals.push(...near);
  }
  const dialog = control.closest('[role=dialog], [role=alertdialog], dialog, .modal');
  const all = [...scope.querySelectorAll('input, textarea, [contenteditable=""], [contenteditable="true"]')];
  let submit = null;
  if (form) submit = form.querySelector('button:not([type]), button[type=submit], input[type=submit], input[type=image]');
  const href = tag === 'a' ? control.href : '';
  return {
    url: location.href, title: clean(document.title, 160), label: labelOf(control), tag, type,
    role: (control.getAttribute('role') || '').toLowerCase(),
    href: /^https?:/i.test(href) && !(control.getAttribute('href') || '').startsWith('#') ? href : '',
    isSubmit: !!form && ((tag === 'button' && type === 'submit') || (tag === 'input' && (type === 'submit' || type === 'image'))),
    isButton: tag === 'button' || (tag === 'input' && ['submit', 'button', 'image', 'reset'].includes(type))
        || ['button', 'link', 'menuitem', 'option', 'tab', 'switch'].includes((control.getAttribute('role') || '').toLowerCase()),
    editable: control.isContentEditable || tag === 'textarea',
    newTab: (control.getAttribute('target') || '').toLowerCase() === '_blank',
    isSearch: type === 'search' || ['searchbox', 'combobox'].includes((control.getAttribute('role') || '').toLowerCase())
        || !!control.closest('[role=search]')
        || (!!form && (form.getAttribute('method') || '').toLowerCase() === 'get' && !form.querySelector('textarea')),
    hasForm: !!form, submitLabel: submit ? labelOf(submit) : '',
    hasPassword: all.some((f) => f.type === 'password' && vis(f)),
    hasCard: all.some((f) => /cc-(number|csc|exp)/.test(f.autocomplete || '')
        || /card.?number|cardnum|cvc|cvv|iban/i.test((f.name || '') + ' ' + (f.id || ''))),
    composed: [...scope.querySelectorAll('textarea, [contenteditable=""], [contenteditable="true"]')]
        .some((f) => (f.isContentEditable ? f.innerText : f.value || '').trim()),
    fields, totals: [...new Set(totals)].slice(0, 6), prices: [...new Set(prices)].slice(0, 12),
    dialog: dialog ? clean(dialog.innerText, 400) : '',
  };
}
"""


@dataclass(frozen=True)
class LastClick:
    """One click the operator has to decide."""

    kind: str
    site: str
    url: str
    label: str
    amount: str = ""
    page_title: str = ""
    #: ``(name, value)`` as the operator sees them; a secret shows as dots, never as itself.
    fields: tuple[tuple[str, str], ...] = ()
    fingerprint: str = field(default="")


def _label_kind(text: str) -> str | None:
    if not text or _HARMLESS_PHRASES.search(text):
        # Only the phrase is harmless: "Go to checkout and pay now" still pays.
        text = _HARMLESS_PHRASES.sub(" ", text or "")
    for kind, pattern in _KINDS:
        if pattern.search(text):
            return kind
    return None


def classify(facts: dict[str, Any], *, node_name: str = "", enter: bool = False) -> str | None:
    """The kind of last click *facts* describe, ``UNREADABLE``, or ``None`` for an ordinary one.

    *node_name* is the accessible name the agent was shown for the element; *enter* is
    True when a key press, not a click, would set it off (then the form's own submit
    button is what gets judged).
    """
    if enter and not facts.get("isButton") and not facts.get("href"):
        if facts.get("isSearch"):
            return None
        if facts.get("editable") and facts.get("hasForm") and facts.get("tag") == "textarea":
            return SEND if facts.get("composed") else None
        if not facts.get("hasForm"):
            # A chat box, or a field whose script decides what Enter does.
            return SEND if facts.get("fields") else None
        facts = {**facts, "label": facts.get("submitLabel") or "", "isSubmit": True, "isButton": True}
        node_name = ""
    label = " | ".join(p for p in (str(facts.get("label") or ""), node_name) if p.strip())
    presses = bool(facts.get("isButton") or facts.get("isSubmit"))
    if presses and not re.search(r"\w", label):
        return UNREADABLE
    kind = _label_kind(label)
    if kind is None and _BARE_YES.match(str(facts.get("label") or node_name)):
        kind = _label_kind(str(facts.get("dialog") or ""))
    submits = bool(facts.get("isSubmit"))
    if facts.get("hasCard") and presses and not _WAY_OUT.search(label):
        return PAY
    if kind in (SUBMIT, SEND):
        if facts.get("isSearch"):
            return None
        if facts.get("hasPassword") and not facts.get("composed") and not _OFFICIAL.search(label):
            return None  # signing in or registering, not handing something in
        return kind
    if kind:
        return kind
    if facts.get("isSearch"):
        return None
    if submits and facts.get("composed"):
        return SEND
    if submits and facts.get("fields") and not facts.get("hasPassword") and not _STEP_LABELS.search(label):
        return SUBMIT  # an unknown label that hands in a filled form: ask
    return None


def _shown(item: dict[str, Any]) -> str:
    if item.get("vault"):
        return "(from your vault)"
    if item.get("secret"):
        return "••••"
    return str(item.get("value") or "")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def site_of(url: str) -> str:
    parts = urlsplit(str(url or ""))
    try:
        port = parts.port
    except ValueError:
        port = None
    host = (parts.hostname or "").lower()
    return f"{host}:{port}" if host and port else host


def describe(facts: dict[str, Any], kind: str, *, enter: bool = False) -> LastClick:
    """What the operator approves — and its fingerprint, which the later click must match.

    Bound: the site, the kind, the button's words, the amount and every value in the form.
    A page that shows another price or holds another value has another fingerprint.
    """
    label = str(facts.get("label") or "")
    if enter and not facts.get("isButton"):
        label = str(facts.get("submitLabel") or "") or "Enter"
    label = label.split(" | ")[0][:120]
    site = site_of(str(facts.get("url") or ""))
    in_label = re.findall(r"[€$£₽]\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:€|\$|£|₽|EUR|USD|GBP)", label)
    money = in_label or list(facts.get("totals") or [])
    if not money and kind in (PAY, ORDER):
        money = list(facts.get("prices") or [])
    amounts = sorted({_norm(m) for m in money})
    fields = tuple((str(f.get("name") or "field"), _shown(f)) for f in facts.get("fields") or [])
    bound = {
        "site": site, "kind": kind, "label": _norm(label), "amounts": amounts,
        "fields": [[_norm(n), v] for n, v in fields],
    }
    digest = hashlib.sha256(json.dumps(bound, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return LastClick(
        kind=kind, site=site, url=str(facts.get("url") or ""), label=label,
        amount=" · ".join(str(m).strip() for m in dict.fromkeys(money)),
        page_title=str(facts.get("title") or ""), fields=fields, fingerprint=digest,
    )
