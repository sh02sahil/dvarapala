"""Approving from the phone: the encryption (lib/phone.py), the pairing check
(lib/pair.py) and the root side's signature check (lib/phoneroot.py), with a
software passkey standing in for the phone's. No network, no root."""
import base64
import hashlib
import importlib.util
import json
import os
import pathlib
import tempfile
import time
import unittest

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(f"t_{name}", ROOT / "lib" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


phone, pair, phoneroot = load("phone"), load("pair"), load("phoneroot")
ORIGIN, RP = "https://example.github.io", "example.github.io"


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Passkey:
    """What the phone's authenticator does on navigator.credentials.get."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.spki = b64(self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))

    def sign(self, text, allow=(0, 1), origin=ORIGIN, rp=RP, flags=0x05, typ="webauthn.get"):
        signed = phoneroot.approval_text(text, list(allow)).encode()
        cd = json.dumps({"type": typ, "challenge": b64(hashlib.sha256(signed).digest()),
                         "origin": origin}).encode()
        ad = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + (1).to_bytes(4, "big")
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"ad": b64(ad), "cd": b64(cd), "sig": b64(sig)}


def request(exp=None, **kw):
    return json.dumps({"v": 1, "id": "r1", "requester": "Claude Code", "reason": "test",
                       "exp": int(time.time()) + 600 if exp is None else exp,
                       "commands": [{"cmd": "id", "why": "who", "as": "root", "cwd": "/"},
                                    {"cmd": "ls", "why": "look", "as": "user", "cwd": "/home/x"}], **kw},
                      separators=(",", ":"))


class Encryption(unittest.TestCase):
    def test_round_trip_and_nothing_else_opens_it(self):
        key = os.urandom(32)
        token = phone.seal(key, b"secret", phone.TO_PHONE)
        self.assertEqual(phone.unseal(key, token, phone.TO_PHONE), b"secret")
        self.assertIsNone(phone.unseal(os.urandom(32), token, phone.TO_PHONE))   # another key
        self.assertIsNone(phone.unseal(key, token, phone.TO_LAPTOP))             # reflected back
        self.assertIsNone(phone.unseal(key, token[:-2] + "AA", phone.TO_PHONE))  # tampered
        self.assertIsNone(phone.unseal(key, "not base64!", phone.TO_PHONE))
        self.assertNotEqual(token, phone.seal(key, b"secret", phone.TO_PHONE))   # fresh key per message


class Answers(unittest.TestCase):
    def test_only_well_formed_answers_for_this_request(self):
        proof = {"ad": "a", "cd": "c", "sig": "s"}
        ok = phone.parse_answer(json.dumps({"t": "answer", "id": "r1", "approve": True, "note": "n",
                                            "allow": [0, 2], "proof": proof}), "r1", 3)
        self.assertEqual(ok, {"approve": True, "allow": [0, 2], "note": "n", "proof": proof})
        deny = phone.parse_answer(json.dumps({"t": "answer", "id": "r1", "approve": False, "allow": [1]}), "r1", 3)
        self.assertEqual(deny, {"approve": False, "allow": [], "note": "", "proof": None})
        approve = {"t": "answer", "id": "r1", "approve": True, "proof": proof}
        for bad in ({"t": "answer", "id": "r2", "approve": False},       # another request
                    {"t": "answer", "id": "r1", "approve": True},        # approve without a proof
                    {**approve},                                         # ...or without ticks
                    {**approve, "allow": []},
                    {**approve, "allow": [3]},                           # out of range
                    {**approve, "allow": [2, 0]},                        # not as signed
                    {**approve, "allow": [0, 0]},
                    {**approve, "allow": [True]},
                    {"t": "answer", "id": "r1", "approve": "yes"},
                    {"t": "pair", "id": "r1", "approve": False}):
            self.assertIsNone(phone.parse_answer(json.dumps(bad), "r1", 3), bad)
        self.assertIsNone(phone.parse_answer(None, "r1", 3))
        long = phone.parse_answer(json.dumps({"t": "answer", "id": "r1", "approve": False, "note": "x" * 9999}), "r1", 3)
        self.assertEqual(len(long["note"]), phone.MAX_NOTE)


class Pairing(unittest.TestCase):
    def test_accepts_a_p256_passkey_from_the_paired_page_only(self):
        pk = Passkey()
        msg = {"t": "pair", "cred": "abc", "spki": pk.spki, "origin": ORIGIN, "rp": RP}
        page = ORIGIN + "/dvarapala/phone/"
        self.assertEqual(pair.check_pairing(json.dumps(msg), page)["spki"], pk.spki)
        self.assertIsNone(pair.check_pairing(json.dumps({**msg, "origin": "https://evil.example"}), page))
        self.assertIsNone(pair.check_pairing(json.dumps({**msg, "spki": b64(b"junk")}), page))
        self.assertIsNone(pair.check_pairing(None, page))


class RootCheck(unittest.TestCase):
    def setUp(self):
        self.pk = Passkey()
        self.cfg = {"uid": 1000, "origin": ORIGIN, "rp_id": RP, "cred": "abc", "spki": self.pk.spki}
        self.now = int(time.time())

    def check(self, text, proof, idx=(0,), allow=(0, 1)):
        return phoneroot.verify(self.cfg, text, proof, list(idx), list(allow), self.now)

    def test_a_fingerprint_signature_over_this_request_runs_it(self):
        text = request()
        self.assertEqual(self.check(text, self.pk.sign(text))["id"], "r1")

    def test_everything_else_is_refused(self):
        text = request()
        cases = {
            "another request": (text, self.pk.sign(request(reason="other"))),
            "another passkey": (text, Passkey().sign(text)),
            "no fingerprint (UP only)": (text, self.pk.sign(text, flags=0x01)),
            "another page": (text, self.pk.sign(text, origin="https://evil.example")),
            "another site": (text, self.pk.sign(text, rp="evil.example")),
            "a registration, not an approval": (text, self.pk.sign(text, typ="webauthn.create")),
            "ticks it wasn't signed for": (text, self.pk.sign(text, allow=(1,))),
            "too far in the future": (request(exp=self.now + 99999), self.pk.sign(request(exp=self.now + 99999))),
            "expired": (request(exp=self.now - 1), self.pk.sign(request(exp=self.now - 1))),
            "garbage": (text, {"ad": "!!", "cd": "", "sig": ""}),
        }
        for why, (t, proof) in cases.items():
            with self.assertRaises(phoneroot.Reject, msg=why):
                self.check(t, proof)
        proof = self.pk.sign(text)
        for idx in ([1], [], [5], [0, 0]):   # a YOU command, nothing, out of range, twice
            with self.assertRaises(phoneroot.Reject, msg=idx):
                self.check(text, proof, idx)
        unticked = self.pk.sign(text, allow=(1,))   # you ticked only the YOU command
        with self.assertRaises(phoneroot.Reject):
            self.check(text, unticked, [0], allow=(1,))

    def test_each_command_runs_once(self):
        req = json.loads(request())
        with tempfile.TemporaryDirectory() as d:
            used = os.path.join(d, "used.json")
            phoneroot.claim(used, req, [0], self.now)
            with self.assertRaises(phoneroot.Reject):
                phoneroot.claim(used, req, [0], self.now)
            phoneroot.claim(used, {**req, "id": "r2"}, [0], self.now)   # another request is fine
            # Expired entries are forgotten, so the file stays small.
            phoneroot.claim(used, {**req, "id": "r3"}, [0], req["exp"] + 1)
            with open(used) as f:
                self.assertEqual(set(json.load(f)), {"r3:0"})


if __name__ == "__main__":
    unittest.main()


class AuditRegressions(unittest.TestCase):
    """Each confirmed finding of security audit run-1, reproduced; each must stay fixed."""

    def setUp(self):
        self.pk = Passkey()
        self.cfg = {"uid": os.getuid(), "origin": ORIGIN, "rp_id": RP, "cred": "abc", "spki": self.pk.spki}

    def phone_answer(self, answer, cfg_path):
        """lib/dialog.py ApprovalWindow.phone_answer, run without GTK on a stand-in window."""
        import ast
        tree = ast.parse((ROOT / "lib" / "dialog.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ApprovalWindow")
        fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "phone_answer")
        pr = load("phoneroot")
        pr.CONFIG = cfg_path
        ns = {"json": json, "time": time, "phoneroot": pr, "journal": lambda m: None}
        exec(compile(ast.Module([fn], []), "dialog.py", "exec"), ns)

        class Note:
            text = ""

            def set_text(self, t):
                Note.text = t

        class Win:
            done = running = False
            signed = request()
            note = Note()
            checks = []
            ran = []

            def finish_denied(self, *a):
                self.ran.append(("denied",) + a)

            def on_run(self):
                self.ran.append(("run",))

        w = Win()
        ns["phone_answer"](w, answer)
        return w.ran

    def test_a_key_holder_cannot_approve_without_the_fingerprint(self):
        # dvarapala:dialog/phone-answer-proof-not-verified-before-user-run
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "phone.json")
            with open(cfg_path, "w") as f:
                json.dump(self.cfg, f)
            forged = {"approve": True, "allow": [1], "note": "", "proof": {"ad": "x", "cd": "x", "sig": "x"}}
            self.assertEqual(self.phone_answer(forged, cfg_path), [], "a forged approval must be ignored")
            real = {"approve": True, "allow": [1], "note": "", "proof": self.pk.sign(request(), allow=(1,))}
            self.assertEqual(self.phone_answer(real, cfg_path), [("run",)])

    def test_the_laptop_only_follows_attachments_on_the_broker(self):
        # dvarapala:phone/messages-attachment-url-unvalidated-fetch
        import io
        import urllib.request
        calls = []
        line = json.dumps({"event": "message", "message": "x", "attachment": {"url": "file:///etc/hostname"}})

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def geturl(self): return calls[-1]

        def fake(url, timeout=None):
            calls.append(url)
            return Resp((line + "\n").encode())
        real, urllib.request.urlopen = urllib.request.urlopen, fake
        try:
            self.assertEqual(list(phone.messages("dvp-t-a", 0, poll=True)), [])
        finally:
            urllib.request.urlopen = real
        self.assertEqual(calls, ["https://ntfy.sh/dvp-t-a/json?since=0&poll=1"])

    def test_hidden_characters_never_reach_root(self):
        # dvarapala:dialog-request-revalidation-bypass (the root side of it)
        now = int(time.time())
        for bad in ("echo \"checking \u202e\";id # tset\"", "id\r\x1b[2Kecho safe", "ls\u2028rm"):
            text = json.dumps({"v": 1, "id": "r1", "requester": "A", "reason": "", "exp": now + 600,
                               "commands": [{"cmd": bad, "why": "w", "as": "root", "cwd": "/"}]})
            with self.assertRaises(phoneroot.Reject):
                phoneroot.verify(self.cfg, text, self.pk.sign(text, allow=(0,)), [0], [0], now)

    def test_the_window_rechecks_the_request_file(self):
        # dvarapala:dialog-request-revalidation-bypass (the window side)
        import ast
        rules = load("rules")
        tree = ast.parse((ROOT / "lib" / "dialog.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Request")
        ns = {"json": json, "os": os, "pwd": __import__("pwd"), "rules": rules}
        exec(compile(ast.Module([cls], []), "dialog.py", "exec"), ns)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "request.json")
            for bad in ({"cmd": "echo \u202eid", "why": "w"}, {"cmd": "id", "why": "w", "as": "bogus"},
                        {"cmd": "id", "why": "two\nlines"}, {"cmd": "x" * 9000, "why": "w"}):
                with open(path, "w") as f:
                    json.dump({"id": "r1", "commands": [bad]}, f)
                with self.assertRaises(ValueError, msg=bad):
                    ns["Request"](path)
            with open(path, "w") as f:
                json.dump({"id": "../x", "commands": [{"cmd": "id", "why": "w"}]}, f)
            with self.assertRaises(ValueError):
                ns["Request"](path)
            with open(path, "w") as f:
                json.dump({"id": "r1", "commands": [{"cmd": "id", "why": "w"}]}, f)
            self.assertEqual(ns["Request"](path).commands, [("id", "w", "root", "/")])

    def test_pairing_keeps_the_secret_out_of_argv_and_shows_a_code(self):
        # dvarapala:pair-qrencode-argv-leak-and-unauthenticated-enrollment
        src = (ROOT / "lib" / "pair.py").read_text()
        self.assertNotIn('"2", url]', src)
        self.assertNotIn("a.png, url]", src)
        code = pair.pairing_code(self.pk.spki)
        self.assertRegex(code, r"^[0-9A-F]{4}-[0-9A-F]{4}$")
        self.assertNotEqual(code, pair.pairing_code(Passkey().spki))
        bad = {"t": "pair", "cred": "a'b", "spki": self.pk.spki, "origin": ORIGIN, "rp": RP}
        self.assertIsNone(pair.check_pairing(json.dumps(bad), ORIGIN + "/p/"))

    def test_a_replaced_pairing_counts_even_for_a_waiting_connection(self):
        # phoneroot/main/stale-enrollment-snapshot: main() reads the pairing again after the request arrives.
        src = (ROOT / "lib" / "phoneroot.py").read_text()
        main = src[src.index("def main():"):]
        self.assertLess(main.index("readline(MAX_LINE)"), main.rindex("with open(CONFIG)"))

    def test_an_unreadable_record_refuses_instead_of_forgetting(self):
        # phoneroot/claim/ledger-recovery (hardened even though unconfirmed)
        req = json.loads(request())
        with tempfile.TemporaryDirectory() as d:
            used = os.path.join(d, "used.json")
            with open(used, "w") as f:
                f.write("{\"r1:0\": ")   # a torn write
            with self.assertRaises(phoneroot.Reject):
                phoneroot.claim(used, req, [0], int(time.time()))
