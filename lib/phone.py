"""Answering from your phone, anywhere: end-to-end encrypted through ntfy.

Pairing (`dvarapala --pair-phone`) puts one random key on the laptop
(~/.config/dvarapala/phone.json) and, through a QR code on screen, on the
phone page (docs/phone/). It never travels over a network. Each message is
sealed with a key of its own, derived from that key with a fresh random salt,
so ntfy sees only ciphertext:

    <topic>     the ntfy app's alert: "Approval waiting", nothing else
    <topic>-q   laptop -> phone: the request, and "done" when it's answered
    <topic>-a   phone -> laptop: the answer (and, once, the pairing)

An approval carries a passkey signature (your fingerprint) over the exact
request and your ticks. The key above only hides messages from ntfy; anything
running as you can read it, so it proves nothing. The window checks the
signature before it acts on an answer, and the root side (phoneroot.py)
checks it again before anything runs as root.
"""
import base64
import json
import os
import pwd
import threading
import time
import urllib.request

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SERVER = "https://ntfy.sh"
TO_PHONE, TO_LAPTOP = b"dvarapala/q", b"dvarapala/a"
MAX_NOTE = 2000


def config_path():
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".config/dvarapala/phone.json")


def b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _key(key, salt, label):
    return HKDF(hashes.SHA256(), 32, salt, label).derive(key)


def seal(key, data, label):
    salt, nonce = os.urandom(16), os.urandom(12)
    return b64e(salt + nonce + AESGCM(_key(key, salt, label)).encrypt(nonce, data, label))


def unseal(key, token, label):
    """The plaintext, or None for anything not sealed with this key and label."""
    try:
        raw = b64d(token)
        return AESGCM(_key(key, raw[:16], label)).decrypt(raw[16:28], raw[28:], label)
    except Exception:
        return None


def parse_answer(data, req_id, n_commands):
    """{"approve": bool, "allow": [ticked indexes], "note": str, "proof": {...}|None}
    for this request, or None."""
    try:
        m = json.loads(data)
    except (TypeError, ValueError):
        return None
    if not isinstance(m, dict) or m.get("t") != "answer" or m.get("id") != req_id \
            or not isinstance(m.get("approve"), bool):
        return None
    note = m.get("note") if isinstance(m.get("note"), str) else ""
    proof, allow = m.get("proof"), m.get("allow")
    if m["approve"]:
        if not isinstance(proof, dict) or not all(isinstance(proof.get(k), str) for k in ("ad", "cd", "sig")):
            return None
        # Exactly as signed: ascending, in range, at least one.
        if not isinstance(allow, list) or not allow or not all(
                isinstance(i, int) and not isinstance(i, bool) and 0 <= i < n_commands for i in allow) \
                or any(a >= b for a, b in zip(allow, allow[1:])):
            return None
        proof = {k: proof[k] for k in ("ad", "cd", "sig")}
    else:
        proof, allow = None, []
    return {"approve": m["approve"], "allow": allow, "note": note[:MAX_NOTE], "proof": proof}


def publish(topic, body, headers=None):
    req = urllib.request.Request(f"{SERVER}/{topic}", data=body.encode(), method="POST",
                                 headers=headers or {})
    with urllib.request.urlopen(req, timeout=15):
        pass


def messages(topic, since, poll=False):
    """ntfy messages on `topic` from `since` (unix time): live, or with
    poll=True only what's there now. Bodies over 4 KB arrive as attachments."""
    url = f"{SERVER}/{topic}/json?since={since}" + ("&poll=1" if poll else "")
    with urllib.request.urlopen(url, timeout=None if not poll else 15) as resp:
        for line in resp:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("event") != "message":
                continue
            body = m.get("message", "")
            if m.get("attachment"):
                url = str(m["attachment"].get("url", ""))
                if not url.startswith(SERVER + "/"):   # only ever the broker itself
                    continue
                with urllib.request.urlopen(url, timeout=15) as a:
                    if not a.geturl().startswith(SERVER + "/"):   # nor where it redirects
                        continue
                    body = a.read(256 * 1024).decode("utf-8", "replace")
            yield body


class Phone:
    """One request's line to the paired phone; inert when no phone is paired.
    Network work happens on background threads, never on the window's."""

    def __init__(self, cfg=None, req_id=None, n=0):
        self.cfg, self.id, self.n, self.closed = cfg, req_id, n, False

    @classmethod
    def start(cls, signed, req_id, n_commands, on_answer, path=None):
        try:
            with open(path or config_path()) as f:
                cfg = json.load(f)
            cfg["key"] = b64d(cfg["key"])
            assert len(cfg["key"]) == 32 and cfg["topic"] and cfg["page"]
        except (OSError, ValueError, KeyError, AssertionError, TypeError):
            return cls()
        p = cls(cfg, req_id, n_commands)
        threading.Thread(target=p._run, args=(signed, on_answer), daemon=True).start()
        return p

    def _run(self, signed, on_answer):
        topic, key, since = self.cfg["topic"], self.cfg["key"], int(time.time())
        try:
            publish(f"{topic}-q", seal(key, json.dumps({"t": "req", "req": signed}).encode(), TO_PHONE))
            # The alert says nothing about the request: ntfy shows it as-is.
            publish(topic, "Approval waiting", {"Title": "dvarapala", "Priority": "high",
                                                "Tags": "lock", "Click": self.cfg["page"]})
        except OSError:
            return
        while not self.closed:
            try:
                for body in messages(f"{topic}-a", since):
                    if self.closed:
                        return
                    answer = parse_answer(unseal(key, body, TO_LAPTOP), self.id, self.n)
                    if answer:
                        on_answer(answer)   # keeps listening: the window ignores answers that fail its check
            except OSError:
                time.sleep(5)   # a dropped stream: reconnect

    def close(self):
        """Answered (here or there): the phone page drops the request."""
        if self.cfg is None or self.closed:
            return
        self.closed = True
        body = seal(self.cfg["key"], json.dumps({"t": "done", "id": self.id}).encode(), TO_PHONE)
        # Not a daemon: the window exits right after the run, and Python waits
        # for this one, so the phone really hears the request is done.
        threading.Thread(target=lambda: _quiet(publish, f"{self.cfg['topic']}-q", body)).start()


def _quiet(fn, *a):
    try:
        fn(*a)
    except OSError:
        pass
