"""Small, owner-only TCP availability monitor. No direct connections to targets."""

import http.client
import ipaddress
import json
import math
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REGIONS = {"RU": "🇷🇺 Россия", "DE": "🇩🇪 Германия", "NL": "🇳🇱 Нидерланды"}
MSK = timezone(timedelta(hours=3))
API = "https://api.globalping.io/v1/measurements"
INTERVALS = (5, 10, 15, 30, 60)
MAX_SERVERS = 6
BUDGET = 240


def stamp(ts):
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M")


def request(url, data=None, timeout=12):
    payload = json.dumps(data).encode() if data is not None else None
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "VPN-Watch/1.0 (https://github.com/wseinsshop-alt/VPN-Watch)",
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


def parse_result(data):
    """Missing probes, bad metrics and provider failures are not server outages."""
    samples = {}
    if data.get("status") != "finished":
        return samples
    for item in data.get("results", []):
        country = item.get("probe", {}).get("country")
        result = item.get("result") or {}
        stats = result.get("stats") or {}
        if country not in REGIONS or result.get("status") != "finished":
            continue
        total, rcv, avg = stats.get("total"), stats.get("rcv"), stats.get("avg")
        if (
            type(total) is not int
            or type(rcv) is not int
            or not 0 <= rcv <= total
            or total <= 0
        ):
            continue
        if not rcv:
            samples[country] = (0, None)
        elif type(avg) in (int, float) and math.isfinite(avg) and avg >= 0:
            samples[country] = (1, round(avg, 1))
    return samples


def measure(ip, port, fetch=request, sleep=time.sleep):
    ip, port = endpoint(f"{ip} {port}")
    body = {
        "type": "ping",
        "target": ip,
        "timeout": 12,
        "locations": [{"country": k, "limit": 1} for k in REGIONS],
        "measurementOptions": {"protocol": "TCP", "port": port, "packets": 3},
    }
    try:
        job = fetch(API, body)
        mid = job.get("id", "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", mid):
            return {}, "Нет ID замера"
        for delay in (2, 3, 4, 5, 5, 5):
            sleep(delay)
            data = fetch(API + "/" + mid)
            if data.get("status") == "finished":
                samples = parse_result(data)
                return samples, "" if samples else "Нет результатов от точек"
        return {}, "Замер не завершён"
    except HTTPError as exc:
        return (
            {},
            "Лимит Globalping" if exc.code == 429 else f"Globalping HTTP {exc.code}",
        )
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return {}, "Нет ответа от Globalping"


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
    CREATE TABLE IF NOT EXISTS health(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, country TEXT,
      failures INTEGER DEFAULT 0, first INTEGER DEFAULT 0, opened INTEGER DEFAULT 0,
      PRIMARY KEY(sid,country));
    CREATE TABLE IF NOT EXISTS gaps(
      sid INTEGER REFERENCES servers ON DELETE CASCADE, country TEXT,
      amount INTEGER, PRIMARY KEY(sid,country));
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
        return "⚪ Нет данных"
    bad = [k for k, (ok, _) in samples.items() if not ok]
    if len(bad) == len(REGIONS):
        return "🔴 Нет ответа со всех точек"
    if bad == ["RU"] and any(samples.get(k, (0,))[0] for k in ("DE", "NL")):
        return "🟠 Из РФ нет ответа, из Европы есть"
    if bad:
        return (
            "🟠 Нет ответа из части точек"
            if len(bad) < len(samples)
            else "🟠 Нет ответа, данные неполные"
        )
    return "🟢 TCP отвечает" if len(samples) == len(REGIONS) else "🟡 Данные неполные"


def details(samples):
    lines = []
    for key, label in REGIONS.items():
        ok, ms = samples.get(key, (None, None))
        result = "нет данных" if ok is None else (f"{ms:g} мс" if ok else "нет ответа")
        lines.append(f"{label}  ·  {result}")
    return "\n".join(lines)


def record(db, sid, ts, samples, issue=""):
    """Update regional incident state and queue notifications in one transaction."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = current(db, sid)
        if not row or row["last"] >= ts:
            return
        notes = []
        for key, label in REGIONS.items():
            ok, ms = samples.get(key, (None, None))
            db.execute("INSERT INTO samples VALUES(?,?,?,?,?)", (sid, ts, key, ok, ms))
            gap = db.execute(
                "SELECT amount FROM gaps WHERE sid=? AND country=?", (sid, key)
            ).fetchone()
            missed = gap[0] if gap else 0
            if ok is None and samples and missed == 2:
                notes.append(f"⚪ {label} · три замера без данных от точки")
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
            notes.append("⚪ Три замера без данных. Проверь доступ к Globalping.")
        if samples and row["missing"] >= 3:
            notes.append("📡 Измерения снова поступают.")
        if issue == "Лимит Globalping":
            put(db, "pause", ts + 900)
            if row["issue"] != issue:
                notes.append("⏳ Лимит Globalping. Пауза 15 минут.")
        db.execute(
            "UPDATE servers SET last=?,due=?,issue=?,missing=?,manual=0 WHERE id=?",
            (ts, ts + setting(db, "period", 5) * 60, issue, missing, sid),
        )
        if row["manual"] or (notes and not row["muted"]):
            title = "📡 " + row["name"] + "  ·  " + stamp(ts) + " МСК"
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


def claim(db, ts):
    """Only one background worker. Reserve three tests before a request, even on failure."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM budget WHERE ts<=?", (ts - 3600,))
        if (
            setting(db, "pause") > ts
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


def summary(db, sid, since):
    lines = []
    totals = {row["country"]: row for row in db.execute(
        """SELECT country, count(*) n, count(ok) known, sum(ok) good, avg(ms) ms
           FROM samples WHERE sid=? AND ts>=? GROUP BY country""",
        (sid, since),
    )}
    for key, label in REGIONS.items():
        r = totals.get(key)
        if not r or not r["known"]:
            lines.append(f"{label}  ·  нет данных")
            continue
        percent = 100 * r["good"] / r["known"]
        avg = f" · {r['ms']:.0f} мс" if r["ms"] is not None else ""
        lines.append(
            f"{label}  ·  {percent:.1f}%{avg}\n{r['good']}/{r['known']} с ответом · без данных {r['n'] - r['known']}"
        )
    return "\n".join(lines)


def chart(db, sid):
    result = []
    for key, label in REGIONS.items():
        rows = db.execute(
            "SELECT ok,ms FROM samples WHERE sid=? AND country=? ORDER BY ts DESC LIMIT 20",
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
            "SELECT r.*, s.name FROM reports r JOIN servers s ON s.id=r.sid WHERE r.due<=?",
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
            db.execute("INSERT INTO outbox(sid,body,created) VALUES(?,?,?)", (sid, body, ts))
        if setting(db, "clean") != date:
            db.execute("DELETE FROM samples WHERE ts<?", (ts - 31 * 86400,))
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
