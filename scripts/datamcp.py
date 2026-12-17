"""MOEX DataMCP from a cloud session: the token comes from the DATAMCP_TOKEN variable.

python3 scripts/datamcp.py check                     # all six domains: init, tool list, anonymous rejection
python3 scripts/datamcp.py tools market              # tools of one domain with their descriptions
python3 scripts/datamcp.py call market TOOL '{...}'  # call a tool, print the result

DATAMCP_TOKEN may hold the personal access token (PAT) from the MOEX account: it is exchanged
for a short-lived access token automatically (scripts/datamcp_token.py; the access token and a
rotated refresh token are cached in ~/.config/moex-datamcp, or DATAMCP_STATE_DIR). An access token
put in DATAMCP_TOKEN directly is used as is. Tokens only go into headers and are never printed.
TLS is verified against the system roots plus the Russian Trusted Root CA
(certs/russian_trusted_ca.pem), which signs MOEX's certificates.
Streamable HTTP: JSON-RPC over POST, replies as JSON or as an SSE stream.
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import datamcp_token  # noqa: E402

BASE = "https://apim.moex.com/data-mcp/mcp/"
DOMAINS = ["market", "financials", "disclosures", "macro", "kpi", "algopack"]
RU_CA = Path(__file__).resolve().parent.parent / "certs" / "russian_trusted_ca.pem"
UA = "moex-datamcp-local-helper/1.0"


def _ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()        # system roots (and the session proxy's CA)
    ctx.load_verify_locations(cafile=str(RU_CA))
    return ctx


class Session:
    def __init__(self, domain: str, token: str | None):
        self.url, self.token, self.sid, self.n = BASE + domain, token, None, 0
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ctx()))

    def _post(self, msg: dict) -> tuple[int, dict | None]:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "User-Agent": UA}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, json.dumps(msg).encode(), h, method="POST")
        try:
            with self.opener.open(req, timeout=60) as r:
                self.sid = r.headers.get("Mcp-Session-Id") or self.sid
                body = r.read().decode("utf-8", "replace")
                code, ctype = r.status, r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            return e.code, None
        if not body.strip():
            return code, None
        if "event-stream" in ctype:               # last JSON-RPC message in the stream
            data = [l[5:].strip() for l in body.splitlines() if l.startswith("data:")]
            return code, json.loads(data[-1]) if data else None
        return code, json.loads(body)

    def rpc(self, method: str, params: dict | None = None) -> dict:
        self.n += 1
        code, r = self._post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        if code != 200 or r is None:
            raise RuntimeError(f"{method}: HTTP {code}")
        if "error" in r:
            raise RuntimeError(f"{method}: {r['error'].get('message', r['error'])}")
        return r["result"]

    def init(self) -> dict:
        res = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "trading-cloud", "version": "1.0"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return res

    def tools(self) -> list[dict]:
        out, cursor = [], None
        while True:
            r = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            out += r.get("tools", [])
            cursor = r.get("nextCursor")
            if not cursor:
                return out


def token() -> str:
    """A valid access token: from the cache, or exchanged from the PAT in DATAMCP_TOKEN."""
    if not os.environ.get("DATAMCP_TOKEN", "").strip() and not datamcp_token.load_state():
        sys.exit("DATAMCP_TOKEN не задан: добавьте PAT из личного кабинета MOEX в переменные окружения "
                 "и начните новую сессию")
    return datamcp_token.get_token()


def check() -> None:
    token()  # fail early if the exchange does not work
    print(f"{'домен':12} {'анонимно':>9}  {'инициализация':>13}  инструменты")
    for d in DOMAINS:
        anon, _ = Session(d, None)._post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        s = Session(d, token())  # cached; re-exchanged if the 5-minute token is about to expire
        try:
            info = s.init().get("serverInfo", {})
            init = "ok " + info.get("name", "")[:20]
            tl = s.tools()
            tools = f"{len(tl)}: " + ", ".join(x["name"] for x in tl[:6]) + (" …" if len(tl) > 6 else "")
        except Exception as e:  # report per domain, keep going
            init, tools = f"ошибка: {e}"[:40], "—"
        print(f"{d:12} {('отказ ' + str(anon)) if anon in (401, 403) else 'HTTP ' + str(anon):>9}  {init:>13}  {tools}")


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "check"
    if cmd == "check":
        check()
    elif cmd == "tools":
        s = Session(argv[1], token()); s.init()
        for x in s.tools():
            print(f"{x['name']}: {x.get('description', '').strip().splitlines()[0] if x.get('description') else ''}")
            print(f"    параметры: {json.dumps(x.get('inputSchema', {}).get('properties', {}), ensure_ascii=False)[:300]}")
    elif cmd == "call":
        s = Session(argv[1], token()); s.init()
        r = s.rpc("tools/call", {"name": argv[2], "arguments": json.loads(argv[3]) if len(argv) > 3 else {}})
        for c in r.get("content", []):
            print(c.get("text") if c.get("type") == "text" else json.dumps(c, ensure_ascii=False))
        if r.get("isError"):
            sys.exit(1)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
