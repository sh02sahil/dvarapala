#!/usr/bin/python3 -I
"""Pair your phone: `dvarapala --pair-phone [--page URL] [--png FILE]`.

Makes a fresh key and ntfy topic, shows them as a QR code (scan it with the
phone's camera: it opens the phone page, which keeps them and makes a
fingerprint passkey), waits for the phone's passkey, then asks you, in the
approval window, to let root trust it (/etc/dvarapala/phone.json). Only
after that does this laptop keep the key (~/.config/dvarapala/phone.json).
The key is in the QR and nowhere else: the part after # never leaves the phone.
"""
import argparse
import hashlib
import json
import re
import os
import subprocess
import sys
import time
import urllib.parse


def _load(name):
    import importlib.util
    here = os.path.dirname(os.path.realpath(__file__))
    spec = importlib.util.spec_from_file_location(f"dvarapala_{name}", os.path.join(here, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


phone = _load("phone")
DEFAULT_PAGE = "https://sh02sahil.github.io/dvarapala/phone/"
WAIT = 600
B64URL = re.compile(r"[A-Za-z0-9_-]{1,2048}")


def pairing_code(spki_b64):
    """Short code for a passkey's public key. The phone page shows the same
    one for the key it made; comparing them is what stops a swapped key."""
    h = hashlib.sha256(phone.b64d(spki_b64)).hexdigest()[:8].upper()
    return f"{h[:4]}-{h[4:]}"


def check_pairing(msg, page):
    """The phone's pairing message as the root config's fields, or None."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        m = json.loads(msg)
        u = urllib.parse.urlsplit(page)
        assert m["t"] == "pair" and m["origin"] == f"{u.scheme}://{u.netloc}" and m["rp"] == u.hostname
        assert B64URL.fullmatch(m["cred"]) and B64URL.fullmatch(m["spki"])
        key = serialization.load_der_public_key(phone.b64d(m["spki"]))
        assert isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name == "secp256r1"
        assert isinstance(m["cred"], str) and m["cred"]
    except (TypeError, ValueError, KeyError, AssertionError):
        return None
    return {"origin": m["origin"], "rp_id": m["rp"], "cred": m["cred"], "spki": m["spki"]}


def main():
    ap = argparse.ArgumentParser(prog="dvarapala --pair-phone")
    ap.add_argument("--page", default=DEFAULT_PAGE)
    ap.add_argument("--png", help="also write the QR code to this PNG file")
    a = ap.parse_args()
    u = urllib.parse.urlsplit(a.page)
    if u.scheme != "https" or not u.hostname:
        print("--page must be an https:// address", file=sys.stderr)
        return 1
    key, topic = os.urandom(32), "dvp-" + phone.b64e(os.urandom(16))
    url = f"{a.page}#pair={phone.b64e(key)}.{topic}"
    try:
        # On stdin, never in argv: anything running as you can read argv.
        subprocess.run(["qrencode", "-t", "ANSIUTF8", "-m", "2"], input=url, text=True, check=True)
        if a.png:
            os.close(os.open(a.png, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600))
            subprocess.run(["qrencode", "-s", "8", "-o", a.png], input=url, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        print("qrencode is needed to show the QR code (apt install qrencode)", file=sys.stderr)
        return 1
    print("Scan this with your phone's camera, then tap Pair on the page.\nWaiting for your phone…",
          flush=True)
    since, deadline, root_cfg = int(time.time()), time.time() + WAIT, None
    try:
        for body in phone.messages(f"{topic}-a", since):
            root_cfg = check_pairing(phone.unseal(key, body, phone.TO_LAPTOP), a.page)
            if root_cfg or time.time() > deadline:
                break
    except OSError as e:
        print(f"couldn't reach ntfy: {e}", file=sys.stderr)
        return 1
    if not root_cfg:
        print("no pairing arrived", file=sys.stderr)
        return 1
    root_cfg["uid"] = os.getuid()
    code = pairing_code(root_cfg["spki"])
    print(f"Pairing code: {code}. Your phone shows a code too: approve only if they match.", flush=True)
    text = json.dumps(root_cfg, separators=(",", ":"))
    assert "'" not in text   # base64url, a URL and digits only
    p = subprocess.run(["/usr/local/bin/dvarapala", "--requester", "dvarapala --pair-phone",
                        "--reason", "Pair your phone: approve root commands with its fingerprint passkey.",
                        "--why", f"Trust the phone showing code {code} (passkey on {root_cfg['rp_id']}; "
                                 "deny if your phone shows another code or you didn't start pairing)",
                        "--cmd", f"install -d -m 0755 /etc/dvarapala && printf '%s\\n' '{text}' > "
                                 "/etc/dvarapala/phone.json && chmod 0644 /etc/dvarapala/phone.json"],
                       capture_output=True, text=True)
    try:
        ok = json.loads(p.stdout)["status"] == "completed"
    except (ValueError, KeyError):
        ok = False
    if not ok:
        print("Not paired: the root step wasn't approved.", file=sys.stderr)
        return 1
    path = phone.config_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"key": phone.b64e(key), "topic": topic, "page": a.page}, f)
    print(f"Paired. In the ntfy app, subscribe to: {topic}\n(the phone page has a button for it)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
