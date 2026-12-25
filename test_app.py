import hashlib
import hmac
import json
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode

import httpx

import app

KEY, SECRET = "nv_live_sk_TESTKEY", "nv_wsk_TESTSECRET"


class PayoutDesk(unittest.TestCase):
    def test_minor_units(self):
        for text, want in {"1": 100, "12.5": 1250, "0.05": 5}.items():
            self.assertEqual(app.minor_units(text), want)
        for text in ["", "0", "-1", "1.234", "1.", ".5", "1,00", "1e3"]:
            with self.assertRaises(ValueError, msg=text):
                app.minor_units(text)

    def test_connect_pay_and_webhooks(self):
        sent = []

        def nuvion(request):
            path = request.url.path
            if request.method == "POST" and path == "/transfers":
                sent.append(json.loads(request.content))
                data = {"id": "t1", "unique_reference": "ref-1", "status": "<pending>"}
            elif path.startswith("/payment-details/"):
                data = {"id": "d1", "counterparty_id": "c1", "currency": "GBP", "payment_method": "bank-transfer"}
            else:
                data = {"data": []}
            return httpx.Response(200, json={"data": data})

        app.transport = httpx.MockTransport(nuvion)
        app.Handler.log_message = lambda *args: None
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        web = httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False)
        self.addCleanup(web.close)
        form = {"Content-Type": "application/x-www-form-urlencoded"}

        connected = web.post("/connect", content=urlencode({"key": KEY, "secret": SECRET}), headers=form)
        self.assertEqual(connected.status_code, 303, connected.text)
        cookie = connected.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn("TESTKEY", cookie)
        signed_in = {**form, "Cookie": cookie.split(";")[0]}

        pay = urlencode({"account": "a1", "detail": "d1", "amount": "1.50", "reference": "ref-1"})
        refused = web.post("/pay", content=pay, headers={**signed_in, "Origin": "https://evil.example"})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(sent, [])
        paid = web.post("/pay", content=pay, headers=signed_in).text
        self.assertIn("Transfer ref-1 is &lt;pending&gt;", paid)
        self.assertEqual(sent[0]["amount"], 150)
        self.assertNotIn(KEY, paid)

        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        event = '{"event":"outflows.completed","data":{"id":"tx_signed"}}'
        good = hmac.new(SECRET.encode(), f"{stamp}.{event}".encode(), hashlib.sha256).hexdigest()
        for body, signature in [(event, good), (event.replace("tx_signed", "tx_forged"), "0" * 64)]:
            web.post("/webhooks", content=body,
                     headers={"x-nuvion-event-timestamp": stamp, "x-nuvion-event-signature": signature})
        home = web.get("/", headers=signed_in).text
        self.assertIn("tx_signed", home)
        self.assertNotIn("tx_forged", home)


if __name__ == "__main__":
    unittest.main()
