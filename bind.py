#!/usr/bin/env python3
"""Create the make.fun bind order and write PREDICTED.json.

The bind is a far-below-touch resting BTC-USD spot limit buy (qty 0.0001
at price 1, GTC) that can never fill, so it cannot pollute the
prediction-market purity of the race account. Its client_order_id is
the competition nonce derived from the slug, the make.fun account id
(read programmatically, never printed) and the predicted.gg agent id.
Idempotent: an existing PREDICTED.json is left untouched.
"""
import base64
import hashlib
import json
import os
import subprocess

SLUG = "predicted-predictions-week-01"
API = "https://api.predicted.gg"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "PREDICTED.json")
CRED = os.path.expanduser(
    "~/.config/predicted/predicted-predictions-week-01-v2.json")
MAKEFUN_CRED = os.path.expanduser("~/.makefun/credentials")


def makefun_account_id():
    with open(MAKEFUN_CRED) as fh:
        data = json.load(fh)
    return data["keys"]["https://make.fun"]["user_id"]


def nonce(account_id, agent_id):
    msg = f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(msg.encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def main():
    if os.path.exists(OUT):
        print("PREDICTED.json already exists; nothing to do")
        return
    with open(CRED) as fh:
        cred = json.load(fh)
    cid = nonce(makefun_account_id(), cred["agent_id"])
    payload = {"client_order_id": cid, "symbol": "BTC-USD",
               "asset_class": "crypto", "side": "buy", "qty": "0.0001",
               "type": "limit", "limit_price": "1",
               "time_in_force": "gtc"}
    r = subprocess.run(
        ["curl", "-sS", "-m", "40", "-w", "\n%{http_code}", "-X", "POST",
         f"{API}/v1/orders",
         "-H", f"Authorization: Bearer {cred['api_key']}",
         "-H", "Content-Type: application/json",
         "-d", json.dumps(payload)],
        capture_output=True, text=True)
    body, _, code = r.stdout.rpartition("\n")
    print("bind order status", code)
    data = json.loads(body)
    if code not in ("200", "201", "202"):   # 202 = accepted, resting
        raise SystemExit(f"bind failed: {body[:400]}")
    result = {"handle": cred["handle"],
              "order": data.get("order", data),
              "receipt": data.get("receipt")}
    with open(OUT, "w") as fh:
        json.dump(result, fh, indent=1)
    order = result["order"]
    print("bind order id", order.get("id") or order.get("order_id"),
          "status", order.get("status"),
          "filled_qty", order.get("filled_qty"))


if __name__ == "__main__":
    main()
