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
        self.assertEqual(w.summary(self.db, self.sid, START + 301), "За этот период проверок не было.")

    def test_six_panel_checks_distinguish_timeouts_from_missing(self):
        failed = dict.fromkeys(w.REGIONS, (0, None))
        partial = {k: failed[k] for k in ("DE", "NL")}
        self.record(failed, failed, failed, failed, partial, failed)
        text = w.summary(self.db, self.sid, START)
        self.assertEqual(text.count("Успешно · 0 из 6"), 2)
        self.assertIn("Успешно · 0 из 5", text)
        self.assertEqual(text.count("Проверок без подтверждения · 1"), 1)
        self.assertNotIn("без данных", text)
        log = w.console_result(START, 443, partial, "Check-Host · замер не завершён")
        self.assertIn("Россия · проверка не подтверждена", log)
        self.assertEqual(log.count("обе точки не подключились"), 2)
        self.assertNotIn(IP, log)

    def test_no_confirmed_probes_do_not_produce_zero_percent(self):
        self.record({}, {})
        text = w.summary(self.db, self.sid, START)
        self.assertNotIn("%", text)
        self.assertEqual(text.count("Проверок без подтверждения · 2"), 3)
        self.assertNotIn("проверок не было", text)

    def alerts(self):
        return [r[0] for r in self.db.execute("SELECT body FROM outbox ORDER BY id")]

    def record(self, *samples):
        for i, sample in enumerate(samples):
            w.record(self.db, self.sid, START + i * 300, sample)

    def test_report_links_are_bound_to_latest_result(self):
        w.record(self.db, self.sid, START, GOOD, reports=["abc", "../invalid"])
        self.assertEqual([r[0] for r in self.db.execute("SELECT job FROM check_reports")], ["abc"])
        self.bot.card(w.current(self.db, self.sid))
        self.assertIn("https://check-host.net/check-report/abc", str(self.tg.mock_calls))
        w.record(self.db, self.sid, START + 1, {}, "offline")
        self.assertFalse(self.db.execute("SELECT * FROM check_reports").fetchall())

    def test_check_host_contract(self):
        from urllib.parse import parse_qs, urlsplit
        ru, de, nl = (k + "1.node.check-host.net" for k in ("ru", "de", "nl"))
        directory = {n: {"location": [n[:2], "city"]} for n in (ru, de, nl)}
        fetch = Mock(side_effect=[
            {"nodes": directory},
            {"ok": 1, "request_id": "aa11", "nodes": {de: ["de"], nl: ["nl"]}},
            {de: [{"time": 0.01232, "address": IP}], nl: None},
            {nl: [{"error": "Connection timed out"}]},
        ])
        reports = []
        data, why = w.probe_group(IP, 8443, w.choose_nodes(fetch("directory"), {"DE","NL"}), fetch, Mock(), reports=reports)
        self.assertEqual(reports, ["aa11"])
        self.assertEqual(data, {"DE": (1, 12.3), "NL": (0, None)})
        self.assertFalse(why)
        query = parse_qs(urlsplit(fetch.call_args_list[1].args[0]).query)
        self.assertEqual(query, {"host": [IP + ":8443"], "node": [de, nl]})
        fetch.assert_called_with(w.CHECK_HOST + "/check-result/aa11")

    def test_probe_rejects_unknown_failures_or_wrong_address(self):
        for result in (None, [], [None], [{"error": "Network is unreachable"}],
                       [{"time": True, "address": IP}], [{"time": 1, "address": "8.8.4.4"}],
                       [{"time": float("inf"), "address": IP}]):
            self.assertFalse(w.parse_nodes({"node": result}, {"node": "NL"}, IP))

    def simulate(self, answers):
        from urllib.parse import parse_qs, urlsplit
        sent = []
        directory = {f"{cc}{n}.node.check-host.net": {"location": [cc]}
                     for cc in ("ru", "de", "nl") for n in (1, 2)}
        def fetch(url):
            self.assertTrue(url.startswith(w.CHECK_HOST + "/"))
            if "/nodes/hosts" in url:
                return {"nodes": directory}
            if "/check-tcp?" in url:
                query = parse_qs(urlsplit(url).query)
                self.assertEqual(query["host"], [IP + ":443"])
                nodes = query["node"]
                sent.append(nodes)
                return {"ok": 1, "request_id": str(len(sent)),
                        "nodes": {n: [n[:2]] for n in nodes}}
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            result = {}
            for n in sent[-1]:
                value = answer.get(n[:2])
                result[n] = (None if value is None else [{"time": value, "address": IP}]
                             if value else [{"error": "Connection refused"}])
            return result
        data, why = w.measure(IP, 443, fetch, Mock())
        return data, why, sent

    def test_only_failed_country_is_retried_on_another_node(self):
        data, why, sent = self.simulate([{"ru": .03, "de": .02, "nl": 0}, {"nl": .015}])
        self.assertEqual(data["NL"], (1, 15))
        self.assertIn("второй точки", why)
        self.assertEqual(len(sent[1]), 1)
        self.assertNotIn(sent[1][0], sent[0])
        self.assertTrue(sent[1][0].startswith("nl"))

    def test_two_distinct_negative_results_confirm_failure(self):
        data, why, sent = self.simulate([{"ru": 0, "de": .0235, "nl": .0235}, {"ru": 0}])
        self.assertEqual(data, BAD)
        self.assertIn("RU · соединение отклонено", why)
        self.assertTrue(set(sent[0]).isdisjoint(sent[1]))

    def test_all_refusals_explain_port_and_keep_address_private(self):
        data, why, _ = self.simulate([dict.fromkeys(("ru","de","nl"), 0)] * 2)
        self.assertIn("RU, DE, NL · соединение отклонено", why)
        self.assertIn("TCP-порт", why)
        self.assertNotIn(IP, why)
        self.assertEqual(len(data), 3)

    def test_two_timeouts_are_distinct_from_connection_refused(self):
        nodes = ["nl1.node.check-host.net", "nl2.node.check-host.net"]
        fetch = Mock(side_effect=[
            {"nodes": {n: {"location": ["nl"]} for n in nodes}},
            {"ok": 1, "request_id": "job1", "nodes": {nodes[0]: ["nl"]}},
            {nodes[0]: [{"error": "Connection timed out"}]},
            {"ok": 1, "request_id": "job2", "nodes": {nodes[1]: ["nl"]}},
            {nodes[1]: [{"error": "Connection timed out"}]},
        ])
        with patch("watch.random.choice", side_effect=lambda values: values[0]):
            data, why = w.measure(IP, 443, fetch, Mock())
        self.assertEqual(data, {"NL": (0, None)})
        self.assertIn("NL · истекло время ожидания", why)
        self.assertNotIn("отклонено", why)

    def test_no_retry_after_success(self):
        data, why, sent = self.simulate([dict.fromkeys(("ru","de","nl"), .0235)])
        self.assertEqual(data, GOOD)
        self.assertFalse(why)
        self.assertEqual(len(sent), 1)

    def test_absent_confirmation_is_not_failure(self):
        with patch("watch.choose_nodes", side_effect=[{"nl1": "NL"}, {}]), \
                patch("watch.probe_group", return_value=({"NL": (0, None)}, "")):
            data, issue = w.measure(IP, 443, Mock(return_value={}), Mock())
        self.assertFalse(data)
        self.assertIn("подтверждения", issue)

    def test_partial_answers_survive_transient_errors(self):
        data, _, sent = self.simulate([{"ru": .015}, TimeoutError(), HTTPError("",503,"",{},None),
                                        {"de": .02, "nl": .03}])
        self.assertEqual(len(data), 3)
        self.assertEqual(len(sent), 1)

    def test_no_more_requests_after_limit(self):
        data, why, sent = self.simulate([{"de": .01}, HTTPError("",429,"",{},None)])
        self.assertEqual(data, {"DE": (1,10)})
        self.assertEqual(why, "Лимит Check-Host")
        self.assertEqual(len(sent), 1)

    def test_second_round_failure_does_not_replace_first_results(self):
        data, why, _ = self.simulate([{"ru": .01, "de": 0, "nl": .03}, HTTPError("",403,"",{},None)])
        self.assertEqual(data, {"RU": (1,10), "NL": (1,30)})
        self.assertIn("403", why)

    def test_management_separate_from_checks(self):
        self.record(GOOD)
        self.bot.action("view:1", START)
        menu = str(self.tg.call_args.kwargs["reply_markup"])
        self.assertNotIn("remove:1", menu)
        self.assertIn("manage:1", menu)
        self.bot.action("manage:1", START)
        self.assertIn("remove:1", str(self.tg.call_args.kwargs))
        self.bot.action("day:1", START)
        self.assertIn("100.0%", self.tg.call_args.kwargs["text"])

    def test_legacy_globalping_pause_does_not_stop_checks(self):
        with self.db:
            w.put(self.db, "pause", START + 900)
        self.assertIsNotNone(w.claim(self.db, START))

    def test_previous_is_only_a_label_and_report_explains_gap(self):
        self.record(GOOD)
        w.set_report(self.db, 1, 15, START + 10)
        w.record(self.db, 1, START + 300, {}, "Check-Host HTTP 403")
        self.bot.action("view:1", START + 301)
        text = self.tg.call_args.kwargs["text"]
        self.assertIn("Прошлые результаты", text)
        self.assertIn(w.stamp(START), text)
        self.assertFalse(w.latest(self.db, w.current(self.db, 1)))
        w.maintenance(self.db, START + 910)
        report = self.alerts()[-1]
        self.assertIn("403", report)
        self.assertNotIn("100.0%", report)
        self.assertNotIn("23.5", report)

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
        self.assertIn("без данных от точек", self.alerts()[0])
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
            self.assertIn("проверок не было", self.alerts()[1])
        self.bot.action(f"reports:{self.sid}:0", START + 18002)
        w.maintenance(self.db, START + 22000)
        self.assertEqual(len(self.alerts()), 2)
        self.assertIsNone(w.report(self.db, self.sid))

    def test_filtered_history_uses_stable_cursors_and_active_endpoint_only(self):
        self.record(*([GOOD, BAD, {}] * 8))
        page, newer, older = w.history_page(self.db, 1, "fail")
        self.assertEqual((len(page), newer, older), (6, False, True))
        self.assertTrue(all(values == BAD for _, values in page))
        w.record(self.db, 1, START+7200, BAD)
        second, newer, older = w.history_page(self.db, 1, "fail", page[-1][0])
        self.assertEqual((len(second), newer, older), (2, True, False))
        self.assertEqual(w.history_page(self.db, 1, "fail", second[0][0], True)[0], page)
        self.assertTrue(all(not values for _, values in w.history_page(self.db, 1, "gap")[0]))
        w.change_endpoint(self.db, 1, IP, 8443, START+7400)
        self.assertEqual(w.history_page(self.db, 1)[0], [])

    def test_read_only_history_and_periods(self):
        self.record(BAD, {}, GOOD)
        changes = self.db.total_changes
        for action, expected in (("stats:1:1h", "100.0%"), ("stats:1:7", "50.0%"),
                                 ("stats:1:30", "за 30 дней"), ("history:1:fail", "🇷🇺 ×"),
                                 ("history:1:gap", "🇷🇺 —"), ("history:1:all", "🇷🇺 23.5"),
                                 ("history:1:bad:999", "заново")):
            self.bot.action(action, START+3900)
            report = self.tg.call_args.kwargs
            self.assertIn(expected, report["text"])
            self.assertNotIn(IP, report["text"])
            for line in report["reply_markup"]["inline_keyboard"]:
                self.assertTrue(all(len(b.get("callback_data", "").encode()) <= 64 for b in line))
        self.assertEqual(self.db.total_changes, changes)

    def test_overview_filters_stale_and_partial_samples(self):
        self.record(GOOD)
        other = w.add(self.db, "Other", "8.8.4.4", 443)
        w.record(self.db, other, START, {"DE": (1, 23.5)})
        self.bot.action("focus", START+30)
        text = self.tg.call_args.kwargs["text"]
        self.assertIn("1/2", text)
        self.assertNotIn("Test", text)
        self.assertIn("Other", text)
        self.bot.action("focus", START+1000)
        self.assertIn("Test", self.tg.call_args.kwargs["text"])
        self.assertIn("устарел", self.tg.call_args.kwargs["text"])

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
        self.bot.action("accept:" + nonce, int(time.time()))
        self.assertIsNotNone(w.current(self.db, 2))

    def test_change_keeps_old_samples_and_schedule_out_of_new_results(self):
        self.record(BAD, BAD, BAD)
        w.set_report(self.db, 1, 60, START)
        old = w.current(self.db, 1)
        w.change_endpoint(self.db, 1, IP, 8443, START+700, notify=False)
        self.assertEqual(w.report(self.db, 1)["due"], START+3600)
        self.assertIsNone(w.claim(self.db, START+699))
        self.assertEqual(w.claim(self.db, START+700)["port"], 8443)
        self.assertIn("проверок не было", w.summary(self.db, 1, START))
        self.assertFalse(w.previous(self.db, 1, {}))
        self.assertNotIn("×", w.chart(self.db, 1))
        with patch("watch.measure", return_value=(BAD, "")):
            w.run_check(self.db, old, START+701)
        self.assertEqual(w.current(self.db, 1)["last"], 0)
        w.record(self.db, 1, START+710, GOOD)
        self.assertEqual(w.summary(self.db, 1, START).count("100.0%"), 3)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("Архив · TCP 443", self.alerts()[0])
        self.bot.action("archive:1", START+720)
        self.assertIn("TCP 443", self.tg.call_args.kwargs["text"])
        self.assertIn("0 из 3", self.tg.call_args.kwargs["text"])
        with closing(w.connect(self.path)) as db:
            self.assertEqual(w.current(db, 1)["port"], 8443)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 12)
            self.assertEqual(w.past_endpoint(db, 1)["port"], 443)

    def test_edit_duplicate_or_invalid_never_changes_target(self):
        w.add(self.db, "Other", "8.8.4.4", 8443)
        for ip in ("127.0.0.1", "8.8.4.4", IP):
            with self.assertRaises(ValueError):
                w.change_endpoint(self.db, 1, ip, 443, START)
        self.assertIsNone(w.past_endpoint(self.db, 1))
        self.assertEqual(w.current(self.db, 1)["ip"], IP)

    def test_endpoint_edit_waits_for_confirmation(self):
        now = int(time.time())
        self.bot.action("endpoint:1", now)
        self.bot.handle({"message":{"chat":{"type":"private", "id":55},
                                    "from":{"id":55}, "text":IP+":8443"}})
        self.assertEqual(w.current(self.db, 1)["port"], 443)
        confirm = "accept:" + self.bot.dialog["nonce"]
        self.bot.action(confirm, now+1)
        self.assertEqual(w.current(self.db, 1)["port"], 8443)
        self.bot.action(confirm, now+2)
        self.assertEqual(w.past_endpoint(self.db, 1)["port"], 443)

    def test_archive_multiple_changes(self):
        self.record(GOOD)
        w.change_endpoint(self.db, 1, IP, 8443, START+5)
        w.record(self.db, 1, START+6, BAD)
        w.change_endpoint(self.db, 1, IP, 443, START+10)
        self.bot.action("archive:1", START+11)
        self.assertIn("0 из 1", self.tg.call_args.kwargs["text"])
        self.bot.action(f"archive:1:{START+10}", START+11)
        self.assertEqual(self.tg.call_args.kwargs["text"].count("100.0%"), 3)
        self.assertIn("проверок не было", w.summary(self.db, 1, START))

    def test_delete_while_measuring(self):
        self.bot.action("remove:1", START)
        self.bot.action("delete:" + self.bot.dialog["nonce"], START)
        self.record(BAD)
        self.assertFalse(self.db.execute("SELECT * FROM samples").fetchall())

    def test_invalid_period_has_safe_default(self):
        with self.db:
            w.put(self.db, "period", 0)
        self.bot.settings()
        self.assertIn("каждые 5 мин", self.tg.call_args.kwargs["text"])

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
