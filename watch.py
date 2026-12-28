"""Small, owner-only TCP availability monitor. No direct connections to targets."""

import http.client
import ipaddress
import json
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REGIONS = {"RU": "🇷🇺 Россия", "DE": "🇩🇪 Германия", "NL": "🇳🇱 Нидерланды"}
MSK = timezone(timedelta(hours=3))
CHECK_HOST = "https://check-host.net"
NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError, OverflowError)
INTERVALS = (5, 10, 15, 30, 60)
MAX_SERVERS = 6
BUDGET = 240


def stamp(ts):
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M")


def request(url, data=None, timeout=12):
    payload = json.dumps(data).encode() if data is not None else None
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "VPN-Watch/2.0 (https://github.com/wseinsshop-alt/VPN-Watch)",
    }
    with urlopen(
        Request(url, data=payload, headers=headers), timeout=timeout
    ) as response:
        return json.load(response)


def endpoint(value):
    parts = value.split()
    if len(parts) == 1:
        host = parts[0]
        if host.count(":") == 1:
            parts = host.split(":")
        elif host.startswith("[") and "]:" in host:
            parts = host[1:].split("]:", 1)
        else:
            parts = [host, "443"]
    if len(parts) != 2 or not re.fullmatch(r"[0-9]{1,5}", parts[1]):
        raise ValueError("Нужны IP и один порт через пробел.")
    addr = ipaddress.ip_address(parts[0])
    port = int(parts[1])
    if (
        not addr.is_global
        or addr.is_multicast
        or "%" in parts[0]
        or not 1 <= port <= 65535
    ):
        raise ValueError("Нужен публичный адрес и порт 1–65535.")
    return str(addr), port


def poll(url, provider, parse, done, fetch, sleep):
    """Retry reads of one job. Never resubmit a measurement after a lost response."""
    samples = {}
    issue = f"{provider} · замер не завершён"
    deadline = time.monotonic() + 30
    for delay in (2, 3, 4, 5, 5, 5):
        if time.monotonic() + delay > deadline:
            break
        sleep(delay)
        try:
            data = fetch(url)
        except HTTPError as exc:
            if exc.code == 429:
                return samples, "Лимит " + provider
            issue = f"{provider} HTTP {exc.code}"
            if exc.code < 500 and exc.code != 408:
                break
            continue
        except NETWORK_ERRORS:
            issue = "Нет ответа от " + provider
            continue
        if not isinstance(data, dict):
            issue = f"{provider} · неверный формат ответа"
            continue
        samples.update(parse(data))
        if done(data, samples):
            return samples, "" if samples else f"{provider} · нет результатов от точек"
        issue = f"{provider} · замер не завершён"
    return samples, issue


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", value)


def choose_nodes(directory, missing, exclude=()):
    choices = {k: [] for k in REGIONS if k in missing}
    nodes = directory.get("nodes") if isinstance(directory, dict) else None
    if isinstance(nodes, dict):
        for name, info in nodes.items():
            loc = info.get("location") if isinstance(info, dict) else None
            if not isinstance(loc, list) or not loc or not isinstance(loc[0], str):
                continue
            country = loc[0].upper()
            if country in choices and isinstance(name, str) and name not in exclude and re.fullmatch(r"[a-z0-9-]+\.node\.check-host\.net", name):
                choices[country].append(name)
    return {random.choice(names): country for country, names in choices.items() if names}


def parse_nodes(data, selected, ip, reasons=None):
    samples = {}
    for node, country in selected.items():
        results = data.get(node)
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            continue
        result = results[0]
        if result.get("error"):
            if result.get("address") and result["address"] != ip:
                continue
            if result["error"] in ("Connection timed out", "Connection refused"):
                samples[country] = (0, None)
                if reasons is not None:
                    reasons[country] = result["error"]
            continue
        seconds = result.get("time")
        if type(seconds) not in (int, float) or not 0 <= seconds < sys.float_info.max / 1000:
            continue
        if not isinstance(result.get("address"), str):
            continue
        try:
            if str(ipaddress.ip_address(result.get("address"))) == ip:
                samples[country] = (1, round(seconds * 1000, 1))
        except ValueError:
            continue
    return samples


