from contextlib import closing
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import watch as w
from main import Bot

# Fixtures only. Real provider traffic is forbidden by the test harness.
IP = "8.8.8.8"
START = 1800000000
GOOD = {k: (1, 23.5) for k in w.REGIONS}
BAD = {**GOOD, "RU": (0, None)}


def item(country, count=3, status="finished"):
    return {
        "probe": {"country": country},
        "result": {
            "status": status,
            "stats": {"total": 3, "rcv": count, "avg": 19.2 if count else None},
        },
    }


class TestMonitor(unittest.TestCase):
    def setUp(self):
        guard = patch("watch.urlopen", side_effect=AssertionError("network disabled"))
        guard.start()
        self.addCleanup(guard.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.db = w.connect(self.path)
        self.addCleanup(self.db.close)
        self.sid = w.add(self.db, "Test", IP, 443)
        self.tg = Mock(return_value={"message_id": 25})
        self.bot = Bot(self.db, self.tg, 55)

    def test_summary_reads_all_regions_once(self):
        w.record(self.db, self.sid, START, GOOD)
        w.record(self.db, self.sid, START + 300, BAD)
        queries = []
        self.db.set_trace_callback(queries.append)
        result = w.summary(self.db, self.sid, START)
        self.db.set_trace_callback(None)
        self.assertIn("50.0%", result)
        self.assertEqual(len(queries), 1)
        self.assertEqual(w.summary(self.db, self.sid, START + 301).count("нет данных"), len(w.REGIONS))

    def alerts(self):
        return [r[0] for r in self.db.execute("SELECT body FROM outbox ORDER BY id")]

    def record(self, *samples):
        for i, sample in enumerate(samples):
            w.record(self.db, self.sid, START + i * 300, sample)

    def test_request_and_polling(self):
        fetch = Mock(
            side_effect=[
                {"id": "abc123"},
                {"status": "in-progress"},
                {
                    "status": "finished",
                    "results": [item("RU", 0), item("NL", 1), item("DE", 0, "offline")],
                },
            ]
        )
        data, why = w.measure(IP, 443, fetch, lambda _: None)
        self.assertEqual(data, {"RU": (0, None), "NL": (1, 19.2)})
        self.assertFalse(why)
        req = fetch.call_args_list[0].args[1]
        self.assertNotIn("limit", req)
        self.assertEqual(
            req["measurementOptions"], {"protocol": "TCP", "port": 443, "packets": 3}
        )
        self.assertEqual(
            req["locations"], [{"country": k, "limit": 1} for k in w.REGIONS]
        )
        self.assertEqual(fetch.call_count, 3)

    def test_invalid_metrics(self):
        for stats in (
            {},
            {"rcv": True, "total": 3},
            {"rcv": 1, "total": 1, "avg": float("nan")},
        ):
            x = item("DE")
            x["result"]["stats"] = stats
            self.assertFalse(w.parse_result({"status": "finished", "results": [x]}))

    def test_endpoint(self):
        for text in (
            "127.0.0.1 22",
            "10.1.1.1 443",
            "169.254.169.254 80",
            "::1 22",
            "8.8.8.8 443-444",
            "0.0.0.0 0",
            "vless://invalid",
            "8.8.8.8 65536",
        ):
            with self.assertRaises(ValueError):
                w.endpoint(text)

    def test_duplicate_rejected(self):
        with self.assertRaises(ValueError):
            w.add(self.db, "duplicate", IP, 444)

    def test_limit(self):
        for i in range(5):
            w.add(self.db, "test", f"8.8.4.{i + 1}", 443)
        with self.assertRaises(ValueError):
            w.add(self.db, "extra", "8.8.4.10", 443)

    def test_ack_and_recovery(self):
        self.record(BAD, BAD, BAD, BAD, GOOD, GOOD)
        self.assertEqual(len(self.alerts()), 2)
        self.assertIn("3 пропуска", self.alerts()[0])
        self.assertIn("20 мин.", self.alerts()[1])

    def test_partial_probe(self):
        self.record(BAD, {}, BAD, BAD)
        self.assertEqual(self.alerts(), [])
        self.assertIn("неполные", w.status({"DE": GOOD["DE"]}))

    def test_all_missing_is_not_outage(self):
        self.record({}, {}, {}, GOOD)
        self.assertEqual(len(self.alerts()), 2)
        self.assertNotIn("🔴", self.alerts()[0])

    def test_no_russian_probe(self):
        gap = {"DE": (1, 30)}
        self.record(gap, gap, gap)
        self.assertIn("без данных от точки", self.alerts()[0])
        self.assertNotIn("🔴", self.alerts()[0])

    def test_restart_keeps_streak(self):
        self.record(BAD, BAD)
        other = w.connect(self.path)
        self.addCleanup(other.close)
        w.record(other, self.sid, START + 600, BAD)
        self.assertEqual(len(self.alerts()), 1)

    def test_monitor_downtime(self):
        self.record(BAD, BAD)
        w.record(self.db, self.sid, START + 86400, BAD)
        self.assertFalse(self.alerts())

    def test_failed_api(self):
        f = Mock(side_effect=HTTPError("", 429, "", {}, None))
        data, why = w.measure(IP, 443, f)
        self.assertFalse(data)
        w.record(self.db, self.sid, START, data, why)
        self.assertIsNone(w.claim(self.db, START + 301))
        self.assertIsNotNone(w.claim(self.db, START + 901))

    def test_unknown_does_not_close_incident(self):
        self.record(BAD, BAD, BAD, {}, GOOD)
        self.assertIn("восстановлен", self.alerts()[-1])
        self.assertEqual(len(self.alerts()), 2)

    def test_reports(self):
        self.bot.action(f"reports:{self.sid}", START)
        self.bot.action(f"reports:{self.sid}:60", START)
        with closing(w.connect(self.path)) as worker:
            w.record(worker, self.sid, START + 900, GOOD)
            w.maintenance(worker, START + 3599)
            self.assertFalse(self.alerts())
            w.maintenance(worker, START + 3600)
            w.maintenance(worker, START + 3600)
            self.assertEqual(len(self.alerts()), 1)
            self.assertIn("100.0%", self.alerts()[0])
            w.maintenance(worker, START + 18001)
            self.assertEqual(len(self.alerts()), 2)
            self.assertIn("нет данных", self.alerts()[1])
        self.bot.action(f"reports:{self.sid}:0", START + 18002)
        w.maintenance(self.db, START + 22000)
        self.assertEqual(len(self.alerts()), 2)
        self.assertIsNone(w.report(self.db, self.sid))

    def test_stats(self):
        self.record(BAD, {}, GOOD)
        self.assertIn("50.0%", w.summary(self.db, self.sid, START))
        self.assertIn("×·▁", w.chart(self.db, self.sid))

    def test_invalid_schedule_isolated(self):
        for minutes in (0,-1,42):
            with self.db:
                self.db.execute("INSERT INTO reports VALUES(?,?,?)",(self.sid,minutes,START))
            w.maintenance(self.db,START)
            self.assertIsNone(w.report(self.db,self.sid))
        self.assertEqual(len(self.alerts()),3)
        w.set_report(self.db,self.sid,15,START)
        w.maintenance(self.db,START+901)
        self.assertEqual(len(self.alerts()),4)

    def test_worker_recovers_after_connection_failure(self):
        import main
        stop=Mock()
        stop.is_set.side_effect=[False,False,True,True]
        with patch.object(main,'STOP',stop), patch.object(main,'scheduler_session',
                side_effect=[w.sqlite3.OperationalError("locked"), None]) as run, self.assertLogs("vpnwatch"):
            main.scheduler(self.path)
        self.assertEqual(run.call_count,2)
        stop.wait.assert_called_once_with(15)

    def test_environment_credentials_override_stale_file(self):
        import main
        file=Path(self.path).with_suffix(".json")
        file.write_text("invalid",encoding="utf-8")
        token="98:"+"a"*32
        with patch.dict(main.os.environ,{"WATCH_CONFIG":str(file),"BOT_TOKEN":token,"OWNER_ID":"32"}):
            self.assertEqual(main.credentials(),(token,32))

    def test_budget(self):
        with self.db:
            self.db.executemany("INSERT INTO budget VALUES(?)", [(START,)] * 80)
        self.assertIsNone(w.claim(self.db, START + 3599))
        self.assertIsNotNone(w.claim(self.db, START + 3601))

    def test_digest_once(self):
        with self.db:
            w.put(self.db, "digest", 1)
        ts = int(w.datetime(2026, 1, 1, 20, tzinfo=w.MSK).timestamp())
        w.maintenance(self.db, ts)
        w.maintenance(self.db, ts + 60)
        self.assertEqual(len(self.alerts()), 1)

    def test_admin_only(self):
        for sender, kind in [(5, "private"), (55, "supergroup")]:
            self.bot.handle(
                {
                    "message": {
                        "chat": {"type": kind, "id": 55},
                        "from": {"id": sender},
                        "text": "/start",
                    }
                }
            )
        self.tg.assert_not_called()

    def test_dialog_requires_consent(self):
        self.bot.action("add", int(time.time()))
        for text in ["Second", "8.8.4.4 443"]:
            self.bot.handle(
                {
                    "message": {
                        "chat": {"type": "private", "id": 55},
                        "from": {"id": 55},
                        "text": text,
                    }
                }
            )
        self.assertIsNone(w.current(self.db, 2))
        nonce = self.bot.dialog["nonce"]
        self.bot.action("accept:" + nonce, START)
        self.assertIsNotNone(w.current(self.db, 2))

    def test_delete_while_measuring(self):
        self.bot.action("remove:1", START)
        self.bot.action("delete:" + self.bot.dialog["nonce"], START)
        self.record(BAD)
        self.assertFalse(self.db.execute("SELECT * FROM samples").fetchall())

    def test_invalid_period_has_safe_default(self):
        with self.db:
            w.put(self.db, "period", 0)
        self.bot.settings()
        self.assertIn("минутах · 5", self.tg.call_args.kwargs["text"])

    def test_send_throttle_survives_restart(self):
        import io
        with self.db:
            self.db.execute("INSERT INTO outbox(body,created) VALUES('alert',?)",(START,))
        self.tg.side_effect=HTTPError("test",429,"wait",{},io.BytesIO(b'{"parameters":{"retry_after":300}}'))
        with patch("main.time.time",return_value=START), self.assertLogs("vpnwatch"):
            self.bot.deliver()
        with closing(w.connect(self.path)) as db:
            after_restart=Bot(db,self.tg,55)
            self.tg.side_effect=None
            with patch("main.time.time",return_value=START+299):
                after_restart.deliver()
                self.tg.assert_called_once()
            with patch("main.time.time",return_value=START+300):
                after_restart.deliver()
            self.assertFalse(db.execute("SELECT * FROM delivery_retry").fetchall())
        self.assertFalse(self.alerts())

    def test_rejected_alert_does_not_block_queue(self):
        with self.db:
            self.db.executemany("INSERT INTO outbox(body,created) VALUES(?,?)",[("a",START),("b",START)])
        self.tg.side_effect=[HTTPError("test",400,"bad",{},None),True]
        with self.assertLogs("vpnwatch"):
            self.bot.deliver()
        self.assertEqual(self.alerts(),["a"])

    def test_mute_and_delivery(self):
        self.bot.action("mute:1", START)
        self.record(BAD, BAD, BAD, GOOD)
        self.assertFalse(self.alerts())
        self.bot.action("now:1", START + 1500)
        w.record(self.db, 1, START + 1501, GOOD)
        self.assertEqual(len(self.alerts()), 1)
        self.bot.deliver()
        self.assertFalse(self.alerts())

    def test_menus(self):
        self.record(GOOD)
        for action in [
            "home",
            "view:1",
            "help",
            "stats:1:30",
            "chart:1",
            "settings",
            "period:10",
            "digest",
        ]:
            self.bot.action(action, START)
            menu = self.tg.call_args.kwargs
            self.assertNotIn(IP, menu["text"])
            json.dumps(menu)
        self.assertEqual(w.setting(self.db, "period"), 10)

    def test_address_forms(self):
        for value in (IP, IP + ":443", IP + " 443"):
            self.assertEqual(w.endpoint(value), (IP, 443))
        self.assertEqual(
            w.endpoint("[2606:4700:4700::1111]:8443"), ("2606:4700:4700::1111", 8443)
        )

    def test_first_result_once(self):
        sid = w.add(self.db, "More", "8.8.4.4", 443, notify=True)
        for ts in (START, START + 300):
            w.record(self.db, sid, ts, GOOD)
        self.assertEqual(len(self.alerts()), 1)

    def test_rename_keeps_history_and_escapes_title(self):
        self.record(GOOD)
        self.bot.action("rename:1", int(time.time()))
        self.bot.handle(
            {
                "message": {
                    "chat": {"type": "private", "id": 55},
                    "from": {"id": 55},
                    "text": "<my server>",
                }
            }
        )
        self.bot.action("view:1", START)
        self.assertIn("&lt;my server&gt;", self.tg.call_args.kwargs["text"])
        self.assertEqual(w.latest(self.db, w.current(self.db, 1)), GOOD)

    def test_owner_walkthrough_and_duplicate_confirmation(self):
        def message(value):
            self.bot.handle(
                {
                    "message": {
                        "from": {"id": 55},
                        "chat": {"type": "private", "id": 55},
                        "text": value,
                    }
                }
            )

        def tap(action):
            self.bot.handle(
                {
                    "callback_query": {
                        "from": {"id": 55},
                        "id": "a",
                        "message": {
                            "message_id": 25,
                            "chat": {"type": "private", "id": 55},
                        },
                        "data": action,
                    }
                }
            )

        message("/start")
        tap("add")
        message("Amsterdam")
        message("8.8.4.4:8443")
        confirmation = self.tg.call_args.kwargs
        self.assertIn("8443", confirmation["text"])
        confirm = confirmation["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        tap(confirm)
        tap(confirm)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM servers").fetchone()[0], 2
        )
        self.assertEqual(w.current(self.db, 2)["port"], 8443)
        w.record(self.db, 2, START, BAD)
        self.bot.deliver()
        self.assertIn("Amsterdam", self.tg.call_args.kwargs["text"])
        self.assertNotIn("8.8.4.4", self.tg.call_args.kwargs["text"])
