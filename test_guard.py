"""Tests for guard.py against the mock API.   python -m unittest test_guard -v"""
import json
import os
import shutil
import tempfile
import unittest
import urllib.request

import guard
import mock_mfp

PORT = 18799
BASE = f"http://127.0.0.1:{PORT}"


def mock_post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req).read())


def cfg(tmp, **env):
    e = {"MFP_API_KEY": mock_mfp.KEY, "MFP_API_BASE": BASE, "GUARD_DATA_DIR": tmp, "GUARD_POLL_SECONDS": "0"}
    e.update(env)
    return guard.Config(e)


SRV = None


def setUpModule():
    global SRV
    SRV = mock_mfp.start(PORT)


def tearDownModule():
    SRV.shutdown()
    SRV.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        mock_mfp.S = mock_mfp.MockState()
        mock_mfp.H.__init__.__globals__["S"] = mock_mfp.S
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def guard(self, **env):
        c = cfg(self.tmp, **env)
        return guard.Guard(c, api=guard.Api(c.key, c.base, sleep=lambda s: None))


class TestAssess(unittest.TestCase):
    def acct(self, room, dd_room=4000, status="active"):
        return {"id": "a", "display_name": "A", "starting_balance": 50000, "status": status,
                "risk": {"equity": 50000, "daily_loss_room": room, "max_drawdown_room": dd_room,
                         "requirements": {"daily_loss_pct": 4, "max_drawdown_pct": 8, "profit_target_pct": 8},
                         "remaining_profit": 1000}}

    def test_levels(self):
        c = guard.Config({})
        # allowance = 2000
        self.assertEqual(guard.assess(self.acct(1500), c)["daily"]["level"], "ok")        # 75%
        self.assertEqual(guard.assess(self.acct(999), c)["daily"]["level"], "caution")    # 49.95%
        self.assertEqual(guard.assess(self.acct(400), c)["daily"]["level"], "danger")     # 20%
        self.assertEqual(guard.assess(self.acct(0), c)["daily"]["level"], "breached")
        self.assertEqual(guard.assess(self.acct(-50), c)["daily"]["level"], "breached")
        self.assertEqual(guard.assess(self.acct(None), c)["daily"]["level"], "unknown")

    def test_overall_is_worst(self):
        c = guard.Config({})
        v = guard.assess(self.acct(1800, dd_room=500), c)    # daily ok, drawdown 500/4000 = danger
        self.assertEqual(v["level"], "danger")
        self.assertAlmostEqual(v["target"]["progress"], 1 - 1000 / 4000)

    def test_stop_cost_and_sizing(self):
        # long 0.1 @ 100,000, stop 99,000, 4 bps each side: 100 + 4 + 3.96
        self.assertAlmostEqual(guard.stop_cost("buy", 100000, 99000, 0.1, 4), 107.96, places=6)
        self.assertIsNone(guard.stop_cost("buy", 100000, 101000, 0.1, 4))       # stop on wrong side
        self.assertAlmostEqual(guard.stop_cost("sell", 100000, 101000, 0.1, 4), 100 + 4 + 4.04, places=6)
        self.assertEqual(guard.floor_to_step(0.12999, 0.001), 0.129)
        self.assertEqual(guard.floor_to_step(3.999999999, 0.01), 3.99)


