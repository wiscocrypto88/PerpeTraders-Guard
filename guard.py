#!/usr/bin/env python3
"""Perpetraders Guard: a risk co-pilot and auto-journal for MyFundedPerps accounts.

    python guard.py              start the Guard and open the dashboard (http://127.0.0.1:8798)
    python guard.py --check      test the key: list accounts and their rules, then exit

Everything runs on your own computer. Your API key is read from the .env file next to this
script, is only ever sent to MyFundedPerps, and never reaches the browser page.
Standard library only: no pip install needed (Python 3.9+).

What it does
  * Watches every account the key can see: equity, room left above the daily loss floor and
    the max drawdown floor, profit still needed. Warns as the room shrinks (dashboard, sound,
    optional Discord webhook to your own channel).
  * Pre-trade check: market, side, size, stop -> what a stop-out costs (fill estimate and
    both fees from the platform's own quote) as a share of the room you have left, plus the
    largest size that fits a risk budget.
  * Auto-journal: every closed position is saved with P&L, fees and hold time; optional
    export into the Trade Journal (trades.js).
  * Optional hard stop (off by default, needs a Read And Trade key): closes all positions
    once when the daily room falls to your threshold.
"""
import datetime as dt
import http.server
import importlib.util
import json
import math
import os
import random
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

VERSION = "0.3.0"
HERE = os.path.dirname(os.path.abspath(__file__))
LIVE_API = "https://developers.myfundedperpetuals.com"
SANDBOX_API = "https://sandbox.myfundedperpetuals.com"

LEVELS = ["ok", "caution", "danger", "breached"]   # worse to the right; "unknown" sits outside


