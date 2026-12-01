#!/usr/bin/env python3
"""A fake MyFundedPerps API, shaped like the published OpenAPI schemas, for testing and demos.

    python mock_mfp.py [port] [--drift]    serve on 127.0.0.1:port (default 8799)

--drift makes equity wander and slide toward the daily floor so the dashboard can be seen
going through caution -> danger. Point the Guard at it with:
    MFP_API_KEY=fp_test_demo  MFP_API_BASE=http://127.0.0.1:8799
Control endpoint for tests: POST /_mock/set {"account": id, "unrealized": -1234.5, ...}
"""
import http.server
import json
import math
import socketserver
import sys
import threading
import time
import urllib.parse

KEY = "fp_test_demo"
NOW = lambda: int(time.time() * 1000)


class MockState:
    def __init__(self):
        self.lock = threading.Lock()
        t0 = NOW()
        self.accounts = {
            "acc_eval1": {"id": "acc_eval1", "account_number": "100231", "name": "50K Challenge",
                          "display_name": "50K Challenge", "stage": "evaluation", "status": "active",
                          "starting_balance": 50000.0, "balance": 50850.0, "created_at": t0 - 86400000 * 6,
                          "_day_start": 50850.0, "_unrealized": 120.0,
                          "_req": {"daily_loss_pct": 4, "max_drawdown_pct": 8, "profit_target_pct": 8,
                                   "consistency_pct": None, "minimum_trading_days": 3}},
            "acc_fund1": {"id": "acc_fund1", "account_number": "100198", "name": "25K Funded",
                          "display_name": "25K Funded", "stage": "funded", "status": "active",
                          "starting_balance": 25000.0, "balance": 25410.0, "created_at": t0 - 86400000 * 30,
                          "_day_start": 25410.0, "_unrealized": 0.0,
                          "_req": {"daily_loss_pct": 3, "max_drawdown_pct": 6, "profit_target_pct": None,
                                   "consistency_pct": 30, "minimum_trading_days": None}},
            "acc_old": {"id": "acc_old", "account_number": "100017", "name": "10K Challenge",
                        "display_name": "10K Challenge", "stage": "evaluation", "status": "failed",
                        "starting_balance": 10000.0, "balance": 9480.0, "created_at": t0 - 86400000 * 60,
                        "_day_start": 9480.0, "_unrealized": 0.0,
                        "_req": {"daily_loss_pct": 4, "max_drawdown_pct": 8, "profit_target_pct": 8,
                                 "consistency_pct": None, "minimum_trading_days": 3}},
        }
        self.open_positions = {
            "acc_eval1": [self.position("pos_1", "acc_eval1", "binance|BTCUSDT", "BTC", "BTCUSDT", "long", 0.05, 96250.0, 5, t0 - 600000)],
            "acc_fund1": [], "acc_old": [],
        }
        self.closed_positions = {"acc_eval1": self.history("acc_eval1", t0), "acc_fund1": self.history("acc_fund1", t0, 6), "acc_old": []}
        self.markets = [
            {"market_id": "binance|BTCUSDT", "provider": "binance", "symbol": "BTC", "coin": "BTCUSDT", "size_decimals": 3,
             "max_leverage": 50, "tick_size": 0.1, "size_step": 0.001, "min_size": 0.001, "min_notional": 10,
             "contract_size": 1, "default_venue": True, "trading_enabled": True, "_mid": 96400.0},
            {"market_id": "binance|ETHUSDT", "provider": "binance", "symbol": "ETH", "coin": "ETHUSDT", "size_decimals": 3,
             "max_leverage": 50, "tick_size": 0.01, "size_step": 0.001, "min_size": 0.001, "min_notional": 10,
             "contract_size": 1, "default_venue": True, "trading_enabled": True, "_mid": 3420.0},
            {"market_id": "hyperliquid|SOL", "provider": "hyperliquid", "symbol": "SOL", "coin": "SOL", "size_decimals": 2,
             "max_leverage": 20, "tick_size": 0.001, "size_step": 0.01, "min_size": 0.01, "min_notional": 10,
             "contract_size": 1, "default_venue": True, "trading_enabled": True, "_mid": 182.5},
        ]
        self.calls = []                 # (method, path, idempotency key)
        self.close_all_202 = 1          # first N close-all calls per key return 202
        self.close_all_seen = {}
        self.fail_next = []             # list of (status, retry_after) to return before serving

    @staticmethod
    def position(pid, aid, mid, sym, coin, side, size, entry, lev, opened):
        return {"id": pid, "account_id": aid, "market_id": mid, "provider": mid.split("|")[0], "symbol": sym,
                "coin": coin, "side": side, "size": size, "entry_price": entry, "leverage": lev,
                "margin_mode": "cross", "liquidation_price": round(entry * (1 - 0.9 / lev), 1) if side == "long" else round(entry * (1 + 0.9 / lev), 1),
                "isolated_margin_extra": 0, "status": "open", "opened_at": opened, "size_decimals": 3}

    def history(self, aid, t0, n=14):
        out, seed = [], 7 if aid == "acc_eval1" else 3
        for i in range(n):
            seed = (seed * 1103515245 + 12345) % 2 ** 31
            win = seed % 100 < 52
            closed = t0 - (i * 5400000) - (seed % 3600000)
            opened = closed - (60000 + seed % 2400000)
            size = round(0.02 + (seed % 9) / 100, 3)
            entry = 95000 + seed % 3000
            side = "long" if seed % 2 else "short"
            move = entry * (0.002 + (seed % 70) / 10000) * (1 if win else -0.8)   # 0.2%-0.9% favourable, a bit less adverse
            pnl = round(move * size, 2)
            exit_ = entry + move if side == "long" else entry - move
            out.append({**self.position(f"cpos_{aid}_{i}", aid, "binance|BTCUSDT", "BTC", "BTCUSDT", side, size, entry, 5, opened),
                        "status": "closed", "closed_at": closed, "exit_price": round(exit_, 1), "realized_pnl": pnl,
                        "realized_margin_basis": round(entry * size / 5, 2), "fees": round(entry * size * 0.0008, 2),
                        "funding": round(-0.4 * size * 10, 2), "close_reason": "take_profit" if win else "stop_loss"})
        return out

    def account_out(self, a, with_risk):
        out = {k: v for k, v in a.items() if not k.startswith("_")}
        if not with_risk:
            return out
        sb, req = a["starting_balance"], a["_req"]
        equity = round(a["balance"] + a["_unrealized"], 2)
        dlf = round(a["_day_start"] - sb * req["daily_loss_pct"] / 100, 2) if req["daily_loss_pct"] else None
        ddf = round(sb - sb * req["max_drawdown_pct"] / 100, 2) if req["max_drawdown_pct"] else None
        tgt = sb * req["profit_target_pct"] / 100 if req["profit_target_pct"] else None
        out["risk"] = {
            "observed_at": NOW(), "marks_complete": True, "missing_markets": [], "equity": equity,
            "unrealized_pnl": a["_unrealized"], "margin_used": 962.5 if self.open_positions[a["id"]] else 0,
            "available_balance": max(0, a["balance"] - (962.5 if self.open_positions[a["id"]] else 0)),
            "gross_exposure": round(sum(p["size"] * p["entry_price"] for p in self.open_positions[a["id"]]), 2),
            "daily_loss_floor": dlf, "max_drawdown_floor": ddf,
            "daily_loss_room": round(equity - dlf, 2) if dlf is not None else None,
            "max_drawdown_room": round(equity - ddf, 2) if ddf is not None else None,
            "remaining_profit": round(max(0, sb + tgt - a["balance"]), 2) if tgt else None,
            "remaining_profit_equity": round(max(0, sb + tgt - equity), 2) if tgt else None,
            "requirements": dict(req),
        }
        return out

    def policy(self, aid):
        a = self.accounts[aid]
        return {"account_id": aid, "observed_at": NOW(), "advisory": True, "status": a["status"], "stage": a["stage"],
                "manual_trading_blocked": False, "opening_exposure_restricted": False, "payout_pending": False,
                "copy_follower_locked": False, "copy_scope_blocked": False, "fee_exempt": False, "restriction": None,
                "copy_stop": None, "competition": None, "trading_halt": {"platform": False, "categories": []},
                "limits": {"trades_per_minute": 30, "trades_per_hour": 600, "trades_per_day": 2000, "order_cooldown_ms": 0,
                           "max_open_positions": 10, "max_position_value_usd": a["starting_balance"] * 5,
                           "min_order_notional_usd": 10, "execution_delay_min_ms": 0, "execution_delay_max_ms": 0,
                           "max_book_staleness_ms": 5000, "maintenance_margin_ratio_bps": 50, "liquidation_fee_bps": 50,
                           "max_resting_orders": 50, "risk_touch_window_ms": 1000},
                "unlimited_trade_count_threshold": 0, "slippage_tolerance_bps": {"min": 1, "max": 250, "market_order_maximum_by_provider": {}},
                "account_rules": [], "maximum_total_notional_usd": None}

    def quote(self, m, side, size):
        mid = m["_mid"]
        spread = mid * 0.00005
        bid, ask = round(mid - spread, 2), round(mid + spread, 2)
        impact = mid * 0.00002 * size
        fill = round((ask + impact) if side == "buy" else (bid - impact), 2)
        return {"status": "ok", "market_id": m["market_id"], "provider": m["provider"], "symbol": m["symbol"],
                "coin": m["coin"], "bid": bid, "ask": ask, "mid": mid, "time": NOW(), "fillable": True,
                "requested_side": side, "requested_size": size, "reference_price": mid, "reference_kind": "book_mid",
                "reference_time": NOW(), "estimated_fill_price": fill, "worst_price": fill,
                "estimated_notional": round(fill * size, 2), "estimated_fee": round(fill * size * 0.0004, 4),
                "fee_bps": 4, "levels_consumed": 1, "depth": "standard"}