class TestGuard(Base):
    def test_tick_reads_all_accounts(self):
        g = self.guard()
        g.tick()
        s = g.state()
        self.assertEqual(len(s["accounts"]), 3)
        ev = next(a for a in s["accounts"] if a["id"] == "acc_eval1")
        # day start 50,850 - 2,000 allowance = floor 48,850; equity 50,970 -> room 2,120 (capped at 100%)
        self.assertEqual(ev["daily"]["floor"], 48850)
        self.assertEqual(ev["daily"]["room"], 2120)
        self.assertEqual(ev["level"], "ok")
        self.assertEqual(ev["open_positions"], 1)
        failed = next(a for a in s["accounts"] if a["id"] == "acc_old")
        self.assertEqual(failed["level"], "breached")
        self.assertNotIn(mock_mfp.KEY, json.dumps(s))     # the key never goes to the page

    def test_alerts_fire_once_per_level_change(self):
        g = self.guard()
        g.tick()
        self.assertEqual([e for e in g.events if e["account_id"] == "acc_eval1"], [])
        mock_post("/_mock/set", {"account": "acc_eval1", "unrealized": -1300})   # room 700 = 35% -> caution
        g.tick(); g.tick()
        kinds = [e["kind"] for e in g.events if e["account_id"] == "acc_eval1"]
        self.assertEqual(kinds, ["caution"])
        mock_post("/_mock/set", {"account": "acc_eval1", "unrealized": -1700})   # room 300 = 15% -> danger
        g.tick()
        self.assertEqual(g.events[0]["kind"], "danger")
        self.assertIn("$300.00 left before the daily loss limit", g.events[0]["text"])
        mock_post("/_mock/set", {"account": "acc_eval1", "unrealized": 0})       # back to ok
        g.tick()
        self.assertEqual(g.events[0]["kind"], "recovered")

    def test_no_flatten_when_off(self):
        g = self.guard()
        mock_post("/_mock/set", {"account": "acc_eval1", "unrealized": -2050})   # breached
        g.tick()
        calls = mock_post("/_mock/calls", {})
        self.assertFalse(any("close-all" in c[1] for c in calls))

    def test_flatten_once_with_same_key_through_202(self):
        g = self.guard(GUARD_FLATTEN="on", GUARD_FLATTEN_AT_PCT="10")
        mock_post("/_mock/set", {"account": "acc_eval1", "unrealized": -1700})   # 15%: above the 10% line
        g.tick()
        self.assertFalse(any("close-all" in c[1] for c in mock_post("/_mock/calls", {})))
        mock_post("/_mock/set", {"account": "acc_eval1", "unrealized": -1850})   # 7.5%: fire
        g.tick()
        g.tick()
        close = [c for c in mock_post("/_mock/calls", {}) if "close-all" in c[1]]
        self.assertEqual(len(close), 2)                       # 202 then 201
        self.assertEqual(close[0][2], close[1][2])            # same Idempotency-Key on the retry
        self.assertTrue(close[0][2].startswith("guard-flatten-acc_eval1-"))
        self.assertTrue(any("1 closed" in e["text"] for e in g.events))
        self.assertEqual(g.state()["accounts"][0]["open_positions"] if g.state()["accounts"][0]["id"] == "acc_eval1"
                         else next(a for a in g.state()["accounts"] if a["id"] == "acc_eval1")["open_positions"], 0)

    def test_retry_after_429(self):
        g = self.guard()
        slept = []
        g.api.sleep = slept.append
        mock_post("/_mock/fail", {"responses": [[429, 3], [503, 2]]})
        accts = g.api.accounts()
        self.assertEqual(len(accts), 3)
        self.assertEqual(slept, [3.0, 2.0])

    def test_bad_key(self):
        g = guard.Api("fp_test_wrong", BASE, sleep=lambda s: None)
        with self.assertRaises(guard.ApiError) as cm:
            g.accounts()
        self.assertEqual(cm.exception.status, 401)


class TestPretrade(Base):
    def test_cost_and_max_size(self):
        g = self.guard()
        g.tick()
        r = g.pretrade("acc_eval1", market_id="binance|BTCUSDT", side="buy", size=0.05, stop=95400, risk_pct=20)
        self.assertTrue(r["ok"], r)
        q = mock_mfp.S.quote(mock_mfp.S.markets[0], "buy", 0.05)
        expect = (q["estimated_fill_price"] - 95400) * 0.05 + q["estimated_fee"] + 95400 * 0.05 * 4 / 1e4
        self.assertAlmostEqual(r["loss_at_stop"], round(expect, 2), places=2)
        self.assertAlmostEqual(r["pct_of_daily_room"], expect / 2120 * 100, places=1)
        # max size: 20% of 2,120 = 424 budget
        per = (q["estimated_fill_price"] - 95400) + (q["estimated_fill_price"] + 95400) * 4 / 1e4
        self.assertAlmostEqual(r["max_size"], guard.floor_to_step(424 / per, 0.001))
        self.assertLessEqual(guard.stop_cost("buy", q["estimated_fill_price"], 95400, r["max_size"], 4), 424)

    def test_wrong_side_stop(self):
        g = self.guard()
        g.tick()
        r = g.pretrade("acc_eval1", market_id="binance|BTCUSDT", side="buy", size=0.05, stop=99000)
        self.assertFalse(r["ok"])
        self.assertIn("below", r["error"])

    def test_breaking_warning(self):
        g = self.guard()
        g.tick()
        r = g.pretrade("acc_eval1", market_id="binance|BTCUSDT", side="sell", size=1, stop=99000)
        self.assertTrue(any("daily loss limit" in w for w in r["warnings"]))