# ---------------------------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------------------------
def load_env(path=None):
    """KEY=VALUE lines from .env (quotes stripped); real environment variables win."""
    env = {}
    path = path or os.path.join(HERE, ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for k in list(env) + [k for k in os.environ if k.startswith(("MFP_", "GUARD_"))]:
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def say(text):
    """print() that never crashes on a console that can't show emoji (Windows cp1252)."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, "replace").decode(enc), flush=True)


def flag(v):
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self, env):
        self.key = env.get("MFP_API_KEY", "").strip()
        self.base = env.get("MFP_API_BASE") or (SANDBOX_API if self.key.startswith("fp_test_") else LIVE_API)
        self.port = int(env.get("GUARD_PORT", 8798))
        self.poll_s = float(env.get("GUARD_POLL_SECONDS", 3))
        self.journal_s = float(env.get("GUARD_JOURNAL_SECONDS", 30))
        # Warning levels, as the share of the loss allowance still left.
        self.caution = float(env.get("GUARD_CAUTION_PCT", 50)) / 100
        self.danger = float(env.get("GUARD_DANGER_PCT", 25)) / 100
        # Hard stop: off unless GUARD_FLATTEN=on. Fires when daily room <= this share of the allowance.
        self.flatten = flag(env.get("GUARD_FLATTEN"))
        self.flatten_at = float(env.get("GUARD_FLATTEN_AT_PCT", 10)) / 100
        self.webhook = env.get("GUARD_DISCORD_WEBHOOK", "").strip()
        self.journal_dir = env.get("GUARD_TRADE_JOURNAL_DIR", "").strip()
        self.data_dir = env.get("GUARD_DATA_DIR") or os.path.join(HERE, "data")
        self.open_browser = not flag(env.get("GUARD_NO_BROWSER"))
        self.no_feed = flag(env.get("GUARD_NO_MARKET_FEED"))

    @property
    def environment(self):
        return "sandbox" if self.key.startswith("fp_test_") else "live"


# ---------------------------------------------------------------------------------------------
# REST client
# ---------------------------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status, code, message, body=None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message, self.body = status, code, message, body or {}


class Api:
    """Thin client for https://developers.myfundedperpetuals.com/v1. Retries 429/500/503 with
    Retry-After (or jittered backoff); reuses the same Idempotency-Key on every retry."""

    def __init__(self, key, base, sleep=time.sleep):
        self.key, self.base, self.sleep = key, base.rstrip("/"), sleep
        self.calls = 0

    def request(self, method, path, body=None, idem=None, query=None, tries=5):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "User-Agent": f"perpetraders-guard/{VERSION}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif method == "POST":
            data = b""
        if idem:
            headers["Idempotency-Key"] = idem
        for attempt in range(tries):
            self.calls += 1
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    raw = r.read()
                    return r.status, (json.loads(raw) if raw else {}), dict(r.headers)
            except urllib.error.HTTPError as e:
                raw = e.read()
                try:
                    payload = json.loads(raw) if raw else {}
                except ValueError:
                    payload = {}
                err = payload.get("error") or {}
                if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                    self.sleep(retry_after(e.headers, attempt))
                    continue
                raise ApiError(e.code, err.get("code", "http_error"), err.get("message", e.reason), payload)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < tries - 1:
                    self.sleep(retry_after({}, attempt))
                    continue
                raise ApiError(0, "network", str(getattr(e, "reason", e)))
        raise ApiError(0, "retries_exhausted", url)

    def get(self, path, **query):
        return self.request("GET", path, query=query or None)[1]

    # Convenience wrappers (all return the "data" member) ----------------------------------
    def accounts(self):
        return self.get("/v1/accounts")["data"]

    def account(self, aid):
        return self.get(f"/v1/accounts/{q(aid)}")["data"]

    def policy(self, aid):
        return self.get(f"/v1/accounts/{q(aid)}/trading-policy")["data"]

    def open_positions(self, aid):
        return self.get("/v1/positions", account_id=aid, status="open")["data"]

    def closed_positions(self, aid, max_pages=5):
        out, cursor = [], None
        for _ in range(max_pages):
            page = self.get("/v1/positions", account_id=aid, status="closed", limit=100, cursor=cursor)
            out += page.get("data", [])
            cursor = page.get("next_cursor")
            if not page.get("has_more") or not cursor:
                break
        return out

    def markets(self):
        return self.get("/v1/markets")["data"]

    def market(self, mid):
        return self.get(f"/v1/markets/{q(mid)}")["data"]

    def quote(self, mid, side, size):
        return self.get(f"/v1/markets/{q(mid)}/quote", side=side, size=fmt_num(size))["data"]

    def close_all(self, aid, idem, max_rounds=20):
        """Close every open position. 202 means 'slice done, call again with the same key'."""
        for _ in range(max_rounds):
            status, body, headers = self.request("POST", f"/v1/accounts/{q(aid)}/close-all-positions", idem=idem)
            if status != 202:
                return body.get("data", {})
            self.sleep(retry_after(headers, 0))
        raise ApiError(202, "close_all_incomplete", "close-all still running after retries")


def q(s):
    return urllib.parse.quote(str(s), safe="")


def retry_after(headers, attempt):
    try:
        return max(1.0, float((headers or {}).get("Retry-After")))
    except (TypeError, ValueError):
        return min(30.0, 2 ** attempt + random.random())


def fmt_num(x):
    s = f"{x:.10f}".rstrip("0").rstrip(".")
    return s or "0"


# ---------------------------------------------------------------------------------------------
# Risk assessment (pure functions: easy to test)
# ---------------------------------------------------------------------------------------------
def allowance(account, pct_key):
    """Dollar size of a loss limit: starting balance x the rule's percent (None if no such rule)."""
    req = ((account.get("risk") or {}).get("requirements") or {})
    pct = req.get(pct_key)
    if pct is None or not account.get("starting_balance"):
        return None
    return account["starting_balance"] * pct / 100


def level_for(fraction, cfg):
    if fraction is None:
        return "unknown"
    if fraction <= 0:
        return "breached"
    if fraction < cfg.danger:
        return "danger"
    if fraction < cfg.caution:
        return "caution"
    return "ok"


def worst(*levels):
    known = [l for l in levels if l in LEVELS]
    return max(known, key=LEVELS.index) if known else "unknown"


def assess(account, cfg):
    """Turn an Account (with risk) into what the dashboard shows."""
    r = account.get("risk") or {}
    out = {
        "id": account["id"], "name": account.get("display_name") or account.get("name"),
        "number": account.get("account_number"), "stage": account.get("stage"),
        "status": account.get("status"), "starting_balance": account.get("starting_balance"),
        "balance": account.get("balance"), "equity": r.get("equity"),
        "unrealized_pnl": r.get("unrealized_pnl"), "marks_complete": r.get("marks_complete", False),
        "missing_markets": r.get("missing_markets") or [], "margin_used": r.get("margin_used"),
        "available_balance": r.get("available_balance"), "gross_exposure": r.get("gross_exposure"),
        "remaining_profit": r.get("remaining_profit"),
        "remaining_profit_equity": r.get("remaining_profit_equity"),
        "requirements": r.get("requirements") or {}, "observed_at": r.get("observed_at"),
    }
    for kind, room_key, floor_key, pct_key in (("daily", "daily_loss_room", "daily_loss_floor", "daily_loss_pct"),
                                               ("drawdown", "max_drawdown_room", "max_drawdown_floor", "max_drawdown_pct")):
        room, allow = r.get(room_key), allowance(account, pct_key)
        frac = None
        if room is not None and allow:
            frac = max(0.0, min(1.0, room / allow)) if room > 0 else 0.0
        elif room is not None and room <= 0:
            frac = 0.0
        out[kind] = {"room": room, "floor": r.get(floor_key), "allowance": allow,
                     "fraction": frac, "level": level_for(frac, cfg)}
    target = allowance(account, "profit_target_pct")
    rp = r.get("remaining_profit")
    out["target"] = {"amount": target, "remaining": rp,
                     "progress": (max(0.0, min(1.0, 1 - rp / target)) if target and rp is not None else None)}
    out["level"] = worst(out["daily"]["level"], out["drawdown"]["level"])
    if account.get("status") in ("failed", "closed"):
        out["level"] = "breached" if account.get("status") == "failed" else out["level"]
    return out


# ---------------------------------------------------------------------------------------------
# Pre-trade check
# ---------------------------------------------------------------------------------------------
def floor_to_step(x, step):
    if not step:
        return x
    n = math.floor(x / step + 1e-9)
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(n * step, decimals)


def stop_cost(side, fill, stop, size, fee_bps, entry_fee=None):
    """Dollars lost if the stop fills: price move + entry fee + exit fee (taker fee assumed)."""
    move = (fill - stop) if side == "buy" else (stop - fill)
    if move <= 0:
        return None
    e_fee = entry_fee if entry_fee is not None else fill * size * fee_bps / 1e4
    x_fee = stop * size * fee_bps / 1e4
    return move * size + e_fee + x_fee


def pretrade(api, view, market_id, side, size, stop, risk_pct=None, policy=None):
    side = side.lower()
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    m = api.market(market_id)
    size = float(size) if size else m["min_size"]
    qt = api.quote(market_id, side, size)
    if not qt.get("fillable", True):
        return {"ok": False, "error": f"Not fillable: {qt.get('unfillable_reason')}", "market": m, "quote": qt}
    fill = qt.get("estimated_fill_price") or (qt.get("ask") if side == "buy" else qt.get("bid"))
    fee_bps = qt.get("fee_bps") or 0
    stop = float(stop)
    cost = stop_cost(side, fill, stop, size, fee_bps, qt.get("estimated_fee"))
    if cost is None:
        return {"ok": False, "error": f"The stop must be {'below' if side == 'buy' else 'above'} the "
                                      f"estimated fill ({fill:g}) for a {side}.", "market": m, "quote": qt}
    daily, dd = view["daily"], view["drawdown"]
    res = {
        "ok": True, "market_id": market_id, "symbol": m.get("symbol"), "side": side, "size": size,
        "fill": fill, "stop": stop, "fee_bps": fee_bps, "entry_fee": qt.get("estimated_fee"),
        "notional": qt.get("estimated_notional") or fill * size, "loss_at_stop": round(cost, 2),
        "stop_distance_pct": abs(fill - stop) / fill * 100,
        "pct_of_daily_room": (cost / daily["room"] * 100) if daily["room"] and daily["room"] > 0 else None,
        "pct_of_drawdown_room": (cost / dd["room"] * 100) if dd["room"] and dd["room"] > 0 else None,
        "warnings": [],
    }
    if daily["room"] is not None and cost >= daily["room"]:
        res["warnings"].append("A stop-out at this size would break the daily loss limit.")
    if dd["room"] is not None and cost >= dd["room"]:
        res["warnings"].append("A stop-out at this size would break the max drawdown limit.")
    if res["notional"] < (m.get("min_notional") or 0):
        res["warnings"].append(f"Below the ${m['min_notional']:g} minimum order value.")
    if policy:
        cap = (policy.get("limits") or {}).get("max_position_value_usd")
        if cap and res["notional"] > cap:
            res["warnings"].append(f"Above this account's ${cap:,.0f} max position value.")
        if (policy.get("trading_halt") or {}).get("platform"):
            res["warnings"].append("Trading is halted on the platform right now.")
        if policy.get("restriction"):
            res["warnings"].append("This account is reduce-only: " + policy["restriction"].get("reason", ""))
    # Largest size whose stop-out stays within risk_pct of the daily room.
    if risk_pct and daily["room"] and daily["room"] > 0:
        budget = daily["room"] * float(risk_pct) / 100
        per_unit = abs(fill - stop) + (fill + stop) * fee_bps / 1e4
        best = floor_to_step(budget / per_unit, m.get("size_step") or m.get("min_size"))
        res["risk_pct"] = float(risk_pct)
        res["risk_budget"] = round(budget, 2)
        res["max_size"] = best if best >= (m.get("min_size") or 0) else 0
        if not res["max_size"]:
            res["warnings"].append("Even the minimum size risks more than that budget with this stop.")
    return res


# ---------------------------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------------------------
def journal_record(p):
    pnl, fees, funding = p.get("realized_pnl") or 0, p.get("fees") or 0, p.get("funding") or 0
    hold = ((p.get("closed_at") or 0) - (p.get("opened_at") or 0)) / 1000
    return {
        "position_id": p["id"], "account_id": p.get("account_id"), "market_id": p.get("market_id"),
        "symbol": p.get("symbol"), "side": p.get("side"), "size": p.get("size"),
        "entry_price": p.get("entry_price"), "exit_price": p.get("exit_price"), "leverage": p.get("leverage"),
        "opened_at": p.get("opened_at"), "closed_at": p.get("closed_at"), "hold_seconds": max(0, hold),
        "realized_pnl": pnl, "fees": fees, "funding": funding,
        # Fees are charged on top of realized P&L for orders (per the API docs); funding is shown
        # separately because the docs don't say which sign means paid.
        "net_pnl": round(pnl - fees, 2), "close_reason": p.get("close_reason"),
    }


def local_dt(ms):
    return dt.datetime.fromtimestamp(ms / 1000) if ms else None


def stats(records, day=None):
    """Summary numbers; day = local date to restrict to."""
    rs = [r for r in records if day is None or (local_dt(r["closed_at"]) and local_dt(r["closed_at"]).date() == day)]
    wins = [r for r in rs if r["net_pnl"] > 0]
    losses = [r for r in rs if r["net_pnl"] < 0]
    gross_win = sum(r["realized_pnl"] for r in rs if r["realized_pnl"] > 0)
    fees = sum(r["fees"] for r in rs)
    by_hour = {}
    for r in rs:
        h = local_dt(r["closed_at"]).hour if r.get("closed_at") else None
        if h is not None:
            b = by_hour.setdefault(h, {"trades": 0, "net": 0.0})
            b["trades"] += 1
            b["net"] = round(b["net"] + r["net_pnl"], 2)
    return {
        "trades": len(rs), "wins": len(wins), "losses": len(losses),
        "win_rate": (len(wins) / len(rs) * 100) if rs else None,
        "net": round(sum(r["net_pnl"] for r in rs), 2), "fees": round(fees, 2),
        "fees_pct_of_gross_wins": (fees / gross_win * 100) if gross_win else None,
        "avg_win": (sum(r["net_pnl"] for r in wins) / len(wins)) if wins else None,
        "avg_loss": (sum(r["net_pnl"] for r in losses) / len(losses)) if losses else None,
        "avg_hold_min": (sum(r["hold_seconds"] for r in rs) / len(rs) / 60) if rs else None,
        "by_hour": {str(k): v for k, v in sorted(by_hour.items())},
    }


class Journal:
    def __init__(self, path):
        self.path = path
        self.records = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.records = {r["position_id"]: r for r in json.load(f)}
            except (ValueError, KeyError):
                self.records = {}

    def add(self, positions):
        new = []
        for p in positions:
            if p.get("status") == "closed" and p.get("id") and p["id"] not in self.records:
                rec = journal_record(p)
                self.records[p["id"]] = rec
                new.append(rec)
        if new:
            self.save()
        return new

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(self.records.values(), key=lambda r: r.get("closed_at") or 0), f, indent=1)
        os.replace(tmp, self.path)

    def ordered(self):
        return sorted(self.records.values(), key=lambda r: r.get("closed_at") or 0, reverse=True)


