#!/usr/bin/env python3
"""MOEX DataMCP token helper: exchanges the personal access token (PAT)
for a short-lived access token and caches both outside the repository.
scripts/datamcp.py calls get_token() itself, so the exchange is automatic.

Commands:
  token   print a valid access token (for the MCP launcher only)
  status  print sanitized cache state, no network call

The initial PAT is read from the DATAMCP_TOKEN environment variable. If MOEX
rotates the refresh token, the new one is kept in the state file and used
from then on. If DATAMCP_TOKEN already holds an access token (a JWT that is
not an offline/refresh token), it is used as is. Tokens are never logged.
"""
import base64
import fcntl
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

EXCHANGE_URL = "https://platform.moex.com/api/lk/profile/personal-access-tokens/access-token"
STATE_DIR = os.path.expanduser(os.environ.get("DATAMCP_STATE_DIR", "~/.config/moex-datamcp"))
STATE_FILE = os.path.join(STATE_DIR, "state.json")
LOCK_FILE = os.path.join(STATE_DIR, "lock")
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RU_CA = os.path.join(REPO_DIR, "certs", "russian_trusted_ca.pem")
HEADERS = {
    "User-Agent": "moex-datamcp-local-helper/1.0",
    "Accept": "application/json",
}
SKEW = 120  # refresh this many seconds before expiry


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def ssl_context():
    ctx = ssl.create_default_context()
    for path in (RU_CA, os.environ.get("NODE_EXTRA_CA_CERTS"), os.environ.get("SSL_CERT_FILE")):
        if path and os.path.isfile(path):
            ctx.load_verify_locations(path)
    return ctx


def ensure_dir():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def exchange(refresh_token):
    body = json.dumps({"data": {"refresh_token": refresh_token}}).encode()
    req = urllib.request.Request(
        EXCHANGE_URL, data=body, method="POST",
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(),
        urllib.request.HTTPSHandler(context=ssl_context()),
        NoRedirect,
    )
    with opener.open(req, timeout=30) as resp:
        payload = json.load(resp)
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    if not isinstance(data, dict) or "access_token" not in data:
        data = payload
    access = data["access_token"]
    if "expires_in" in data:
        exp = time.time() + float(data["expires_in"])
    elif "exp" in data:
        exp = float(data["exp"])
    else:
        exp = time.time() + 300
    return access, exp, data.get("refresh_token")


def jwt_claims(token):
    """Unverified JWT payload, only to tell a PAT from an access token; {} if not a JWT."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        return json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return {}


def is_access_token(token):
    c = jwt_claims(token)
    return bool(c) and str(c.get("typ", "")).lower() not in ("offline", "refresh") \
        and c.get("exp", 0) - SKEW > time.time()


def get_token():
    env_tok = os.environ.get("DATAMCP_TOKEN", "").strip()
    if env_tok and is_access_token(env_tok):
        return env_tok
    ensure_dir()
    with open(LOCK_FILE, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        if state.get("access_token") and state.get("exp", 0) - SKEW > time.time():
            return state["access_token"]
        candidates = [t for t in (state.get("refresh_token"), env_tok) if t]
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            sys.exit("datamcp: DATAMCP_TOKEN is not set and no saved refresh token")
        last_err = None
        for rt in candidates:
            try:
                access, exp, rotated = exchange(rt)
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
                if e.code in (400, 401, 403):
                    continue
                break
            except Exception as e:  # network/TLS errors: do not retry another token
                last_err = type(e).__name__ + ": " + str(e)[:200]
                break
            state = {
                "refresh_token": rotated or rt,
                "rotated": bool(rotated and rotated != rt) or state.get("rotated", False),
                "access_token": access,
                "exp": exp,
                "updated": time.time(),
            }
            save_state(state)
            return access
        sys.exit(f"datamcp: token exchange failed ({last_err})")


def status():
    state = load_state()
    if not state:
        print("no cached state")
        return
    left = int(state.get("exp", 0) - time.time())
    print(json.dumps({
        "has_refresh_token": bool(state.get("refresh_token")),
        "refresh_token_rotated": state.get("rotated", False),
        "access_token_seconds_left": left,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.get("updated", 0))),
    }, indent=2))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "token":
        sys.stdout.write(get_token())
    elif cmd == "status":
        status()
    else:
        sys.exit("usage: datamcp_token.py token|status")
