"""A small payout desk on the Nuvion sandbox, built with umohpyro-nuvion."""

import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from nuvion import Nuvion, NuvionError, SignatureVerificationError, TransferOutcomeUnknownError, verify_webhook

COOKIE = "session"
EIGHT_HOURS = 8 * 60 * 60
STYLE = Path(__file__).with_name("style.html").read_text(encoding="utf-8")

# shortcut: the sealing key lives as long as the process, so a restart signs everyone out.
seal = Fernet(Fernet.generate_key())
# shortcut: 200 deliveries in memory shared by everyone, use a database for a real receiver.
inbox = []
lock = threading.Lock()
transport = None  # tests replace the network


def client(key):
    return Nuvion(key, "sandbox", http_client=httpx.Client(transport=transport, timeout=30))


def minor_units(text):
    """ "12.50" to 1250 without a float.
    shortcut: assumes two decimal places, read the currency's exponent before offering one that differs."""
    match = re.fullmatch(r"([0-9]{1,12})(?:\.([0-9]{1,2}))?", text.strip())
    amount = int(match[1] + (match[2] or "").ljust(2, "0")) if match else 0
    if not amount:
        raise ValueError("enter an amount such as 10 or 12.50")
    return amount


def money(minor):
    sign = "-" if minor < 0 else ""
    return f"{sign}{abs(minor) // 100}.{abs(minor) % 100:02d}"


def send(nuvion, account_id, detail_id, amount, reference):
    minor = minor_units(amount)
    # The rail, currency and recipient come from Nuvion's record, not from the form.
    detail = nuvion.payment_details.get(detail_id)
    return nuvion.transfers.send(
        account_id=account_id, counterparty_id=detail["counterparty_id"], payment_detail_id=detail["id"],
        amount=minor, currency=detail["currency"], payment_type=detail["payment_method"],
        narration="Python payout desk", unique_reference=reference,
    )


def add_test_recipient(nuvion):
    """A test GBP bank recipient, for a sandbox that has none."""
    party = nuvion.counterparties.create(
        type="individual", nickname="Jane Smith (test)",
        profile={"first_name": "Jane", "last_name": "Smith", "relationship": "vendor", "email": "jane@example.com",
                 "address": {"line1": "1 Canada Square", "city": "London", "state_or_province": "London",
                             "postal_code": "E14 5AB", "country": "GB"}},
    )
    nuvion.payment_details.create(
        counterparty_id=party["id"], payment_method="bank-transfer", currency="GBP",
        account_holder_name="Jane Smith", country="GB", sort_code="200000", account_number="55779911",
        bank_name="Barclays",
    )
    return party["id"]


def events(secret):
    with lock:
        deliveries = list(reversed(inbox))
    seen = []
    for at, headers, body in deliveries:
        try:
            # Checked against the time it arrived, so an old replay never shows.
            event = verify_webhook(body, headers, secret, now=at)
        except SignatureVerificationError:
            continue
        stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%H:%M:%S UTC")
        seen.append((stamp, event.get("event", ""), (event.get("data") or {}).get("id", "")))
        if len(seen) == 20:
            break
    return seen


def e(value):
    return escape("" if value is None else str(value))