class TestJournal(Base):
    def test_import_dedupe_and_persist(self):
        g = self.guard()
        g.refresh_accounts()
        new = g.journal_tick()
        self.assertEqual(len(new), 20)          # 14 + 6 in the mock
        self.assertEqual(g.journal_tick(), [])  # nothing twice
        g2 = self.guard()                       # reload from disk
        self.assertEqual(len(g2.journal.records), 20)
        r = g.journal.records["cpos_acc_eval1_0"]
        p = mock_mfp.S.closed_positions["acc_eval1"][0]
        self.assertAlmostEqual(r["net_pnl"], round(p["realized_pnl"] - p["fees"], 2))
        st = guard.stats(list(g.journal.records.values()))
        self.assertEqual(st["trades"], 20)
        self.assertEqual(st["wins"] + st["losses"], 20)

    def test_pagination(self):
        g = self.guard()
        g.refresh_accounts()
        rows = g.api.closed_positions("acc_eval1")
        self.assertEqual(len(rows), 14)
        mock_mfp.S.closed_positions["acc_eval1"] *= 10      # 140 rows -> 2 pages of 100
        self.assertEqual(len(g.api.closed_positions("acc_eval1")), 140)

    def test_export_to_trade_journal(self):
        src = os.path.join(os.path.dirname(guard.HERE), "trade-journal", "journal.py")
        if not os.path.exists(src):
            self.skipTest("trade-journal not next to mfp-guard")
        jdir = os.path.join(self.tmp, "tj")
        os.makedirs(jdir)
        shutil.copy(src, jdir)
        g = self.guard(GUARD_TRADE_JOURNAL_DIR=jdir)
        g.refresh_accounts()
        g.journal_tick()
        g.journal_tick()
        with open(os.path.join(jdir, "trades.js"), encoding="utf-8") as f:
            txt = f.read()
        trades = json.loads(txt[txt.find("["):txt.rfind("]") + 1])
        self.assertEqual(len(trades), 20)
        t = next(t for t in trades if t["mfpPositionId"] == "cpos_acc_eval1_0")
        self.assertEqual(t["instrument"], "BTC")
        self.assertEqual(t["status"], "closed")
        self.assertIn(t["outcome"], ("win", "loss", "breakeven"))