def export_to_trade_journal(journal_dir, records, account_names):
    """Add closed MFP positions to the Trade Journal's trades.js (skips ones already there)."""
    path = os.path.join(journal_dir, "journal.py")
    if not os.path.exists(path):
        raise FileNotFoundError(f"journal.py not found in {journal_dir}")
    spec = importlib.util.spec_from_file_location("trade_journal_mod", path)
    tj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tj)
    trades = tj.load()
    have = {t.get("mfpPositionId") for t in trades}
    added = 0
    for r in records:
        if r["position_id"] in have:
            continue
        o, c = local_dt(r["opened_at"]), local_dt(r["closed_at"])
        date = (o or c).strftime("%Y-%m-%d")
        t = {
            "date": date, "entryTime": o.strftime("%H:%M") if o else "", "exitTime": c.strftime("%H:%M") if c else "",
            "instrument": r["symbol"], "direction": r["side"], "contracts": r["size"],
            "entryPrice": r["entry_price"], "exitPrice": r["exit_price"], "fees": round(r["fees"], 2),
            "pnl": r["net_pnl"], "account": account_names.get(r["account_id"], r["account_id"]),
            "setup": "MFP auto-import", "notes": f"Closed by {r.get('close_reason') or 'user'}.",
            "mfpPositionId": r["position_id"], "createdAt": dt.datetime.now().isoformat(timespec="seconds"),
        }
        t["id"] = tj.new_id(trades, date, t["entryTime"])
        trades.append(tj.derive(t))
        added += 1
    if added:
        tj.save(trades)
    return added


# ---------------------------------------------------------------------------------------------
# Trade reviews (the questions asked after each closed trade)
# ---------------------------------------------------------------------------------------------
# Field names match the Trade Journal (trade-journal/index.html), so a review syncs straight in.
REVIEW_FIELDS = {
    "setup": str, "thesis": str, "planned": bool, "preEmotions": list, "followedPlan": bool,
    "exitedEarly": bool, "exitReason": str, "postEmotions": list, "mistakes": list,
    "confidence": int, "grade": str, "lessons": str,
}
REVIEW_WINDOW_MS = 24 * 3600 * 1000   # on first start, only trades from the last day are queued


def clean_review(raw):
    """Keep only known fields with the right types (the page is local, but be strict anyway)."""
    out = {}
    for k, kind in REVIEW_FIELDS.items():
        v = raw.get(k)
        if v is None or v == "":
            continue
        if kind is bool:
            out[k] = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "y")
        elif kind is int:
            try:
                out[k] = max(1, min(10, int(v)))
            except (TypeError, ValueError):
                pass
        elif kind is list:
            out[k] = [str(x)[:40] for x in (v if isinstance(v, list) else [v]) if str(x).strip()][:12]
        else:
            out[k] = str(v)[:2000]
    if out.get("grade") and out["grade"].upper() not in ("A", "B", "C", "D", "F"):
        out.pop("grade")
    elif out.get("grade"):
        out["grade"] = out["grade"].upper()
    return out


def group_stats(records, key_fn):
    """{label: {trades, net, avg, win_rate}} for reviewed records; key_fn returns a label or a list."""
    groups = {}
    for r in records:
        keys = key_fn(r)
        for k in (keys if isinstance(keys, list) else [keys]):
            if k is None:
                continue
            g = groups.setdefault(k, {"trades": 0, "net": 0.0, "wins": 0})
            g["trades"] += 1
            g["net"] += r["net_pnl"]
            g["wins"] += r["net_pnl"] > 0
    return {k: {"trades": g["trades"], "net": round(g["net"], 2), "avg": round(g["net"] / g["trades"], 2),
                "win_rate": g["wins"] / g["trades"] * 100} for k, g in groups.items()}


def insights(records):
    """What the reviews say: plan vs no plan, feelings going in, costliest mistakes, grades."""
    rev = [r for r in records if r.get("review")]
    rv = lambda r: r["review"]
    yn = lambda v: None if v is None else ("Yes" if v else "No")
    plan = group_stats(rev, lambda r: yn(rv(r).get("followedPlan")))
    feelings = group_stats(rev, lambda r: rv(r).get("preEmotions") or None)
    mistakes = group_stats(rev, lambda r: [m for m in (rv(r).get("mistakes") or []) if m != "None"] or None)
    grades = group_stats(rev, lambda r: rv(r).get("grade"))
    lines = []
    if "Yes" in plan and "No" in plan:
        y, n = plan["Yes"], plan["No"]
        lines.append(f"Following your plan: {y['trades']} trades, avg ${y['avg']:+,.2f}. "
                     f"Breaking it: {n['trades']} trades, avg ${n['avg']:+,.2f}.")
    ranked = sorted(((k, v) for k, v in feelings.items() if v["trades"] >= 2), key=lambda kv: kv[1]["avg"])
    if len(ranked) >= 2:
        lo, hi = ranked[0], ranked[-1]
        lines.append(f"Your best trades start {hi[0].lower()} (avg ${hi[1]['avg']:+,.2f} over {hi[1]['trades']}); "
                     f"your worst start {lo[0].lower()} (avg ${lo[1]['avg']:+,.2f} over {lo[1]['trades']}).")
    costly = sorted(((k, v) for k, v in mistakes.items() if v["net"] < 0), key=lambda kv: kv[1]["net"])
    if costly:
        k, v = costly[0]
        lines.append(f"Costliest mistake: {k.lower()}, {v['trades']} time(s), ${v['net']:+,.2f} in total.")
    return {"reviewed": len(rev), "total": len(records), "plan": plan, "feelings": feelings,
            "mistakes": mistakes, "grades": grades, "lines": lines}


def sync_review_to_trade_journal(journal_dir, position_id, review):
    """Copy a review onto the matching Trade Journal entry (added earlier by the auto-export)."""
    path = os.path.join(journal_dir, "journal.py")
    spec = importlib.util.spec_from_file_location("trade_journal_mod", path)
    tj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tj)
    trades = tj.load()
    for t in trades:
        if t.get("mfpPositionId") == position_id:
            t.update(review)
            if review.get("setup"):
                t["setup"] = review["setup"]
            tj.save(trades)
            return True
    return False


# ---------------------------------------------------------------------------------------------
# Money in vs money out
# ---------------------------------------------------------------------------------------------
# List prices (USD, before codes) from MyFundedPerps' docs, 2026-11-24. The API has no purchase
# or payout history, so spend is estimated from the accounts the key can see; any price can be
# overridden on the dashboard. None = not published: the dashboard asks for it.
LIST_PRICES = {
    "Elite 3% DLL": {5000: 49, 10000: 95, 25000: 249, 50000: 495},
    "Elite No DLL": {5000: 99, 10000: 194, 25000: 482, 50000: 965},
}
PRIZE_ONLY = {("Select", 1000), ("Select", 2500), ("Elite", 1000)}   # giveaway-only sizes, never sold


def parse_program(name):
    """'Elite 3% DLL 5K Challenge' -> ('Elite 3% DLL', 5000); None if it doesn't look like a challenge."""
    m = re.match(r"^\s*(.*?)\s+([\d.]+)\s*K\b", name or "", re.I)
    if not m:
        return None
    return m.group(1).strip(), int(round(float(m.group(2)) * 1000))