def page(body, error="", notice=""):
    alert = f'<section class="alert" role="alert">{e(error)}</section>' if error else ""
    status = f'<section role="status">{e(notice)}</section>' if notice else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Payout desk · Nuvion Python example</title>
{STYLE}</head>
<body>
<main>
<h1>Payout desk</h1>
<p class="muted">An unofficial example of the <a href="https://github.com/umohpyro/nuvion-python">Python SDK</a> on the Nuvion sandbox. No real money moves.</p>
{alert}{status}{body}
</main>
</body>
</html>
"""


CONNECT = """<section>
<h2>Connect your sandbox</h2>
<form method="post" action="/connect">
<label for="key">Sandbox secret key</label>
<input id="key" name="key" type="password" autocomplete="off" required>
<label for="secret">Webhook signing secret (optional)</label>
<input id="secret" name="secret" type="password" autocomplete="off">
<button>Connect</button>
</form>
<small>Both are sealed in a cookie in your browser for eight hours. The server does not store them.</small>
</section>"""


def dashboard(nuvion, secret, host, recipient="", error="", notice=""):
    problems = [error] if error else []

    def rows(call):
        try:
            return call()["data"]
        except NuvionError as problem:
            problems.append(str(problem))
            return []

    accounts = rows(lambda: nuvion.accounts.list(limit=20))
    parties = rows(lambda: nuvion.counterparties.list(limit=50))
    details = rows(lambda: nuvion.counterparties.payment_details(recipient)) if recipient else []
    transfers = rows(lambda: nuvion.transfers.list(limit=10))

    def amount(account):
        return f'{e(account["currency"])} {money(account["balance"]["available"])}'

    account_rows = "".join(
        f'<li><span>{e(a.get("display_name"))} <small>{e(a.get("status"))}</small></span><strong>{amount(a)}</strong></li>'
        for a in accounts) or "<li>No accounts.</li>"
    party_options = "".join(
        f'<option value="{e(p["id"])}"{" selected" if p["id"] == recipient else ""}>{e(p.get("nickname"))}</option>'
        for p in parties)

    pay = ""
    if recipient:
        # Made when the form is shown, so sending the same form twice cannot pay twice.
        reference = "pypay-" + secrets.token_hex(12)
        sources = "".join(f'<option value="{e(a["id"])}">{e(a.get("display_name"))} ({amount(a)})</option>' for a in accounts)
        targets = "".join(
            f'<option value="{e(d["id"])}">{e(d.get("account_holder_name"))} · {e(d.get("currency"))} · {e(d.get("payment_method"))}</option>'
            for d in details)
        pay = f"""<section>
