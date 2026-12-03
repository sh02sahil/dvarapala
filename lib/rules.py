"""dvarapala's request rules, in one place: the CLI checks a request with them
before it opens the window, and the window (dialog.py) and the phone's root
check (phoneroot.py) check again, because the request file and the phone's
text are written by the same user the agent runs as. What is shown must be
what runs. Pure Python; installed root-owned next to dialog.py.
"""
import os
import re

MAX_COMMANDS, MAX_CMD, MAX_WHY, MAX_REASON, MAX_REQUESTER, MAX_CWD = 50, 8000, 500, 2000, 80, 1024
AS = ("root", "user")
SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
# Characters that can make displayed text differ from what runs: C0/C1
# controls (except tab/newline), bidi overrides and isolates, zero-width.
HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]")
# One line only: a newline in a cwd or a why can push text out of view.
ONE_LINE = re.compile("[\t\n]")


class BadRequest(ValueError):
    pass


def validate(req):
    if not isinstance(req, dict):
        raise BadRequest("the request must be a JSON object")
    cmds = req.get("commands")
    if not isinstance(cmds, list) or not cmds:
        raise BadRequest("'commands' must be a non-empty list")
    if len(cmds) > MAX_COMMANDS:
        raise BadRequest(f"at most {MAX_COMMANDS} commands per request")
    clean = []
    for i, c in enumerate(cmds):
        if not isinstance(c, dict) or not isinstance(c.get("cmd"), str) or not c["cmd"].strip():
            raise BadRequest(f"commands[{i}] needs a non-empty 'cmd' string")
        if not isinstance(c.get("why"), str) or not c["why"].strip():
            raise BadRequest(f"commands[{i}] needs a 'why': the user decides from it")
        if len(c["cmd"]) > MAX_CMD or len(c["why"]) > MAX_WHY:
            raise BadRequest(f"commands[{i}] is too long (cmd {MAX_CMD}, why {MAX_WHY} chars)")
        for field in ("cmd", "why"):
            if HIDDEN.search(c[field]):
                raise BadRequest(f"commands[{i}].{field} contains control or invisible characters")
        if ONE_LINE.search(c["why"]):
            raise BadRequest(f"commands[{i}].why must be one line")
        who = c.get("as", "root")
        if who not in AS:
            raise BadRequest(f"commands[{i}].as must be 'root' or 'user'")
        item = {"cmd": c["cmd"], "why": c["why"].strip(), "as": who}
        cwd = c.get("cwd")
        if cwd is not None:
            if who == "root":
                raise BadRequest(f"commands[{i}]: root commands always run from /, drop 'cwd'")
            if not isinstance(cwd, str) or not cwd.startswith("/") or len(cwd) > MAX_CWD:
                raise BadRequest(f"commands[{i}].cwd must be an absolute path")
            if HIDDEN.search(cwd) or ONE_LINE.search(cwd):
                raise BadRequest(f"commands[{i}].cwd contains control or invisible characters")
            item["cwd"] = os.path.normpath(cwd)
        clean.append(item)
    out = {"commands": clean}
    for field, limit in (("requester", MAX_REQUESTER), ("reason", MAX_REASON)):
        v = req.get(field, "")
        if not isinstance(v, str) or len(v) > limit:
            raise BadRequest(f"'{field}' must be a string of at most {limit} chars")
        if HIDDEN.search(v.replace("\n", " ")):
            raise BadRequest(f"'{field}' contains control or invisible characters")
        out[field] = v.strip()
    return out
