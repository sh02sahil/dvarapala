#!/usr/bin/python3 -I
"""Root side of a phone approval: checks the passkey signature, then runs.

Started by systemd for each connection to /run/dvarapala-phone.sock
(dvarapala-phone.socket, Accept=yes), with the connection as stdin/stdout.
The window (dialog.py) sends one JSON line:

    {"req": "<the exact request text the phone showed>",
     "allow": [the command indexes you ticked on the phone, ascending],
     "proof": {"ad": authenticatorData, "cd": clientDataJSON, "sig": signature},
     "idx": [indexes of the root commands to run now: ascending, all ticked]}

and gets runner.py's event lines back, or {"event": "error", "message": ...}.

This replaces the sudo password, so it trusts nothing but the signature: it
must be by the passkey paired in /etc/dvarapala/phone.json (root-owned,
written only through an approval), made with your fingerprint (UV), on the
paired page, over this exact request and the commands you ticked, unexpired,
and each command runs at most once. What runs is read from the signed text,
never from the caller. Each ticked command is approved on its own (the
window runs them in order and stops at a failure; a direct caller may submit
them separately, which runs nothing you didn't tick, and each at most once).
"""
import base64
import fcntl
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import time

CONFIG = "/etc/dvarapala/phone.json"
USED = "/var/lib/dvarapala/phone-used.json"
RUNNER = "/usr/local/lib/dvarapala/runner.py"
MAX_LINE = 1024 * 1024
MAX_LIFETIME = 900   # a signed request older than the window's 10 minutes (+ slack) is refused


class Reject(Exception):
    pass


def _rules():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "dvarapala_rules", os.path.join(os.path.dirname(os.path.realpath(__file__)), "rules.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rules = _rules()


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def approval_text(req_text, allow):
    """What the phone signs: the request plus the commands you ticked."""
    return req_text + "\n#allow:" + ",".join(str(i) for i in allow)


def ascending(xs):
    return isinstance(xs, list) and all(isinstance(i, int) and not isinstance(i, bool) for i in xs) \
        and all(a < b for a, b in zip(xs, xs[1:]))


def check_assertion(cfg, req_text, proof, allow, now):
    """The request (parsed from the signed text) if your fingerprint signed
    exactly it and these ticks, on the paired page, unexpired; else Reject.
    The window (dialog.py) runs this too, before it acts on any phone answer."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        ad, cd, sig = b64d(proof["ad"]), b64d(proof["cd"]), b64d(proof["sig"])
        client = json.loads(cd)
        req = json.loads(req_text)
    except (KeyError, TypeError, ValueError):
        raise Reject("malformed proof")
    if not ascending(allow) or not allow:
        raise Reject("malformed command list")
    signed = approval_text(req_text, allow).encode()
    want = base64.urlsafe_b64encode(hashlib.sha256(signed).digest()).rstrip(b"=").decode()
    if client.get("type") != "webauthn.get" or client.get("challenge") != want:
        raise Reject("the signature is not for this request")
    if client.get("origin") != cfg["origin"] or client.get("crossOrigin"):
        raise Reject("signed on the wrong page")
    if len(ad) < 37 or ad[:32] != hashlib.sha256(cfg["rp_id"].encode()).digest():
        raise Reject("signed for the wrong site")
    if ad[32] & 0x05 != 0x05:   # user present + user verified (the fingerprint)
        raise Reject("signed without your fingerprint")
    key = serialization.load_der_public_key(b64d(cfg["spki"]))
    try:
        key.verify(sig, ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise Reject("bad signature")
    if not isinstance(req, dict) or not isinstance(req.get("exp"), int) or isinstance(req["exp"], bool) \
            or not now <= req["exp"] <= now + MAX_LIFETIME:
        raise Reject("the request has expired")
    # The same rules as the CLI and the window: what was shown is what runs.
    cmds = req.get("commands")
    try:
        if not isinstance(req.get("id"), str) or not rules.SAFE_ID.fullmatch(req["id"]) \
                or not isinstance(cmds, list):
            raise rules.BadRequest("bad request")
        rules.validate({"requester": req.get("requester", ""), "reason": req.get("reason", ""),
                        "commands": [{k: c.get(k) for k in ("cmd", "why", "as", "cwd")
                                      if k != "cwd" or c.get("as") == "user"} if isinstance(c, dict) else c
                                     for c in cmds]})
    except rules.BadRequest as e:
        raise Reject(f"the request breaks the rules ({e})")
    if allow[-1] >= len(cmds):
        raise Reject("ticks outside the request")
    return req


def verify(cfg, req_text, proof, idx, allow, now):
    """check_assertion, plus: idx are ticked root commands, ascending."""
    if not ascending(idx) or not idx:
        raise Reject("malformed command list")
    req = check_assertion(cfg, req_text, proof, allow, now)
    cmds = req["commands"]
    if not all(0 <= i < len(cmds) and i in allow and cmds[i].get("as") == "root" for i in idx):
        raise Reject("not ticked root commands of this request")
    return req


def claim(path, req, idx, now):
    """Records each (request, command) as run; Reject if any already was.
    Replaced atomically, and an unreadable record refuses rather than forgets."""
    lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                used = json.load(f)
            if not isinstance(used, dict):
                raise ValueError
        except FileNotFoundError:
            used = {}
        except ValueError:
            raise Reject("the record of used approvals is unreadable; fix or remove " + path)
        used = {k: v for k, v in used.items() if isinstance(v, int) and v >= now}   # forget expired
        keys = [f"{req['id']}:{i}" for i in idx]
        if any(k in used for k in keys):
            raise Reject("already run")
        used.update({k: req["exp"] for k in keys})
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(used, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        os.close(lock)


def peer_uid(fd=0):
    s = socket.socket(fileno=os.dup(fd))
    try:
        return struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    finally:
        s.close()


def error(msg):
    sys.stdout.write(json.dumps({"event": "error", "message": f"Phone approval refused: {msg}"}) + "\n")
    sys.stdout.flush()
    # Unread input at exit makes the kernel reset the connection, which would
    # throw this reply away; drain what has arrived (never wait for more).
    try:
        os.set_blocking(0, False)
        while os.read(0, 65536):
            pass
    except OSError:
        pass
    print(f"dvarapala-phone: refused: {msg}", file=sys.stderr)
    return 1


def main():
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
        if peer_uid() != cfg["uid"]:
            return error("not the paired user")
        msg = json.loads(sys.stdin.buffer.readline(MAX_LINE))
        # Read the pairing again: it may have been replaced while this
        # connection waited, and a replaced phone must not count.
        with open(CONFIG) as f:
            cfg = json.load(f)
        if peer_uid() != cfg["uid"]:
            return error("not the paired user")
        now = int(time.time())
        req = verify(cfg, msg["req"], msg["proof"], msg["idx"], msg["allow"], now)
        claim(USED, req, msg["idx"], now)
    except Reject as e:
        return error(str(e))
    except (OSError, ValueError, KeyError, TypeError) as e:
        return error(f"bad input ({type(e).__name__})")
    print(f"dvarapala-phone: request {req['id']} approved on the phone (fingerprint); running", file=sys.stderr)
    payload = {"id": req["id"], "requester": f"{req.get('requester')} (approved on phone)",
               "commands": [req["commands"][i]["cmd"] for i in msg["idx"]],
               "stop_on_failure": True, "timeout": 1800}
    p = subprocess.run(["/usr/bin/python3", "-I", RUNNER], input=(json.dumps(payload) + "\n").encode(),
                       stdout=sys.stdout.fileno())
    return p.returncode


if __name__ == "__main__":
    sys.exit(main())