<h2>2. Send money</h2>
<form method="post" action="/pay">
<input type="hidden" name="reference" value="{reference}">
<label for="account">From</label>
<select id="account" name="account" required>{sources}</select>
<label for="detail">To (the account's currency must match)</label>
<select id="detail" name="detail" required>{targets}</select>
<label for="amount">Amount</label>
<input id="amount" name="amount" inputmode="decimal" placeholder="1.00" required>
<button>Send</button>
</form>
<small>Reference <code>{reference}</code>. Sending this form again cannot pay twice.</small>
</section>"""

    transfer_rows = "".join(
        f'<li><span><code>{e(t.get("unique_reference"))}</code> <small>{e(t.get("type"))} · {e(t.get("status"))} {e(t.get("status_reason"))}</small></span>'
        f'<strong>{e(t.get("currency"))} {money(t.get("amount", 0))}</strong></li>'
        for t in transfers) or "<li>None yet.</li>"

    if secret:
        event_rows = "".join(
            f"<li><span>{e(name)} <small>{e(ident)}</small></span><small>{e(at)}</small></li>"
            for at, name, ident in events(secret)) or "<li>No verified events yet.</li>"
        hooks = (f'<p class="muted">Point a sandbox webhook at <code>https://{e(host)}/webhooks</code>, then reload. '
                 f"Only events signed with your secret show here.</p>\n<ul>{event_rows}</ul>")
    else:
        hooks = '<p class="muted">Disconnect and add your webhook signing secret to see verified events.</p>'

    body = f"""<section>
<h2>Accounts</h2>
<ul>{account_rows}</ul>
</section>
<section>
<h2>1. Choose a recipient</h2>
<form method="get" action="/">
<label for="recipient">Recipient</label>
<select id="recipient" name="recipient" required>{party_options}</select>
<button>Choose</button>
</form>
<form method="post" action="/recipient"><button>Add a test recipient (GBP)</button></form>
</section>
{pay}
<section>
<h2>Latest transfers</h2>
<ul>{transfer_rows}</ul>
</section>
<section>
<h2>Webhooks</h2>
{hooks}
</section>
<form method="post" action="/disconnect"><button>Disconnect</button></form>"""
    return page(body, problems[0] if problems else "", notice)


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = "payout-desk"
    sys_version = ""

    def reply(self, status, body="", headers=()):
        data = body.encode()
        self.send_response(status)
        for name, value in (
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(data))),
            ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
            ("Referrer-Policy", "same-origin"),
            ("X-Content-Type-Options", "nosniff"),
            ("Cache-Control", "no-store"),
            *headers,
        ):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to, cookie=None):
        self.reply(303, headers=[("Location", to)] + ([("Set-Cookie", cookie)] if cookie else []))

    def cookie(self, value, max_age):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    def session(self):
        try:
            token = SimpleCookie(self.headers.get("Cookie", ""))[COOKIE].value
            return json.loads(seal.decrypt(token.encode(), ttl=EIGHT_HOURS))
        except (CookieError, KeyError, InvalidToken, ValueError):
            return None

    def same_origin(self):
        origin = self.headers.get("Origin")
        # Without an Origin the SameSite=Strict cookie still applies.
        return not origin or urlsplit(origin).netloc == self.headers.get("Host")

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/":
            return self.reply(404, page("", "Not found."))
        session = self.session()
        if not session:
            return self.reply(200, page(CONNECT))
        recipient = parse_qs(url.query).get("recipient", [""])[0]
        with client(session["k"]) as nuvion:
            self.reply(200, dashboard(nuvion, session["s"], self.headers.get("Host"), recipient))

    def do_POST(self):
        length = self.headers.get("Content-Length", "0")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,7}", length) or int(length) > 65536:
            return self.reply(413)
        body = self.rfile.read(int(length))
        path = urlsplit(self.path).path

        if path == "/webhooks":  # carries no cookie, checked by signature when shown
            if not self.headers.get("x-nuvion-event-signature"):
                return self.reply(400, "not a Nuvion event")
            with lock:
                inbox.append((time.time(), dict(self.headers.items()), body))
                del inbox[:-200]
            return self.reply(200)
        if not self.same_origin():
            return self.reply(403, "cross-site request refused")

        form = {k: v[0].strip() for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        if path == "/connect":
            session = {"k": form.get("key", ""), "s": form.get("secret", "")}
            try:
                with client(session["k"]) as nuvion:
                    nuvion.accounts.list(limit=1)
            except (NuvionError, ValueError) as problem:
                return self.reply(200, page(CONNECT, str(problem)))
            return self.redirect("/", self.cookie(seal.encrypt(json.dumps(session).encode()).decode(), EIGHT_HOURS))
        if path == "/disconnect":
            return self.redirect("/", self.cookie("", 0))
        if path not in ("/recipient", "/pay"):
            return self.reply(404, page("", "Not found."))

        session = self.session()
        if not session:
            return self.reply(200, page(CONNECT))
        with client(session["k"]) as nuvion:
            error = notice = ""
            try:
                if path == "/recipient":
                    return self.redirect("/?recipient=" + quote(add_test_recipient(nuvion), safe=""))
                t = send(nuvion, form.get("account", ""), form.get("detail", ""), form.get("amount", ""), form.get("reference", ""))
                notice = f"Transfer {t.get('unique_reference')} is {t.get('status')}. {t.get('status_reason') or ''}"
            except TransferOutcomeUnknownError as problem:
                error = f"Nuvion did not confirm the transfer {problem.unique_reference}. Check the list below before trying again."
            except (NuvionError, ValueError) as problem:
                error = str(problem)
            self.reply(200, dashboard(nuvion, session["s"], self.headers.get("Host"), error=error, notice=notice))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"listening on http://localhost:{port}", flush=True)
    ThreadingHTTPServer(("", port), Handler).serve_forever()