def money_summary(accounts, records, book):
    """Spend per program/size (purchased challenges only) and payouts the user logged."""
    disc = book.get("discount_pct") or 0
    prices = book.get("prices") or {}
    groups = {}
    funded_gaps = []
    by_acct = {}
    for r in records:
        by_acct[r.get("account_id")] = by_acct.get(r.get("account_id"), 0) + r["net_pnl"]
    for a in accounts:
        name = a.get("display_name") or a.get("name") or ""
        if a.get("stage") == "funded":
            # A funded account comes from passing, so it costs nothing. If its balance is lower
            # than its own trades explain, the difference was probably withdrawn.
            explained = (a.get("starting_balance") or 0) + by_acct.get(a["id"], 0)
            gap = round(explained - (a.get("balance") or 0), 2)
            if gap >= 25:
                funded_gaps.append({"account_id": a["id"], "name": name, "number": a.get("account_number"),
                                    "withdrawn_estimate": gap})
            continue
        p = parse_program(name)
        if not p:
            continue
        key = f"{p[0]}|{p[1]}"
        g = groups.setdefault(key, {"key": key, "program": p[0], "size": p[1], "count": 0,
                                    "statuses": {}, "first": None, "last": None})
        g["count"] += 1
        g["statuses"][a.get("status")] = g["statuses"].get(a.get("status"), 0) + 1
        c = a.get("created_at")
        if c:
            g["first"] = min(g["first"] or c, c)
            g["last"] = max(g["last"] or c, c)
    out, spent, unknown = [], 0.0, 0
    for key, g in sorted(groups.items(), key=lambda kv: (kv[1]["program"], kv[1]["size"])):
        lp = LIST_PRICES.get(g["program"], {}).get(g["size"])
        if key in prices and prices[key] is not None:
            each, source = float(prices[key]), "you set"
        elif (g["program"], g["size"]) in PRIZE_ONLY:
            each, source = 0.0, "prize (not sold)"
        elif lp is not None:
            each, source = round(lp * (1 - disc / 100), 2), f"list ${lp}" + (f" − {disc:g}%" if disc else "")
        else:
            each, source = None, "price unknown"
        g.update(list_price=lp, each=each, source=source,
                 subtotal=None if each is None else round(each * g["count"], 2))
        if each is None:
            unknown += g["count"]
        else:
            spent += each * g["count"]
        out.append(g)
    payouts = sorted(book.get("payouts") or [], key=lambda p: p.get("date") or "", reverse=True)
    paid = round(sum(p.get("amount") or 0 for p in payouts), 2)
    logged = {p.get("account_id") for p in payouts if p.get("account_id")}
    return {"groups": out, "spent": round(spent, 2), "unknown_accounts": unknown, "paid_out": paid,
            "net": round(paid - spent, 2), "payouts": payouts, "discount_pct": disc,
            "possible_payouts": [g for g in funded_gaps if g["account_id"] not in logged],
            "purchased": sum(g["count"] for g in out if not g["source"].startswith("prize"))}


class Book:
    """Small JSON store for things the API can't tell us: prices paid, payouts, review settings."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.data = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.data = json.load(f)
            except ValueError:
                self.data = {}
        if "review_since" not in self.data:
            self.data["review_since"] = int(clock() * 1000) - REVIEW_WINDOW_MS
            self.save()

    def get(self, k, default=None):
        return self.data.get(k, default)

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


# ---------------------------------------------------------------------------------------------
# Trade replay candles
# ---------------------------------------------------------------------------------------------
REPLAY_INTERVALS = [("1m", 60), ("3m", 180), ("5m", 300), ("15m", 900), ("1h", 3600), ("4h", 14400), ("1d", 86400)]
SPOT_1S = "https://data-api.binance.vision/api/v3/klines"


# ---------------------------------------------------------------------------------------------
# Trade videos: MyFundedPerps' own share clips, attached to a trade by the user
# ---------------------------------------------------------------------------------------------
VIDEO_TYPES = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".m4v": "video/mp4"}
VIDEO_MAX_BYTES = 500 * 1024 * 1024
VIDEO_SCAN_DAYS = 30


def video_folders():
    """Where browsers usually save MFP's share videos (Downloads first)."""
    home = os.path.expanduser("~")
    out = []
    for sub in ("Downloads", "Desktop", "Videos", os.path.join("OneDrive", "Desktop"), os.path.join("OneDrive", "Downloads")):
        p = os.path.join(home, sub)
        if os.path.isdir(p) and p not in out:
            out.append(p)
    return out


class VideoStore:
    """data/videos/<position>.<ext> plus index.json {position_id: {file, name, size, added}}."""

    def __init__(self, folder, clock=time.time):
        self.folder, self.clock = folder, clock
        self.index_path = os.path.join(folder, "index.json")
        self.lock = threading.Lock()
        self.index = {}
        if os.path.exists(self.index_path):
            try:
                with open(self.index_path, encoding="utf-8") as f:
                    self.index = json.load(f)
            except (OSError, ValueError):
                self.index = {}

    def _save(self):
        os.makedirs(self.folder, exist_ok=True)
        tmp = self.index_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.index, f, indent=1)
        os.replace(tmp, self.index_path)

    @staticmethod
    def ext_for(name, ctype=""):
        ext = os.path.splitext(name or "")[1].lower()
        if ext in VIDEO_TYPES:
            return ext
        for e, t in VIDEO_TYPES.items():
            if ctype.startswith(t):
                return e
        raise ValueError("only .mp4, .webm, .mov or .m4v videos can be attached")

    @staticmethod
    def file_for(position_id, name, ext):
        stem = re.sub(r'[<>:"/\|?*\x00-\x1f]', "_", os.path.splitext(os.path.basename(name or ""))[0]).strip(" .")[:80]
        return re.sub(r"[^\w.-]", "_", position_id) + "/" + (stem or "trade") + ext

    def path(self, position_id):
        v = self.index.get(position_id)
        if not v:
            return None
        p = os.path.join(self.folder, v["file"])
        return p if os.path.exists(p) else None

    def info(self, position_id):
        v = self.index.get(position_id)
        return dict(v, position_id=position_id) if v and self.path(position_id) else None

    def all(self):
        return {pid: v for pid, v in self.index.items() if self.path(pid)}

    def save_stream(self, position_id, stream, length, name, ctype=""):
        if length <= 0:
            raise ValueError("empty file")
        if length > VIDEO_MAX_BYTES:
            raise ValueError("video is larger than 500 MB")
        ext = self.ext_for(name, ctype)
        os.makedirs(self.folder, exist_ok=True)
        fname = self.file_for(position_id, name, ext)
        tmp = os.path.join(self.folder, fname + ".part")
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        left = length
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = stream.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            os.remove(tmp)
            raise ValueError("upload was cut off")
        return self._commit(position_id, tmp, fname, name, length)

    def save_copy(self, position_id, src):
        ext = self.ext_for(src)
        size = os.path.getsize(src)
        if size > VIDEO_MAX_BYTES:
            raise ValueError("video is larger than 500 MB")
        os.makedirs(self.folder, exist_ok=True)
        fname = self.file_for(position_id, os.path.basename(src), ext)
        tmp = os.path.join(self.folder, fname + ".part")
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        with open(src, "rb") as a, open(tmp, "wb") as b:
            while True:
                chunk = a.read(1 << 20)
                if not chunk:
                    break
                b.write(chunk)
        return self._commit(position_id, tmp, fname, os.path.basename(src), size)

    def _commit(self, position_id, tmp, fname, name, size):
        with self.lock:
            old = self.path(position_id)
            final = os.path.join(self.folder, fname)
            if old and os.path.abspath(old) != os.path.abspath(final):
                os.remove(old)
                self._prune(old)
            os.replace(tmp, final)
            self.index[position_id] = {"file": fname, "name": os.path.basename(name or fname)[:120],
                                       "size": size, "added": int(self.clock() * 1000)}
            self._save()
        return self.info(position_id)

    def _prune(self, path):
        d = os.path.dirname(path)
        if os.path.abspath(d) != os.path.abspath(self.folder):
            try:
                os.rmdir(d)
            except OSError:
                pass

    def remove(self, position_id):
        with self.lock:
            p = self.path(position_id)
            if p:
                os.remove(p)
                self._prune(p)
            self.index.pop(position_id, None)
            self._save()
        return {"ok": True}


