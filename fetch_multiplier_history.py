#!/usr/bin/env python3
"""Fetch all historical multiplier changes for a Backed xStocks token.

The Backed.fi public API is keyed by token SYMBOL. This script accepts either a
symbol directly or a Solana mint address; when given a mint it resolves the
symbol on-chain via DexScreener's public API before querying Backed.

Docs:
  Current:    https://api.backed.fi/api/v1/token/{SYMBOL}/multiplier?network={NETWORK}
  Historical: https://api.backed.fi/api/v1/token/{SYMBOL}/multiplierUpdates?network={NETWORK}

Example:
  python3 fetch_multiplier_history.py Xs78JED6PFZxWc2wCEPspZW9kL3Se5J7L5TChKgsidH
  python3 fetch_multiplier_history.py STRCx --network Solana --json
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BACKED_API = "https://api.backed.fi/api/v1"
DEXSCREENER_API = "https://api.dexscreener.com/latest/dex/tokens"
B58_ALPHABET = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def http_get_json(url: str, timeout: float = 30.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "xstocks-multiplier-fetch/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def looks_like_mint(s: str) -> bool:
    return 32 <= len(s) <= 44 and all(c in B58_ALPHABET for c in s)


def resolve_symbol_from_mint(mint: str, network: str) -> tuple[str, str]:
    """Resolve a Solana mint to (symbol, name) via DexScreener."""
    data = http_get_json(f"{DEXSCREENER_API}/{mint}")
    pairs = data.get("pairs") or []
    # Prefer pairs on the requested chain when possible.
    wanted = network.lower()
    chosen = None
    for p in pairs:
        dex = (p.get("dexId") or "").lower()
        chain = (p.get("chainId") or "").lower()
        if wanted in ("solana",) and (chain == "solana" or dex == "raydium" or dex == "orca"):
            chosen = p
            break
    if chosen is None and pairs:
        chosen = pairs[0]
    if not chosen:
        raise SystemExit(f"Could not resolve a token symbol for mint {mint!r} via DexScreener.")
    base = chosen.get("baseToken") or {}
    return base.get("symbol", ""), base.get("name", "")


def fetch_current(symbol: str, network: str) -> dict:
    return http_get_json(f"{BACKED_API}/token/{urllib.parse.quote(symbol)}/multiplier"
                         f"?network={urllib.parse.quote(network)}")


def fetch_all_updates(symbol: str, network: str, page_size: int = 50) -> list[dict]:
    """Page through every multiplier update, oldest-first across the union."""
    nodes: list[dict] = []
    page = 0
    while True:
        url = (f"{BACKED_API}/token/{urllib.parse.quote(symbol)}/multiplierUpdates"
               f"?network={urllib.parse.quote(network)}&page={page}&pageSize={page_size}")
        try:
            data = http_get_json(url)
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Backed API error {e.code} for page {page}: {e.read().decode('utf-8','replace')}")
        page_info = data.get("page", {})
        batch = data.get("nodes", []) or []
        nodes.extend(batch)
        if not page_info.get("hasNextPage") or not batch:
            break
        page += 1
    # API returns newest-first; reverse for chronological order.
    nodes.reverse()
    return nodes


def fmt_dt(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M %Z").strip()
    except Exception:
        return iso


def pct_change(prev: float, new: float) -> str:
    if not prev:
        return "—"
    return f"{(new / prev - 1.0) * 100:+.4f}%"


def print_table(symbol: str, network: str, mint: str, current: dict, updates: list[dict]) -> None:
    print(f"Token:        {symbol}" + (f"  ({mint})" if mint else ""))
    print(f"Network:      {network}")
    if current:
        cm = current.get("currentMultiplier")
        nm = current.get("newMultiplier")
        act = current.get("activationDateTime")
        if cm is not None:
            print(f"Current mult: {cm}")
        if nm not in (None, 0) and act not in (None, 0):
            print(f"Pending mult: {nm}  (activates {fmt_dt(act) if isinstance(act,str) else act})")
    print(f"Historical changes: {len(updates)}")
    print()

    if not updates:
        print("No historical multiplier updates found.")
        return

    rows = [("#", "Activation (UTC)", "Multiplier", "Previous", "Delta", "Reason")]
    for i, u in enumerate(updates, 1):
        rows.append((
            str(i),
            fmt_dt(u.get("activationDateTime", "")),
            f"{u.get('multiplier'):.9g}",
            f"{u.get('previousMultiplier'):.9g}" if u.get("previousMultiplier") is not None else "—",
            pct_change(u.get("previousMultiplier") or 0.0, u.get("multiplier") or 0.0),
            u.get("reason") or "—",
        ))
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    sep = "  "
    for r_idx, row in enumerate(rows):
        line = sep.join(cell.ljust(widths[c]) if c < 2 else cell.rjust(widths[c]) for c, cell in enumerate(row))
        print(line)
        if r_idx == 0:
            print(sep.join("-" * widths[c] for c in range(len(widths))))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                               formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("token", help="Token symbol (e.g. STRCx) or Solana mint address.")
    p.add_argument("--network", default="Solana",
                   help="Backed network name (default: Solana). "
                        "One of: Solana, Ethereum, Polygon, Base, Arbitrum, ...")
    p.add_argument("--symbol", default=None,
                   help="Force a symbol instead of resolving from a mint.")
    p.add_argument("--json", action="store_true", dest="as_json",
                   help="Emit JSON instead of a table.")
    args = p.parse_args(argv)

    token = args.token.strip()
    symbol = args.symbol
    mint = ""

    if not symbol:
        if looks_like_mint(token):
            mint = token
            symbol, _name = resolve_symbol_from_mint(mint, args.network)
        else:
            symbol = token
    elif looks_like_mint(token):
        mint = token

    if not symbol:
        raise SystemExit("Could not determine token symbol.")

    current = fetch_current(symbol, args.network)
    updates = fetch_all_updates(symbol, args.network)

    if args.as_json:
        out = {
            "symbol": symbol,
            "network": args.network,
            "mint": mint or None,
            "current": current,
            "updates": updates,
        }
        print(json.dumps(out, indent=2))
        return 0

    print_table(symbol, args.network, mint, current, updates)
    return 0


if __name__ == "__main__":
    sys.exit(main())