class TestServer(Base):
    def test_routes_and_host_check(self):
        g = self.guard()
        g.tick()
        srv = guard.serve(g, 18798)
        try:
            s = json.loads(urllib.request.urlopen("http://127.0.0.1:18798/api/state").read())
            self.assertEqual(len(s["accounts"]), 3)
            page = urllib.request.urlopen("http://127.0.0.1:18798/").read().decode()
            self.assertIn("Perpetraders", page)
            r = json.loads(urllib.request.urlopen("http://127.0.0.1:18798/api/pretrade?account_id=acc_eval1"
                                                  "&market_id=binance%7CBTCUSDT&side=buy&size=0.01&stop=95000").read())
            self.assertTrue(r["ok"])
            req = urllib.request.Request("http://127.0.0.1:18798/api/state", headers={"Host": "evil.example"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()


class TestReviews(Base):
    def test_clean_review_types(self):
        r = guard.clean_review({"setup": "VWAP", "planned": "yes", "followedPlan": False, "preEmotions": ["Calm", ""],
                                "confidence": "42", "grade": "b", "bogus": 1, "lessons": ""})
        self.assertEqual(r, {"setup": "VWAP", "planned": True, "followedPlan": False, "preEmotions": ["Calm"],
                             "confidence": 10, "grade": "B"})
        self.assertNotIn("grade", guard.clean_review({"grade": "Z"}))

    def test_pending_save_skip_and_insights(self):
        g = self.guard()
        g.book.data["review_since"] = 0
        g.refresh_accounts()
        g.journal_tick()
        pend = g.pending_reviews(g.journal.ordered())
        self.assertEqual(pend["count"], 20)
        ids = [r["position_id"] for r in g.journal.ordered()]
        for i, pid in enumerate(ids[:6]):
            g.save_review(pid, {"followedPlan": i % 2 == 0, "preEmotions": ["Calm" if i % 2 == 0 else "FOMO"],
                                "mistakes": ["None"] if i % 2 == 0 else ["Chased the entry"]})
        g.skip_review(ids[6])
        self.assertEqual(g.pending_reviews(g.journal.ordered())["count"], 13)
        ins = guard.insights(g.journal.ordered())
        self.assertEqual(ins["reviewed"], 6)
        self.assertEqual(ins["plan"]["Yes"]["trades"], 3)
        self.assertNotIn("None", ins["mistakes"])
        self.assertTrue(ins["lines"])
        self.assertEqual(len(self.guard().journal.ordered()[0].get("review") or {}) > 0, True)   # persisted

    def test_review_last_n(self):
        g = self.guard()
        g.book.data["review_since"] = 10 ** 15          # nothing queued
        g.refresh_accounts()
        g.journal_tick()
        self.assertEqual(g.pending_reviews(g.journal.ordered())["count"], 0)
        g.review_older(5)
        self.assertGreaterEqual(g.pending_reviews(g.journal.ordered())["count"], 5)

    def test_finished_accounts_fetched_once(self):
        g = self.guard()
        g.refresh_accounts()
        for a in g.raw_accounts.values():
            a["status"] = "failed"
        g.journal_tick()
        calls = []
        orig = g.api.closed_positions
        g.api.closed_positions = lambda aid, **k: calls.append(aid) or orig(aid)
        g.journal_tick()
        self.assertEqual(calls, [])


class TestMoney(unittest.TestCase):
    def acct(self, name, stage="evaluation", status="failed", bal=None, start=None, aid=None):
        p = guard.parse_program(name)
        start = start or (p[1] if p else 1000)
        return {"id": aid or name, "display_name": name, "stage": stage, "status": status,
                "starting_balance": start, "balance": start if bal is None else bal, "created_at": 1}

    def test_parse_program(self):
        self.assertEqual(guard.parse_program("Elite 3% DLL 5K Challenge"), ("Elite 3% DLL", 5000))
        self.assertEqual(guard.parse_program("Select 2.5K Challenge"), ("Select", 2500))
        self.assertIsNone(guard.parse_program("Something"))

    def test_summary(self):
        accts = [self.acct("Elite 3% DLL 5K Challenge"), self.acct("Elite 3% DLL 5K Challenge"),
                 self.acct("Select 1K Challenge", status="passed"), self.acct("Select 10K Challenge"),
                 self.acct("Funded 1K", stage="funded", start=1000, bal=900, aid="f1")]
        recs = [{"account_id": "f1", "net_pnl": 150.0}]
        m = guard.money_summary(accts, recs, {})
        g = {x["key"]: x for x in m["groups"]}
        self.assertEqual(g["Elite 3% DLL|5000"]["subtotal"], 98)
        self.assertEqual(g["Select|1000"]["each"], 0)
        self.assertIsNone(g["Select|10000"]["each"])
        self.assertEqual(m["unknown_accounts"], 1)
        self.assertEqual(m["purchased"], 3)                 # funded + prize-only accounts aren't purchases
        self.assertEqual(m["possible_payouts"][0]["withdrawn_estimate"], 250)
        m2 = guard.money_summary(accts, recs, {"discount_pct": 50, "prices": {"Select|10000": 80},
                                               "payouts": [{"id": "x", "amount": 300, "account_id": "f1"}]})
        self.assertEqual(m2["spent"], 49 + 80)
        self.assertEqual(m2["paid_out"], 300)
        self.assertEqual(m2["net"], 300 - 129)
        self.assertEqual(m2["possible_payouts"], [])        # already logged for that account


class TestPostSecurity(Base):
    def test_post_needs_same_origin(self):
        g = self.guard()
        g.tick()
        srv = guard.serve(g, 18797)
        url = "http://127.0.0.1:18797/api/money"
        body = json.dumps({"discount_pct": 20}).encode()
        try:
            for hdrs in ({"Content-Type": "application/json"},
                         {"Content-Type": "application/json", "Origin": "https://evil.example"},
                         {"Content-Type": "text/plain", "Origin": "http://127.0.0.1:18797"}):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(urllib.request.Request(url, data=body, headers=hdrs))
                self.assertEqual(cm.exception.code, 403)
            ok = urllib.request.urlopen(urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/json", "Origin": "http://127.0.0.1:18797"}))
            self.assertEqual(json.loads(ok.read())["ok"], True)
            self.assertEqual(g.book.get("discount_pct"), 20)
        finally:
            srv.shutdown()
            srv.server_close()


class TestVideos(Base):
    def test_store_upload_range_and_attach_local(self):
        g = self.guard()
        g.refresh_accounts()
        g.journal_tick()
        pid = "cpos_acc_eval1_0"
        srv = guard.serve(g, 18796)
        base = "http://127.0.0.1:18796"
        same = {"Origin": base}
        clip = bytes(range(256)) * 40
        try:
            # upload needs same origin + a video content type, and a known trade
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(f"{base}/api/video/upload?position_id={pid}&name=a.mp4",
                                                              data=clip, headers={"Content-Type": "video/mp4"}))
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(f"{base}/api/video/upload?position_id=nope&name=a.mp4",
                                                              data=clip, headers=dict(same, **{"Content-Type": "video/mp4"})))
            self.assertEqual(cm.exception.code, 400)
            r = urllib.request.urlopen(urllib.request.Request(
                f"{base}/api/video/upload?position_id={pid}&name=losing%20trade%20replay%20BTC.mp4",
                data=clip, headers=dict(same, **{"Content-Type": "video/mp4"})))
            info = json.loads(r.read())
            self.assertEqual(info["size"], len(clip))
            self.assertEqual(info["name"], "losing trade replay BTC.mp4")
            # full and ranged playback
            full = urllib.request.urlopen(f"{base}/api/video?position_id={pid}")
            self.assertEqual(full.headers["Content-Type"], "video/mp4")
            self.assertEqual(full.read(), clip)
            part = urllib.request.urlopen(urllib.request.Request(f"{base}/api/video?position_id={pid}",
                                                                 headers={"Range": "bytes=100-199"}))
            self.assertEqual(part.status, 206)
            self.assertEqual(part.read(), clip[100:200])
            self.assertEqual(part.headers["Content-Range"], f"bytes 100-199/{len(clip)}")
            # marked in the journal and remembered after a restart
            self.assertTrue(next(i for i in g.journal_query()["items"] if i["position_id"] == pid)["video"])
            self.assertIn(pid, self.guard().videos.all())
            # attach from a local folder only works for files the scan lists
            folder = os.path.join(self.tmp, "Downloads")
            os.makedirs(folder)
            src = os.path.join(folder, "win.mp4")
            with open(src, "wb") as f:
                f.write(b"x" * 500)
            found = guard.find_local_videos([folder])
            self.assertEqual([v["name"] for v in found], ["win.mp4"])
            orig = guard.find_local_videos
            guard.find_local_videos = lambda *a, **k: orig([folder])
            try:
                with self.assertRaises(ValueError):
                    g.attach_local_video(pid, os.path.join(self.tmp, "journal.json"))
                v = g.attach_local_video(pid, src)
                self.assertEqual((v["name"], v["size"]), ("win.mp4", 500))
            finally:
                guard.find_local_videos = orig
            self.assertEqual(len(os.listdir(os.path.join(self.tmp, "videos"))), 2)   # clip replaced + index
            with self.assertRaises(ValueError):
                g.videos.ext_for("notes.txt")
            g.remove_video(pid)
            self.assertIsNone(g.videos.path(pid))
            self.assertTrue(os.path.exists(src))      # the original download is never touched
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