def find_local_videos(folders=None, days=VIDEO_SCAN_DAYS, now=None, limit=30):
    """Recent video files in Downloads/Desktop/Videos and their direct subfolders, newest first."""
    now = now or time.time()
    out, seen = [], set()

    def scan(d, label, depth):
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if depth and not e.name.startswith((".", "$")):
                        scan(e.path, label + "\\" + e.name if os.name == "nt" else label + "/" + e.name, depth - 1)
                    continue
                if os.path.splitext(e.name)[1].lower() not in VIDEO_TYPES or not e.is_file():
                    continue
                st = e.stat()
            except OSError:
                continue
            key = os.path.normcase(os.path.abspath(e.path))
            if key in seen or now - st.st_mtime > days * 86400 or st.st_size > VIDEO_MAX_BYTES:
                continue
            seen.add(key)
            out.append({"path": e.path, "name": e.name, "folder": label, "size": st.st_size,
                        "modified": int(st.st_mtime * 1000)})

    for d in folders if folders is not None else video_folders():
        scan(d, os.path.basename(d), 1)        # the folder itself + one level of subfolders
    out.sort(key=lambda v: -v["modified"])
    return out[:limit]


def replay_window(rec):
    """Window around a trade: context before entry and after exit, sized to the hold time."""
    o, c = int(rec["opened_at"]), int(rec.get("closed_at") or rec["opened_at"])
    hold = max(60_000, c - o)
    pad = max(10 * 60_000, int(hold * 0.6))
    start, end = o - pad, c + pad
    for name, secs in REPLAY_INTERVALS:
        if (end - start) / (secs * 1000) <= 400:
            return start, end, name, secs
    return start, end, "1d", 86400


def norm_candle(c):
    return {"t": int(c["openTime"]), "o": float(c["open"]), "h": float(c["high"]), "l": float(c["low"]),
            "c": float(c["close"])}


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": f"perpetraders-guard/{VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def spot_1s(coin, start, end):
    """Binance spot 1-second candles (public data mirror), paged; [] when unavailable."""
    out, t = [], start
    while t < end and len(out) < 4000:
        rows = fetch_json(f"{SPOT_1S}?symbol={q(coin)}&interval=1s&startTime={t}&endTime={end}&limit=1000")
        if not rows:
            break
        out += [{"t": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4])} for r in rows]
        t = int(rows[-1][0]) + 1000
        if len(rows) < 1000:
            break
    return out


def align_to(detail, bars, bar_ms):
    """Shift spot 1s candles by each minute's basis so they line up with the perp's own price."""
    if not detail or not bars:
        return detail
    closes = {b["t"]: b["c"] for b in bars}
    last_in_bar = {}
    for d in detail:
        last_in_bar[d["t"] - d["t"] % bar_ms] = d["c"]
    basis = {k: closes[k] - v for k, v in last_in_bar.items() if k in closes}
    if not basis:
        return detail
    fallback = sum(basis.values()) / len(basis)
    out = []
    for d in detail:
        b = basis.get(d["t"] - d["t"] % bar_ms, fallback)
        out.append({k: (v + b if k != "t" else v) for k, v in d.items()})
    return out


def excursions(rec, candles):
    """Best and worst price reached while the trade was open, in price and dollars."""
    o, c = rec["opened_at"], rec.get("closed_at") or rec["opened_at"]
    inside = [k for k in candles if k["t"] + 1 > o - 60_000 and k["t"] <= c]
    if not inside or rec.get("entry_price") is None:
        return None
    sign = 1 if rec.get("side") == "long" else -1
    hi, lo = max(k["h"] for k in inside), min(k["l"] for k in inside)
    best, worst = (hi, lo) if sign > 0 else (lo, hi)
    size, entry = rec.get("size") or 0, rec["entry_price"]
    return {"best_price": best, "worst_price": worst,
            "mfe": round((best - entry) * sign * size, 2), "mae": round((worst - entry) * sign * size, 2),
            "captured": round(((rec.get("exit_price") or entry) - entry) * sign * size, 2)}