def probe_group(ip, port, nodes, fetch, sleep, reasons=None, reports=None):
    try:
        host = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
        query = urlencode({"host": host, "node": list(nodes)}, doseq=True)
        job = fetch(CHECK_HOST + "/check-tcp?" + query)
        if not isinstance(job, dict) or job.get("ok") != 1 or not valid_id(job.get("request_id")):
            return {}, "Check-Host · запрос отклонён"
        assigned = job.get("nodes")
        if not isinstance(assigned, dict):
            return {}, "Check-Host · нет списка точек"
        selected = {name: country for name, country in nodes.items()
                    if isinstance(assigned.get(name), list) and assigned[name]
                    and str(assigned[name][0]).upper() == country}
        if not selected:
            return {}, "Check-Host · нет запрошенных точек"
        if reports is not None:
            reports.append(job["request_id"])
        return poll(CHECK_HOST + "/check-result/" + job["request_id"], "Check-Host",
                    lambda data: parse_nodes(data, selected, ip, reasons),
                    lambda data, samples: all(k in samples for k in selected.values())
                    or all(data.get(k) and data[k] != [None] for k in selected), fetch, sleep)
    except HTTPError as exc:
        return {}, "Лимит Check-Host" if exc.code == 429 else f"Check-Host HTTP {exc.code}"
    except NETWORK_ERRORS:
        return {}, "Нет ответа от Check-Host"


def measure(ip, port, fetch=request, sleep=time.sleep, reports=None):
    """Only two distinct negative probes can confirm regional unavailability."""
    ip, port = endpoint(f"{ip} {port}")
    try:
        directory = fetch(CHECK_HOST + "/nodes/hosts")
    except HTTPError as exc:
        return {}, "Лимит Check-Host" if exc.code == 429 else f"Check-Host HTTP {exc.code}"
    except NETWORK_ERRORS:
        return {}, "Не удалось получить список точек Check-Host"
    nodes = choose_nodes(directory, REGIONS)
    if not nodes:
        return {}, "Check-Host не предоставил точки для выбранных стран."
    first_reason, second_reason = {}, {}
    first, issue = probe_group(ip, port, nodes, fetch, sleep, first_reason, reports)
    samples = {k: v for k, v in first.items() if v[0]}
    other = choose_nodes(directory, REGIONS.keys() - samples.keys(), exclude=nodes)
    notes = []
    # Never resubmit after an ambiguous connection failure or rate limit.
    if other and (not issue or "нет результатов от точек" in issue or "не завершён" in issue):
        second, issue = probe_group(ip, port, other, fetch, sleep, second_reason, reports)
        for country, result in second.items():
            if result[0]:
                samples[country] = result
                notes.append(REGIONS[country] + " · ответ со второй точки")
            elif first.get(country) == (0, None):
                samples[country] = (0, None)
    failures = {}
    for country in REGIONS:
        if samples.get(country) != (0, None):
            continue
        errors = {first_reason.get(country), second_reason.get(country)}
        if errors == {"Connection refused"}:
            reason = "соединение отклонено"
        elif errors == {"Connection timed out"}:
            reason = "истекло время ожидания"
        else:
            reason = "отказ и тайм-аут"
        failures.setdefault(reason, []).append(country)
    for reason, countries in failures.items():
        notes.append(", ".join(countries) + " · " + reason)
    if len(samples) == len(REGIONS) and not any(ok for ok, _ in samples.values()):
        notes.append("Сверь IP и TCP-порт с активным профилем. Сети Check-Host могут быть ограничены.")
    if issue:
        notes.append(issue)
    elif len(samples) < len(REGIONS):
        notes.append("По части стран нет подтверждения. Сбоем сервера это не считается.")
    return samples, "\n".join(notes)


def connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS servers(
      id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, ip TEXT UNIQUE NOT NULL,
      port INTEGER NOT NULL, due INTEGER DEFAULT 0, last INTEGER DEFAULT 0,
      muted INTEGER DEFAULT 0, manual INTEGER DEFAULT 0, issue TEXT DEFAULT '',
      missing INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS samples(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, ts INTEGER, country TEXT,
      ok INTEGER, ms REAL, PRIMARY KEY(sid,ts,country));
    CREATE TABLE IF NOT EXISTS endpoint_history(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, until_ts INTEGER NOT NULL,
      ip TEXT NOT NULL, port INTEGER NOT NULL, PRIMARY KEY(sid,until_ts));
    CREATE VIEW IF NOT EXISTS active_samples AS
      SELECT * FROM samples AS s WHERE s.ts >= coalesce(
        (SELECT max(h.until_ts) FROM endpoint_history h WHERE h.sid=s.sid), 0);
    CREATE TABLE IF NOT EXISTS health(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, country TEXT,
      failures INTEGER DEFAULT 0, first INTEGER DEFAULT 0, opened INTEGER DEFAULT 0,
      PRIMARY KEY(sid,country));
    CREATE TABLE IF NOT EXISTS gaps(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, country TEXT,
      amount INTEGER, PRIMARY KEY(sid,country));
    CREATE TABLE IF NOT EXISTS check_reports(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, ts INTEGER NOT NULL,
      seq INTEGER NOT NULL, job TEXT NOT NULL, PRIMARY KEY(sid,seq));
    CREATE TABLE IF NOT EXISTS reports(
      sid INTEGER PRIMARY KEY REFERENCES servers ON DELETE CASCADE,
      minutes INTEGER NOT NULL, due INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS budget(ts INTEGER);
    CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,
      sid INTEGER REFERENCES servers ON DELETE CASCADE, body TEXT, created INTEGER);
    CREATE TABLE IF NOT EXISTS delivery_retry(
      id INTEGER PRIMARY KEY REFERENCES outbox(id) ON DELETE CASCADE,
      attempts INTEGER NOT NULL, due INTEGER NOT NULL);
    """)
    return db


def setting(db, k, default=0):
    row = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    if k == "period" and row and row[0] not in INTERVALS:
        return 5
    return row[0] if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))


def add(db, name, ip, port, notify=False):
    ip, port = endpoint(f"{ip} {port}")
    name = " ".join(name.split())
    if not 1 <= len(name) <= 32 or "://" in name:
        raise ValueError("Укажи название до 32 символов.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT count(*) FROM servers").fetchone()[0] >= MAX_SERVERS:
            raise ValueError("Для бесплатного режима доступно до 6 серверов.")
        try:
            return db.execute(
                "INSERT INTO servers(name,ip,port,manual) VALUES(?,?,?,?)",
                (name, ip, port, int(notify)),
            ).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError(
                "Этот IP уже добавлен. На каждый IP доступен один порт."
            ) from None


def current(db, sid):
    return db.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()


def change_endpoint(db, sid, ip, port, now, notify=True):
    """Keep the original samples in place and start a fresh reporting period."""
    ip, port = endpoint(f"{ip} {port}")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = current(db, sid)
        if not row:
            raise ValueError("Сервер уже удалён.")
        if (row["ip"], row["port"]) == (ip, port):
            raise ValueError("Этот адрес и порт уже используются.")
        if db.execute("SELECT 1 FROM servers WHERE ip=? AND id<>?", (ip, sid)).fetchone():
            raise ValueError("Этот IP уже используется для другого сервера.")
        boundary = max(int(now), row["last"] + 1)
        last_change = db.execute("SELECT max(until_ts) FROM endpoint_history WHERE sid=?", (sid,)).fetchone()[0]
        if last_change and last_change >= boundary:
            raise ValueError("Повтори изменение через несколько секунд.")
        db.execute("INSERT INTO endpoint_history VALUES(?,?,?,?)",
                   (sid, boundary, row["ip"], row["port"]))
        db.execute("DELETE FROM check_reports WHERE sid=?", (sid,))
        db.execute("UPDATE servers SET ip=?,port=?,last=0,due=?,manual=?,missing=0,issue='' WHERE id=?",
                   (ip, port, boundary, int(notify), sid))
        db.execute("UPDATE health SET failures=0,first=0,opened=0 WHERE sid=?", (sid,))
        db.execute("UPDATE gaps SET amount=0 WHERE sid=?", (sid,))
        db.execute("UPDATE outbox SET body=? || body WHERE sid=? AND body NOT LIKE 'Архив · %'",
                   (f"Архив · TCP {row['port']}\n", sid))


def past_endpoint(db, sid, before=2**63 - 1):
    return db.execute(
        "SELECT * FROM endpoint_history WHERE sid=? AND until_ts<? ORDER BY until_ts DESC LIMIT 1",
        (sid, before),
    ).fetchone()


def latest(db, server):
    return {
        r["country"]: (r["ok"], r["ms"])
        for r in db.execute(
            "SELECT * FROM samples WHERE sid=? AND ts=? AND ok IS NOT NULL",
            (server["id"], server["last"]),
        )
    }


def status(samples):
    if not samples:
        return "⚪ Нет свежих результатов"
    bad = [REGIONS[k].split(" ", 1)[1] for k, (ok, _) in samples.items() if not ok]
    if len(bad) == len(REGIONS):
        return "🔴 Нет соединения из трёх стран"
    if bad:
        return "🟠 Не удалось подключиться · " + ", ".join(bad)
    if len(samples) < len(REGIONS):
        return f"🟡 Данные неполные · отвечают {len(samples)}/3"
    return "🟢 Порт доступен из трёх стран"


def details(samples):
    lines = []
    for key, label in REGIONS.items():
        ok, ms = samples.get(key, (None, None))
        result = "нет подтверждения" if ok is None else (f"{ms:g} мс" if ok else "нет связи с двух точек")
        lines.append(f"{label}  ·  {result}")
    return "\n".join(lines)


def previous(db, sid, samples):
    """Show old readings separately, never use them for health or percentages."""
    lines = []
    for key in REGIONS:
        if key in samples:
            continue
        last = db.execute(
            "SELECT ts,ok,ms FROM active_samples WHERE sid=? AND country=? AND ok IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1", (sid, key)
        ).fetchone()
        if last:
            value = f"{last['ms']:g} мс" if last["ok"] else "нет ответа"
            lines.append(f"{key} · {value} · {stamp(last['ts'])} МСК")
    return "\nПрошлые результаты\n" + "\n".join(lines) if lines else ""


def available(db, ts):
    return setting(db, "backup_pause") <= ts


def console_result(ts, port, samples, issue):
    lines = [f"{stamp(ts)} МСК · Check-Host · TCP {port}"]
    for key, label in REGIONS.items():
        country = label.split(" ", 1)[1]
        if key not in samples:
            result = "проверка не подтверждена"
        elif samples[key][0]:
            result = f"подключение за {samples[key][1]:g} мс"
        else:
            result = "обе точки не подключились"
        lines.append(f"  {country} · {result}")
    if issue:
        lines.append(issue)
    return "\n".join(lines)


def run_check(db, row, ts):
    reports = []
    samples, issue = measure(row["ip"], row["port"], reports=reports)
    finished = int(time.time())
    if not record(db, row["id"], finished, samples, issue, target=(row["ip"], row["port"]), reports=reports):
        return
    print(console_result(finished, row["port"], samples, issue), flush=True)


def record(db, sid, ts, samples, issue="", target=None, reports=()):
    """Update regional incident state and queue notifications in one transaction."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = current(db, sid)
        if not row or row["last"] >= ts or (target and target != (row["ip"], row["port"])):
            return False
        db.execute("DELETE FROM check_reports WHERE sid=?", (sid,))
        db.executemany("INSERT INTO check_reports VALUES(?,?,?,?)",
                       [(sid, ts, i, job) for i, job in enumerate(reports[:2]) if valid_id(job)])
        notes = []
        for key, label in REGIONS.items():
            ok, ms = samples.get(key, (None, None))
            db.execute("INSERT INTO samples VALUES(?,?,?,?,?)", (sid, ts, key, ok, ms))
            gap = db.execute(
                "SELECT amount FROM gaps WHERE sid=? AND country=?", (sid, key)
            ).fetchone()
            missed = gap[0] if gap else 0
            if ok is None and samples and missed == 2:
                notes.append(f"⚪ {label} · три замера без данных от точек")
            if ok is not None and missed >= 3 and row["missing"] < 3:
                notes.append(f"📡 {label} · точка снова передаёт данные")
            db.execute(
                "INSERT OR REPLACE INTO gaps VALUES(?,?,?)",
                (sid, key, missed + 1 if ok is None else 0),
            )
            h = db.execute(
                "SELECT failures,first,opened FROM health WHERE sid=? AND country=?",
                (sid, key),
            ).fetchone()
            count, first, opened = h if h else (0, 0, 0)
            if ok == 1:
                if opened:
                    notes.append(
                        f"🟢 {label} · ответ восстановлен через {(ts - first) // 60} мин."
                    )
                count = first = opened = 0
            elif ok == 0:
                if (
                    count
                    and not opened
                    and ts - row["last"] > setting(db, "period", 5) * 60 + 180
                ):
                    count = first = 0
                first = first or ts
                count += 1
                if count >= 3 and not opened:
                    opened = 1
                    notes.append(f"🔴 {label} · 3 пропуска подряд с {stamp(first)}")
            elif not opened:
                count = first = 0
            db.execute(
                "INSERT OR REPLACE INTO health VALUES(?,?,?,?,?)",
                (sid, key, count, first, opened),
            )
        missing = 0 if samples else row["missing"] + 1
        if missing == 3:
            notes.append("⚪ Три замера без данных. Проверь доступ к Check-Host.")
        if samples and row["missing"] >= 3:
            notes.append("📡 Измерения снова поступают.")
        if "Лимит Check-Host" in issue.splitlines():
            put(db, "backup_pause", ts + 900)
            if "Лимит Check-Host" not in row["issue"]:
                notes.append("⏳ Пауза Check-Host на 15 минут.")
        db.execute(
            "UPDATE servers SET last=?,due=?,issue=?,missing=?,manual=0 WHERE id=?",
            (ts, ts + setting(db, "period", 5) * 60, issue, missing, sid),
        )
        if row["manual"] or (notes and not row["muted"]):
            title = row["name"] + "  ·  " + stamp(ts) + " МСК"
            body = "\n".join(
                [
                    title,
                    *(notes if not row["muted"] else []),
                    "",
                    status(samples),
                    details(samples),
                    issue,
                ]
            ).rstrip()
            db.execute(
                "INSERT INTO outbox(sid,body,created) VALUES(?,?,?)", (sid, body, ts)
            )


    return True


def claim(db, ts):
    """Reserve three regional checks per cycle. Each can include a second probe."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM budget WHERE ts<=?", (ts - 3600,))
        if (
            not available(db, ts)
            or db.execute("SELECT count(*) FROM budget").fetchone()[0] * 3 >= BUDGET
        ):
            return None
        row = db.execute(
            "SELECT * FROM servers WHERE due<=? ORDER BY due,id LIMIT 1", (ts,)
        ).fetchone()
        if row:
            db.execute("INSERT INTO budget VALUES(?)", (ts,))
            db.execute("UPDATE servers SET due=? WHERE id=?", (ts + 120, row["id"]))
        return row


def summary(db, sid, since, until=None):
    lines = []
    source = "active_samples" if until is None else "samples"
    totals = {row["country"]: row for row in db.execute(
        f"""SELECT country, count(*) n, count(ok) known, sum(ok) good, avg(ms) ms
           FROM {source} WHERE sid=? AND ts>=? AND ts<? GROUP BY country""",
        (sid, since, until if until is not None else 2**63 - 1),
    )}
    if not totals:
        return "За этот период проверок не было."
    for key, label in REGIONS.items():
        r = totals.get(key)
        if not r:
            lines.append(f"{label}  ·  проверок не было")
            continue
        if not r["known"]:
            lines.append(f"{label}  ·  нет подтверждённых результатов\nПроверок без подтверждения · {r['n']}")
            continue
        percent = 100 * r["good"] / r["known"]
        avg = f" · {r['ms']:.0f} мс" if r["ms"] is not None else ""
        line = (f"{label}  ·  {percent:.1f}%{avg}\n"
                f"Успешно · {r['good']} из {r['known']}")
        if r["n"] > r["known"]:
            line += f"\nПроверок без подтверждения · {r['n'] - r['known']}"
        lines.append(line)
    return "\n\n".join(lines)


def history_page(db, sid, mode="all", cursor=0, newer=False):
    """Read complete cycles for the current endpoint. Page by timestamp, not offset."""
    filters = {"all": "1", "fail": "SUM(ok = 0) > 0", "gap": f"COUNT(ok) < {len(REGIONS)}"}
    compare, order = (">", "ASC") if newer else ("<", "DESC")
    boundary = cursor or (0 if newer else 2**63 - 1)
    rows = db.execute(
        f"""WITH cycles AS (
              SELECT ts FROM active_samples WHERE sid=? AND ts {compare} ?
              GROUP BY ts HAVING {filters[mode]} ORDER BY ts {order} LIMIT 7
            )
            SELECT s.ts, s.country, s.ok, s.ms FROM cycles c
            JOIN samples s ON s.sid=? AND s.ts=c.ts ORDER BY s.ts {order}""",
        (sid, boundary, sid),
    )
    groups = {}
    for ts, region, ok, ms in rows:
        group = groups.setdefault(ts, {})
        if ok is not None:
            group[region] = (ok, ms)
    page = list(groups.items())[:6]
    if newer:
        page.reverse()
    has_more = len(groups) > 6
    return page, (has_more if newer else bool(cursor)), (bool(cursor) if newer else has_more)


def chart(db, sid):
    result = []
    for key, label in REGIONS.items():
        rows = db.execute(
            "SELECT ok,ms FROM active_samples WHERE sid=? AND country=? ORDER BY ts DESC LIMIT 20",
            (sid, key),
        ).fetchall()
        bar = "".join(
            "·" if ok is None else "×" if not ok else "▁▂▃▄▅▆▇█"[min(7, int(ms // 40))]
            for ok, ms in reversed(rows)
        )
        result.append(f"{label}\n{bar or '—'}")
    return "\n".join(result)


REPORTS = {15: "15 мин", 30: "30 мин", 60: "1 ч", 180: "3 ч",
           360: "6 ч", 720: "12 ч", 1440: "24 ч", 0: "Выкл."}


def report(db, sid):
    return db.execute("SELECT * FROM reports WHERE sid=?", (sid,)).fetchone()


def set_report(db, sid, minutes, now):
    if minutes not in REPORTS:
        raise ValueError("Invalid report interval")
    with db:
        if minutes:
            db.execute("INSERT OR REPLACE INTO reports VALUES(?,?,?)",
                       (sid, minutes, int(now) + minutes * 60))
        else:
            db.execute("DELETE FROM reports WHERE sid=?", (sid,))


def maintenance(db, ts):
    today = datetime.fromtimestamp(ts, MSK)
    date = int(today.strftime("%Y%m%d"))
    with db:
        due = db.execute(
            "SELECT r.*, s.name, s.last, s.issue FROM reports r JOIN servers s ON s.id=r.sid WHERE r.due<=?",
            (ts,),
        ).fetchall()
        for row in due:
            sid, minutes = row["sid"], row["minutes"]
            if type(minutes) is not int or minutes <= 0 or minutes not in REPORTS:
                # A stale schedule must not stop checks for every other server.
                if db.execute("DELETE FROM reports WHERE sid=? AND due=? AND minutes=?",
                              (sid, row["due"], minutes)).rowcount:
                    db.execute("INSERT INTO outbox(sid,body,created) VALUES(?,?,?)",
                               (sid, f"⚠️ {row['name']} · неверный интервал отчётов. Выберите его заново.", ts))
                continue
            step = minutes * 60
            next_due = row["due"] + ((ts - row["due"]) // step + 1) * step
            if not db.execute("UPDATE reports SET due=? WHERE sid=? AND due=? AND minutes=?",
                              (next_due, sid, row["due"], minutes)).rowcount:
                continue
            body = (f"📊  {row['name']}  ·  за {REPORTS[minutes]}\n"
                    f"{stamp(ts)} МСК\n\n" + summary(db, sid, ts - step))
            if row["last"] < ts - step:
                if row["last"]:
                    body += "\nПоследний замер · " + stamp(row["last"]) + " МСК."
            elif row["issue"]:
                body += "\n\nПоследний замер · " + row["issue"]
            db.execute("INSERT INTO outbox(sid,body,created) VALUES(?,?,?)", (sid, body, ts))
        if setting(db, "clean") != date:
            db.execute("DELETE FROM samples WHERE ts<?", (ts - 31 * 86400,))
            db.execute("DELETE FROM endpoint_history WHERE until_ts<?", (ts - 31 * 86400,))
            db.execute("DELETE FROM outbox WHERE created<?", (ts - 86400,))
            put(db, "clean", date)
        if today.hour >= 20 and setting(db, "digest") and setting(db, "sent") != date:
            lines = ["📊 Отчёт за 24 часа · " + stamp(ts) + " МСК"]
            for row in db.execute("SELECT * FROM servers ORDER BY id"):
                lines.extend(["\n" + row["name"], summary(db, row["id"], ts - 86400)])
            if len(lines) > 1:
                db.execute(
                    "INSERT INTO outbox(body,created) VALUES(?,?)",
                    ("\n".join(lines), ts),
                )
            put(db, "sent", date)