S = MockState()


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def err(self, code, ecode, msg, headers=None):
        self.send(code, {"error": {"code": ecode, "message": msg, "request_id": "00000000-0000-4000-8000-000000000000"}}, headers)

    def route(self, method):
        url = urllib.parse.urlparse(self.path)
        path = url.path
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        if path.startswith("/_mock/"):
            with S.lock:
                if path == "/_mock/set" and body:
                    a = S.accounts[body["account"]]
                    if "unrealized" in body:
                        a["_unrealized"] = body["unrealized"]
                    if "balance" in body:
                        a["balance"] = body["balance"]
                    if "close_positions" in body:
                        S.open_positions[body["account"]] = []
                if path == "/_mock/fail" and body:
                    S.fail_next += [tuple(x) for x in body["responses"]]
                if path == "/_mock/calls":
                    return self.send(200, S.calls)
                if path == "/_mock/add_closed" and body:
                    S.closed_positions[body["account"]].insert(0, body["position"])
            return self.send(200, {"ok": True})
        idem = self.headers.get("Idempotency-Key")
        S.calls.append((method, self.path, idem))
        if S.fail_next:
            code, ra = S.fail_next.pop(0)
            return self.err(code, "rate_limited" if code == 429 else "unavailable", "try later", {"Retry-After": str(ra)})
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self.err(401, "unauthorized", "Missing or invalid API key.")
        parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
        with S.lock:
            if parts[:2] == ["v1", "accounts"]:
                if len(parts) == 2:
                    return self.send(200, {"data": [S.account_out(a, False) for a in S.accounts.values()]})
                aid = parts[2]
                if aid not in S.accounts:
                    return self.err(404, "account_not_found", "No such account.")
                if len(parts) == 3:
                    return self.send(200, {"data": S.account_out(S.accounts[aid], True)})
                if parts[3] == "trading-policy":
                    return self.send(200, {"data": S.policy(aid)})
                if parts[3] == "close-all-positions" and method == "POST":
                    if not idem:
                        return self.err(400, "invalid_idempotency_key", "Idempotency-Key header is required.")
                    seen = S.close_all_seen.get(idem, 0)
                    S.close_all_seen[idem] = seen + 1
                    n = len(S.open_positions[aid])
                    op = {"id": "op_" + idem[-8:], "operation": "close_all_positions", "account_id": aid,
                          "total_count": n, "succeeded_count": 0, "failed_count": 0, "results": [], "created_at": NOW()}
                    if seen < S.close_all_202:
                        return self.send(202, {"data": {**op, "status": "running", "completed_at": None}}, {"Retry-After": "1"})
                    results = [{"position_id": p["id"], "status": "submitted", "order": None, "failure_code": None, "rule_id": None}
                               for p in S.open_positions[aid]]
                    S.open_positions[aid] = []
                    return self.send(201 if seen == S.close_all_202 else 200,
                                     {"data": {**op, "status": "completed", "succeeded_count": len(results), "results": results,
                                               "total_count": len(results), "completed_at": NOW()}})
            if parts[:2] == ["v1", "positions"]:
                aid = qs.get("account_id")
                if aid not in S.accounts:
                    return self.err(400, "invalid_request", "account_id is required.")
                if qs.get("status", "open") == "open":
                    return self.send(200, {"data": S.open_positions[aid]})
                limit, start = int(qs.get("limit", 50)), int(qs.get("cursor") or 0)
                rows = S.closed_positions[aid][start:start + limit]
                more = start + limit < len(S.closed_positions[aid])
                out = {"data": rows, "has_more": more}
                if more:
                    out["next_cursor"] = str(start + limit)
                return self.send(200, out)
            if parts[:2] == ["v1", "markets"]:
                pub = lambda m: {k: v for k, v in m.items() if not k.startswith("_")}
                if len(parts) == 2:
                    return self.send(200, {"data": [pub(m) for m in S.markets]})
                m = next((m for m in S.markets if m["market_id"] == parts[2]), None)
                if not m:
                    return self.err(404, "market_not_found", "Unknown market.")
                if len(parts) == 3:
                    return self.send(200, {"data": pub(m)})
                if parts[3] == "quote":
                    return self.send(200, {"data": S.quote(m, qs["side"], float(qs["size"]))})
        return self.err(404, "not_found", "No route.")

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(port=8799):
    srv = Server(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def drift():
    """Demo mode: equity wobbles and slides toward the daily floor, then recovers."""
    t0 = time.time()
    while True:
        t = time.time() - t0
        with S.lock:
            a = S.accounts["acc_eval1"]
            allow = a["starting_balance"] * a["_req"]["daily_loss_pct"] / 100
            phase = (t % 240) / 240                 # 4-minute cycle
            slide = -allow * 0.95 * math.sin(phase * math.pi)
            a["_unrealized"] = round(120 + slide + 60 * math.sin(t / 3), 2)
            for m in S.markets:
                m["_mid"] = round(m["_mid"] * (1 + 0.0003 * math.sin(t / 5)), 2)
        time.sleep(1)


if __name__ == "__main__":
    port = int(next((a for a in sys.argv[1:] if a.isdigit()), 8799))
    start(port)
    print(f"Mock MyFundedPerps API on http://127.0.0.1:{port} (key {KEY})", flush=True)
    if "--drift" in sys.argv:
        drift()
    else:
        threading.Event().wait()