# ---------------------------------------------------------------------------------------------
# News (public RSS feeds, no keys)
# ---------------------------------------------------------------------------------------------
NEWS_FEEDS = [
    ("Cointelegraph", "crypto", "https://cointelegraph.com/rss"),
    ("CNBC Markets", "markets", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("MarketWatch", "markets", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("Investing.com", "futures", "https://www.investing.com/rss/news_25.rss"),
    ("Decrypt", "crypto", "https://decrypt.co/feed"),
]


def parse_rss(xml_bytes, source, category):
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    items = []
    root = ET.fromstring(xml_bytes)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link.startswith(("http://", "https://")):
            continue
        ts = None
        try:
            ts = int(parsedate_to_datetime(it.findtext("pubDate") or "").timestamp() * 1000)
        except (TypeError, ValueError, IndexError):
            pass
        items.append({"title": re.sub(r"\s+", " ", title)[:240], "link": link, "source": source,
                      "category": category, "time": ts})
    return items


# ---------------------------------------------------------------------------------------------
# The Guard
# ---------------------------------------------------------------------------------------------
class Guard:
    def __init__(self, cfg, api=None, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.api = api or Api(cfg.key, cfg.base)
        self.lock = threading.RLock()
        self.views, self.positions, self.policies = {}, {}, {}
        self.raw_accounts = {}
        self.events = []          # newest first
        self.errors = []
        self.flattened = {}       # account_id -> local date string when the hard stop fired
        self.journal = Journal(os.path.join(cfg.data_dir, "journal.json"))
        self.book = Book(os.path.join(cfg.data_dir, "book.json"), clock)
        self.videos = VideoStore(os.path.join(cfg.data_dir, "videos"), clock)
        self.journal_fetched = set()   # finished (failed/passed) accounts: their history can't change
        self.feed = None               # live market stream (mfpws.MarketFeed), live keys only
        self.news_cache = (0, [])
        self.market_meta = {}          # market_id -> REST market (provider, coin, symbol, max_leverage)
        self.last_account_list = 0
        self.markets_cache = None
        self.stop = threading.Event()

    # ---- events / alerts ----------------------------------------------------------------
    def event(self, kind, text, account_id=None, notify=False):
        e = {"time": int(self.clock() * 1000), "kind": kind, "text": text, "account_id": account_id}
        with self.lock:
            self.events.insert(0, e)
            del self.events[200:]
        say(f"[{dt.datetime.now():%H:%M:%S}] {text}")
        if notify and self.cfg.webhook:
            threading.Thread(target=self.post_webhook, args=(text,), daemon=True).start()
        return e

    def post_webhook(self, text):
        try:
            req = urllib.request.Request(self.cfg.webhook, data=json.dumps({"content": text[:1900]}).encode(),
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": f"perpetraders-guard/{VERSION}"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as ex:  # a webhook problem must never stop the Guard
            self.note_error(f"Discord webhook failed: {ex}")

    def note_error(self, text):
        with self.lock:
            self.errors.insert(0, {"time": int(self.clock() * 1000), "text": text})
            del self.errors[20:]
        say("  ! " + text)

    # ---- polling --------------------------------------------------------------------------
    def refresh_accounts(self):
        accts = self.api.accounts()
        with self.lock:
            ids = {a["id"] for a in accts}
            for a in accts:
                self.raw_accounts[a["id"]] = a
            for gone in set(self.raw_accounts) - ids:
                self.raw_accounts.pop(gone, None)
                self.views.pop(gone, None)
        for a in accts:
            if a.get("status") == "active":
                try:
                    self.policies[a["id"]] = self.api.policy(a["id"])
                except ApiError as e:
                    self.note_error(f"trading policy for {a.get('display_name')}: {e}")
        self.last_account_list = self.clock()

    def tick(self):
        """One risk pass over every active account."""
        if self.clock() - self.last_account_list > 60 or not self.raw_accounts:
            self.refresh_accounts()
        for aid, a in list(self.raw_accounts.items()):
            if a.get("status") != "active":
                with self.lock:
                    self.views[aid] = assess(a, self.cfg)
                continue
            try:
                full = self.api.account(aid)
                pos = self.api.open_positions(aid)
            except ApiError as e:
                self.note_error(f"{a.get('display_name')}: {e}")
                continue
            view = assess(full, self.cfg)
            view["open_positions"] = len(pos)
            with self.lock:
                prev = self.views.get(aid)
                self.views[aid] = view
                self.positions[aid] = pos
                self.raw_accounts[aid] = {**a, **{k: v for k, v in full.items() if k != "risk"}}
            self.check_levels(prev, view)
            self.maybe_flatten(view, pos)

    def check_levels(self, prev, view):
        for kind, label in (("daily", "daily loss limit"), ("drawdown", "max drawdown limit")):
            new = view[kind]["level"]
            old = prev[kind]["level"] if prev else "ok"
            if new == "unknown" or old == new:
                continue
            room, frac = view[kind]["room"], view[kind]["fraction"]
            name = view["name"]
            if new in LEVELS and (old not in LEVELS or LEVELS.index(new) > LEVELS.index(old)):
                icon = {"caution": "⚠️", "danger": "🚨", "breached": "⛔"}.get(new, "")
                if new == "breached":
                    text = f"{icon} {name}: the {label} has been reached."
                else:
                    text = (f"{icon} {name}: ${room:,.2f} left before the {label} "
                            f"({frac * 100:.0f}% of the allowance).")
                self.event(new, text, view["id"], notify=True)
            elif prev:
                self.event("recovered", f"✅ {name}: back to {new} on the {label} "
                                        f"(${room:,.2f} of room).", view["id"])

    def maybe_flatten(self, view, positions):
        if not self.cfg.flatten or not positions:
            return
        d = view["daily"]
        if d["fraction"] is None or d["fraction"] > self.cfg.flatten_at:
            return
        today = dt.date.today().isoformat()
        aid = view["id"]
        if self.flattened.get(aid) == today:
            return
        self.flattened[aid] = today          # once per account per day, even if the call fails
        idem = f"guard-flatten-{aid}-{today}"[:128]
        self.event("flatten", f"🛑 {view['name']}: daily room is down to ${d['room']:,.2f}. "
                              f"Closing all {len(positions)} open position(s).", aid, notify=True)
        try:
            op = self.api.close_all(aid, idem)
            self.event("flatten", f"🛑 {view['name']}: close-all {op.get('status')}, "
                                  f"{op.get('succeeded_count', 0)} closed, {op.get('failed_count', 0)} failed.",
                       aid, notify=True)
        except ApiError as e:
            hint = " (the key needs Read And Trade access)" if e.status == 403 else ""
            self.event("flatten_failed", f"❌ {view['name']}: close-all failed: {e}{hint}. "
                                         f"Close your positions by hand.", aid, notify=True)

    def journal_tick(self):
        new = []
        for aid, a in list(self.raw_accounts.items()):
            done = a.get("status") != "active"
            if done and aid in self.journal_fetched:
                continue
            try:
                new += self.journal.add(self.api.closed_positions(aid))
                if done:
                    self.journal_fetched.add(aid)
            except ApiError as e:
                self.note_error(f"journal: {e}")
        since = self.book.get("review_since") or 0
        fresh = [r for r in new if (r.get("closed_at") or 0) >= since]
        for r in fresh[:5]:
            self.event("review", f"📒 Trade closed: {r['symbol']} {r['side']} {r['net_pnl']:+,.2f}. "
                                 f"Answer a few quick questions on the dashboard to journal it.", r.get("account_id"))
        if new and self.cfg.journal_dir:
            names = {a: v.get("display_name") or v.get("name") for a, v in self.raw_accounts.items()}
            try:
                n = export_to_trade_journal(self.cfg.journal_dir, new, names)
                if n:
                    self.event("journal", f"📒 {n} trade(s) added to the Trade Journal.")
            except Exception as ex:
                self.note_error(f"Trade Journal export: {ex}")
        return new

    def run(self):
        last_journal = 0
        while not self.stop.is_set():
            try:
                self.tick()
            except ApiError as e:
                self.note_error(str(e))
                if e.status == 401:
                    self.event("error", "The API key was refused (401). Check MFP_API_KEY in .env.")
                    self.stop.wait(60)
            except Exception as ex:
                self.note_error(f"unexpected: {ex!r}")
            if self.clock() - last_journal >= self.cfg.journal_s:
                last_journal = self.clock()
                try:
                    self.journal_tick()
                except Exception as ex:
                    self.note_error(f"journal: {ex!r}")
            self.stop.wait(self.cfg.poll_s)

    # ---- dashboard data -------------------------------------------------------------------
    def state(self):
        with self.lock:
            records = self.journal.ordered()
            vids = self.videos.all()
            return {
                "version": VERSION, "environment": self.cfg.environment, "now": int(self.clock() * 1000),
                "settings": {"caution_pct": self.cfg.caution * 100, "danger_pct": self.cfg.danger * 100,
                             "flatten": self.cfg.flatten, "flatten_at_pct": self.cfg.flatten_at * 100,
                             "webhook": bool(self.cfg.webhook), "trade_journal": bool(self.cfg.journal_dir)},
                "accounts": [dict(v, positions=self.positions.get(k, []), policy=slim_policy(self.policies.get(k)))
                             for k, v in self.views.items()],
                "events": self.events[:50], "errors": self.errors[:5],
                "journal": {"today": stats(records, dt.date.today()), "all": stats(records),
                            "recent": [dict(r, video=r["position_id"] in vids) for r in records[:25]]},
                "to_review": self.pending_reviews(records),
                "insights": insights(records),
                "money": money_summary(list(self.raw_accounts.values()), records, self.book.data),
            }

    def pending_reviews(self, records):
        since = self.book.get("review_since") or 0
        skipped = set(self.book.get("skipped") or [])
        rows = [r for r in records if not r.get("review") and r["position_id"] not in skipped
                and (r.get("closed_at") or 0) >= since]
        out = []
        for r in rows[:10]:
            v = self.views.get(r.get("account_id")) or {}
            allow = (v.get("daily") or {}).get("allowance")
            out.append(dict(r, account_name=v.get("name"),
                            pct_of_daily_allowance=(r["net_pnl"] / allow * 100) if allow else None))
        return {"count": len(rows), "items": out}

    # ---- actions from the dashboard ------------------------------------------------------
    def save_review(self, position_id, raw):
        with self.lock:
            rec = self.journal.records.get(position_id)
            if not rec:
                raise ValueError("unknown trade")
            review = clean_review(raw)
            review["reviewedAt"] = dt.datetime.now().isoformat(timespec="seconds")
            rec["review"] = review
            self.journal.save()
        if self.cfg.journal_dir:
            try:
                sync_review_to_trade_journal(self.cfg.journal_dir, position_id, review)
            except Exception as ex:
                self.note_error(f"Trade Journal sync: {ex}")
        return {"ok": True}

    def review_older(self, last):
        """Queue your most recent `last` trades for review too (never moves the window forward)."""
        with self.lock:
            closed = sorted((r.get("closed_at") or 0 for r in self.journal.records.values()), reverse=True)
            if not closed:
                return {"ok": True}
            since = closed[min(max(1, last), len(closed)) - 1]
            self.book.data["review_since"] = min(self.book.get("review_since") or since, since)
            self.book.save()
        return {"ok": True}

    def skip_review(self, position_id):
        with self.lock:
            skipped = self.book.data.setdefault("skipped", [])
            if position_id not in skipped:
                skipped.append(position_id)
            del skipped[:-500]
            self.book.save()
        return {"ok": True}

    def set_money(self, body):
        with self.lock:
            d = self.book.data
            if "discount_pct" in body:
                v = body["discount_pct"]
                d["discount_pct"] = None if v in (None, "") else max(0.0, min(100.0, float(v)))
            if "price" in body:
                key, v = str(body["price"]["key"])[:80], body["price"].get("each")
                prices = d.setdefault("prices", {})
                if v in (None, ""):
                    prices.pop(key, None)
                else:
                    prices[key] = max(0.0, float(v))
            if "add_payout" in body:
                p = body["add_payout"]
                amt = float(p["amount"])
                if amt <= 0:
                    raise ValueError("amount must be above 0")
                d.setdefault("payouts", []).append({
                    "id": uuid.uuid4().hex[:10], "amount": round(amt, 2),
                    "date": str(p.get("date") or dt.date.today().isoformat())[:10],
                    "account_id": str(p.get("account_id") or "")[:64] or None,
                    "note": str(p.get("note") or "")[:200]})
            if "delete_payout" in body:
                d["payouts"] = [p for p in d.get("payouts") or [] if p.get("id") != body["delete_payout"]]
            self.book.save()
        return {"ok": True}

    # ---- markets, replay, news, journal pages ----------------------------------------------
    def load_markets(self):
        if not self.market_meta:
            self.market_meta = {m["market_id"]: m for m in self.api.markets()}
        return self.market_meta

    def start_feed(self):
        """Live market stats for the screener + candle history for replays (needs a live key)."""
        if self.feed or not self.cfg.key.startswith("fp_live_") or self.cfg.no_feed:
            return
        if HERE not in sys.path:          # started from another folder (e.g. a launcher)
            sys.path.insert(0, HERE)
        import mfpws
        self.feed = mfpws.MarketFeed(self.cfg.key)
        self.feed.start(list(self.load_markets().values()))

    def screener(self):
        meta = self.load_markets()
        snap = self.feed.snapshot() if self.feed else {}
        rows = []
        for mid, m in meta.items():
            s = snap.get((m.get("provider"), m.get("coin"))) or {}
            f8 = s.get("fundingRate")
            hours = s.get("fundingIntervalHours") or 8
            rows.append({"market_id": mid, "symbol": m.get("symbol"), "coin": m.get("coin"), "provider": m.get("provider"),
                         "max_leverage": m.get("max_leverage"), "price": s.get("markPx"), "change_24h": s.get("change24hPct"),
                         "funding_pct": None if f8 is None else f8 * 100, "funding_hours": hours,
                         "funding_apr": None if f8 is None else f8 * (24 / hours) * 365 * 100,
                         "open_interest": s.get("openInterestUsd"), "volume_24h": s.get("dayNtlVlm"),
                         "next_funding": s.get("nextFundingTime")})
        return {"connected": bool(self.feed and self.feed.connected),
                "error": None if not self.feed else self.feed.last_error,
                "available": bool(self.feed), "rows": rows}

    def replay(self, position_id):
        rec = self.journal.records.get(position_id)
        if not rec:
            raise ValueError("unknown trade")
        cache = os.path.join(self.cfg.data_dir, "candles", re.sub(r"[^\w.-]", "_", position_id) + ".json")
        if os.path.exists(cache):
            with open(cache, encoding="utf-8") as f:
                data = json.load(f)
        else:
            start, end, interval, secs = replay_window(rec)
            meta = self.load_markets().get(rec.get("market_id")) or {}
            provider = meta.get("provider") or (rec.get("market_id") or "|").split("|")[0]
            coin = meta.get("coin") or (rec.get("market_id") or "|").split("|")[-1]
            if not self.feed:
                raise ValueError("Trade replay needs a live API key (MyFundedPerps' price history is only "
                                 "served to live keys).")
            for _ in range(20):                      # the feed may still be connecting
                if self.feed.connected:
                    break
                time.sleep(0.5)
            bars = [norm_candle(c) for c in self.feed.candles(provider, coin, interval, start, end)]
            bars.sort(key=lambda b: b["t"])
            detail, detail_note = [], None
            hold = (rec.get("closed_at") or rec["opened_at"]) - rec["opened_at"]
            if provider == "binance" and interval == "1m" and hold <= 30 * 60_000:
                try:
                    raw = spot_1s(coin, max(start, rec["opened_at"] - 5 * 60_000),
                                  min(end, (rec.get("closed_at") or rec["opened_at"]) + 5 * 60_000))
                    detail = align_to(raw, bars, 60_000)
                    detail_note = "1-second detail from Binance spot, shifted each minute to match MyFundedPerps' price."
                except Exception as ex:
                    detail_note = f"1-second detail unavailable ({ex.__class__.__name__})."
            data = {"interval": interval, "interval_s": secs, "bars": bars, "detail": detail,
                    "detail_note": detail_note, "source": f"MyFundedPerps {provider} {coin} {interval} candles",
                    "window": [start, end]}
            final = (rec.get("closed_at") or 0) and (time.time() * 1000 - rec["closed_at"] > 15 * 60_000)
            if bars and final:                     # only cache once the candles can no longer change
                os.makedirs(os.path.dirname(cache), exist_ok=True)
                with open(cache, "w", encoding="utf-8") as f:
                    json.dump(data, f)
        data["trade"] = rec
        data["excursions"] = excursions(rec, data["detail"] or data["bars"])
        data["account_name"] = (self.views.get(rec.get("account_id")) or {}).get("name")
        return data

    def news(self):
        if time.time() - self.news_cache[0] < 300 and self.news_cache[1]:
            return {"items": self.news_cache[1]}
        items = []
        for source, cat, url in NEWS_FEEDS:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (perpetraders-guard)"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    items += parse_rss(r.read(), source, cat)
            except Exception as ex:
                self.note_error(f"news feed {source}: {ex.__class__.__name__}")
        seen, out = set(), []
        for it in sorted(items, key=lambda i: i["time"] or 0, reverse=True):
            k = it["title"].lower()[:80]
            if k not in seen:
                seen.add(k)
                out.append(it)
        self.news_cache = (time.time(), out[:150])
        return {"items": self.news_cache[1]}

    # ---- trade videos (MFP share clips the user attaches) ----------------------------------
    def _trade(self, position_id):
        rec = self.journal.records.get(position_id)
        if not rec:
            raise ValueError("unknown trade")
        return rec

    def video_list(self):
        return {"videos": self.videos.all(), "can_copy": os.name == "nt"}

    def local_videos(self):
        used = {v["name"] for v in self.videos.all().values()}
        return {"folders": [os.path.basename(f) for f in video_folders()],
                "files": [dict(f, attached=f["name"] in used) for f in find_local_videos()]}

    def attach_local_video(self, position_id, path):
        self._trade(position_id)
        allowed = {os.path.normcase(os.path.abspath(f["path"])) for f in find_local_videos()}
        if os.path.normcase(os.path.abspath(path or "")) not in allowed:
            raise ValueError("pick a video from the list (recent files in Downloads, Desktop or Videos)")
        return self.videos.save_copy(position_id, path)

    def attach_uploaded_video(self, position_id, stream, length, name, ctype):
        self._trade(position_id)
        return self.videos.save_stream(position_id, stream, length, name, ctype)

    def remove_video(self, position_id):
        return self.videos.remove(position_id)

    def copy_video(self, position_id):
        """Put the video file on the Windows clipboard so it can be pasted into Discord or X."""
        p = self.videos.path(position_id)
        if not p:
            raise ValueError("no video attached to this trade")
        if os.name != "nt":
            raise ValueError("copying files to the clipboard is Windows-only; use Download instead")
        import subprocess
        lit = p.replace("'", "''")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            f"Set-Clipboard -LiteralPath '{lit}'"], capture_output=True, timeout=20)
        if r.returncode:
            raise ValueError("couldn't copy to the clipboard")
        return {"ok": True}

    def reveal_video(self, position_id):
        p = self.videos.path(position_id)
        if not p:
            raise ValueError("no video attached to this trade")
        import subprocess
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.abspath(p)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", p])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(p)])
        return {"ok": True}

    def journal_query(self, account_id=None, offset=0, limit=50):
        with self.lock:
            recs = [r for r in self.journal.ordered() if not account_id or r.get("account_id") == account_id]
            names = {k: v.get("name") for k, v in self.views.items()}
        vids = self.videos.all()
        page = [dict(r, account_name=names.get(r.get("account_id")), video=r["position_id"] in vids)
                for r in recs[offset:offset + limit]]
        return {"total": len(recs), "offset": offset, "items": page, "stats": stats(recs),
                "insights": insights(recs)}

    def market_list(self):
        if self.markets_cache is None or self.clock() - self.markets_cache[0] > 3600:
            ms = self.api.markets()
            self.markets_cache = (self.clock(), [{"market_id": m["market_id"], "symbol": m.get("symbol"),
                                                  "provider": m.get("provider")} for m in ms
                                                 if m.get("trading_enabled", True)])
        return self.markets_cache[1]

    def pretrade(self, account_id, **kw):
        with self.lock:
            view = self.views.get(account_id)
            pol = self.policies.get(account_id)
        if not view:
            raise ValueError("unknown account")
        return pretrade(self.api, view, policy=pol, **kw)


def slim_policy(p):
    if not p:
        return None
    lim = p.get("limits") or {}
    return {"max_open_positions": lim.get("max_open_positions"),
            "max_position_value_usd": lim.get("max_position_value_usd"),
            "trades_per_day": lim.get("trades_per_day"), "halted": (p.get("trading_halt") or {}).get("platform"),
            "reduce_only": bool(p.get("restriction")), "fee_exempt": p.get("fee_exempt")}


# ---------------------------------------------------------------------------------------------
# Local web server (127.0.0.1 only; the key never leaves this process)
# ---------------------------------------------------------------------------------------------
def make_handler(guard):
    page = os.path.join(HERE, "dashboard.html")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "html" in ctype else ""))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def drain(self, limit=2 << 20):
            """Read a small unread request body so the browser gets our error instead of a reset."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if 0 < n <= limit:
                    self.rfile.read(n)
            except (ValueError, OSError):
                pass

        def send_video(self, position_id, download=False):
            p = guard.videos.path(position_id)
            if not p:
                return self.send(404, {"error": "no video attached to this trade"})
            size = os.path.getsize(p)
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            ext = os.path.splitext(p)[1].lower()
            self.send_header("Content-Type", VIDEO_TYPES.get(ext, "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Cache-Control", "no-store")
            if download:
                name = re.sub(r"[^\w. -]", "_", (guard.videos.index.get(position_id) or {}).get("name") or ("trade" + ext))
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            try:
                with open(p, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = f.read(min(1 << 18, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return self.send(403, {"error": "local access only"})
            url = urllib.parse.urlparse(self.path)
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    with open(page, "rb") as f:
                        return self.send(200, f.read(), "text/html")
                if url.path == "/api/state":
                    return self.send(200, guard.state())
                if url.path == "/api/markets":
                    return self.send(200, guard.market_list())
                if url.path == "/api/screener":
                    return self.send(200, guard.screener())
                if url.path == "/api/news":
                    return self.send(200, guard.news())
                if url.path == "/api/replay":
                    return self.send(200, guard.replay(qs["position_id"]))
                if url.path == "/api/videos":
                    return self.send(200, guard.video_list())
                if url.path == "/api/videos/local":
                    return self.send(200, guard.local_videos())
                if url.path == "/api/video":
                    return self.send_video(qs["position_id"], qs.get("download") == "1")
                if url.path == "/api/journal":
                    return self.send(200, guard.journal_query(qs.get("account_id"), int(qs.get("offset") or 0),
                                                              min(200, int(qs.get("limit") or 50))))
                if url.path == "/api/pretrade":
                    return self.send(200, guard.pretrade(
                        qs.get("account_id"), market_id=qs["market_id"], side=qs.get("side", "buy"),
                        size=float(qs["size"]) if qs.get("size") else None, stop=float(qs["stop"]),
                        risk_pct=float(qs["risk_pct"]) if qs.get("risk_pct") else None))
                return self.send(404, {"error": "not found"})
            except ApiError as e:
                return self.send(502, {"ok": False, "error": e.message or str(e)})
            except (KeyError, ValueError) as e:
                return self.send(400, {"ok": False, "error": str(e) if isinstance(e, ValueError) else f"missing {e}"})
            except Exception as e:   # market feed / network problems: tell the page, keep serving
                return self.send(502, {"ok": False, "error": f"{e.__class__.__name__}: {e}"})

        def do_POST(self):
            # Only this dashboard may change data: same host, same-origin JSON (stops other
            # websites from posting to the local Guard through the browser).
            host = self.headers.get("Host") or ""
            origin = self.headers.get("Origin") or ""
            ctype = self.headers.get("Content-Type") or ""
            url = urllib.parse.urlparse(self.path)
            upload = url.path == "/api/video/upload" and ctype.startswith("video/")
            if host.split(":")[0] not in ("127.0.0.1", "localhost") or origin != f"http://{host}" or                     not (upload or ctype.startswith("application/json")):
                self.drain()
                return self.send(403, {"ok": False, "error": "local dashboard only"})
            if upload:
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    return self.send(200, guard.attach_uploaded_video(qs["position_id"], self.rfile, n,
                                                                      qs.get("name") or "", ctype))
                except (KeyError, ValueError, OSError) as e:
                    self.drain()
                    self.close_connection = True
                    return self.send(400, {"ok": False, "error": f"missing {e}" if isinstance(e, KeyError) else str(e)})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 100_000)
                body = json.loads(self.rfile.read(n) or b"{}")
                path = urllib.parse.urlparse(self.path).path
                if path == "/api/review":
                    return self.send(200, guard.save_review(str(body["position_id"]), body.get("review") or {}))
                if path == "/api/review/skip":
                    return self.send(200, guard.skip_review(str(body["position_id"])))
                if path == "/api/review/since":
                    return self.send(200, guard.review_older(int(body.get("last") or 10)))
                if path == "/api/money":
                    return self.send(200, guard.set_money(body))
                if path == "/api/video/attach":
                    return self.send(200, guard.attach_local_video(str(body["position_id"]), str(body["path"])))
                if path == "/api/video/remove":
                    return self.send(200, guard.remove_video(str(body["position_id"])))
                if path == "/api/video/copy":
                    return self.send(200, guard.copy_video(str(body["position_id"])))
                if path == "/api/video/reveal":
                    return self.send(200, guard.reveal_video(str(body["position_id"])))
                return self.send(404, {"ok": False, "error": "not found"})
            except (KeyError, ValueError, TypeError, OSError) as e:
                return self.send(400, {"ok": False, "error": str(e) if isinstance(e, ValueError) else f"bad request: {e}"})

    return Handler


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(guard, port):
    srv = Server(("127.0.0.1", port), make_handler(guard))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------------------------------------
def check(cfg):
    api = Api(cfg.key, cfg.base)
    print(f"Environment: {cfg.environment} ({cfg.base})")
    accts = api.accounts()
    print(f"{len(accts)} account(s) visible to this key")
    for a in accts:
        v = assess(api.account(a["id"]) if a.get("status") == "active" else a, cfg)
        req = v["requirements"]
        print(f"  - {v['name']} [{v['stage']}, {v['status']}] start ${v['starting_balance']:,.0f}"
              f" | daily loss {req.get('daily_loss_pct')}%  max DD {req.get('max_drawdown_pct')}%"
              f"  target {req.get('profit_target_pct')}%")
        if v["equity"] is not None:
            print(f"    equity ${v['equity']:,.2f}  daily room ${v['daily']['room'] or 0:,.2f}"
                  f"  drawdown room ${v['drawdown']['room'] or 0:,.2f}  level: {v['level']}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    cfg = Config(load_env())
    if not cfg.key.startswith(("fp_live_", "fp_test_")):
        sys.exit("No API key. Copy .env.example to .env and paste your MyFundedPerps key after MFP_API_KEY=\n"
                 "(create one at https://myfundedperpetuals.com/settings?section=api-keys; Read Only is enough).")
    if "--check" in sys.argv:
        try:
            check(cfg)
        except ApiError as e:
            sys.exit(f"API error: {e}")
        return
    guard = Guard(cfg)
    try:
        guard.refresh_accounts()
    except ApiError as e:
        sys.exit(f"Could not reach MyFundedPerps: {e}")
    try:
        guard.start_feed()
    except Exception as ex:   # the screener and replays need it; the risk guard does not
        guard.note_error(f"market feed: {ex}")
    serve(guard, cfg.port)
    url = f"http://127.0.0.1:{cfg.port}/"
    print(f"Perpetraders Guard {VERSION} ({cfg.environment}) - dashboard at {url}")
    print(f"Hard stop: {'ON at ' + str(int(cfg.flatten_at * 100)) + '% of the daily allowance' if cfg.flatten else 'off'}"
          f" | Discord alerts: {'on' if cfg.webhook else 'off'} | Ctrl+C to quit")
    if cfg.open_browser:
        webbrowser.open(url)
    try:
        guard.run()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
