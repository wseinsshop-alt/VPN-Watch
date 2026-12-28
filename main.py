"""VPN-Watch • Telegram interface and scheduler. Python 3.10+."""

import html
import http.client
import json
import logging
import os
import re
import secrets
import signal
import sqlite3
import threading
import time
from pathlib import Path
from urllib.error import HTTPError

import watch as w

LOG = logging.getLogger("vpnwatch")
SERVICE_ERRORS = (
    OSError,
    http.client.HTTPException,
    sqlite3.Error,
    ValueError,
    RuntimeError,
    TypeError,
    KeyError,
    AttributeError,
    OverflowError,
)

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv("WATCH_DATA", ROOT / "data"))
STOP = threading.Event()
WAKE = threading.Event()


def credentials():
    path = Path(os.getenv("WATCH_CONFIG", ROOT / "config.json"))
    cfg = {}
    if not (os.getenv("BOT_TOKEN") and os.getenv("OWNER_ID")) and path.is_file():
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    token = str(os.getenv("BOT_TOKEN") or cfg.get("bot_token", "")).strip()
    owner = str(os.getenv("OWNER_ID") or cfg.get("owner_id", "")).strip()
    if not re.fullmatch(r"[0-9]{1,18}:[\w-]{20,}", token, re.ASCII) or not re.fullmatch(
        r"[1-9]\d{0,17}", owner
    ):
        raise ValueError
    return token, int(owner)


class Telegram:
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot" + token + "/"

    def __call__(self, method, **params):
        payload = w.request(self.base + method, params, timeout=35)
        if not payload.get("ok"):
            raise RuntimeError("Telegram API")
        return payload["result"]


def keyboard(rows):
    colors = {
        "add": "primary",
        "history": "primary",
        "view": "primary",
        "now": "primary",
        "accept": "success",
        "delete": "danger",
    }

    def button(text, data):
        if data.startswith("reportlink:") and w.valid_id(data.partition(":")[2]):
            return {"text": text, "url": w.CHECK_HOST + "/check-report/" + data.partition(":")[2]}
        item = {"text": text, "callback_data": data}
        style = colors.get(data.partition(":")[0])
        if style:
            item["style"] = style
        return item

    return {
        "inline_keyboard": [[button(text, data) for text, data in row] for row in rows]
    }


def formatted(text):
    title, _, rest = text.partition("\n")
    return ("<b>" + html.escape(title) + "</b>\n" + html.escape(rest)).rstrip()


HOME = [("‹ Мои серверы", "home")]


class Bot:
    def __init__(self, db, tg, owner):
        self.db = db
        self.tg = tg
        self.owner = owner
        self.dialog = None
        self.last = None

    def screen(self, text, rows):
        params = {
            "chat_id": self.owner,
            "text": formatted(text),
            "parse_mode": "HTML",
            "reply_markup": keyboard(rows),
            "link_preview_options": {"is_disabled": True},
        }
        if self.last:
            try:
                self.tg("editMessageText", message_id=self.last, **params)
                return
            except HTTPError as exc:
                if exc.code != 400:
                    raise
                if b"message is not modified" in exc.read(4096):
                    return
        self.last = self.tg("sendMessage", **params)["message_id"]

    def deliver(self):
        ts = int(time.time())
        if w.setting(self.db, "telegram_after") > ts:
            return
        alerts = self.db.execute(
            """SELECT o.*, coalesce(r.attempts,0) attempts FROM outbox o
            LEFT JOIN delivery_retry r ON o.id=r.id
            WHERE coalesce(r.due,0)<=? ORDER BY o.id LIMIT 5""", (ts,)
        ).fetchall()
        for alert in alerts:
            try:
                self.tg(
                    "sendMessage",
                    chat_id=self.owner,
                    text=formatted(alert["body"]),
                    parse_mode="HTML",
                )
            except SERVICE_ERRORS as exc:
                attempts = alert["attempts"] + 1
                delay = min(3600, 15 * 2 ** min(attempts, 7))
                limited = isinstance(exc, HTTPError) and exc.code == 429
                if limited:
                    delay = max(delay, 60)
                    try:
                        retry = json.loads(exc.read(4096))["parameters"]["retry_after"]
                        if type(retry) is int and 0 < retry < 2**31:
                            delay = max(delay, retry)
                    except SERVICE_ERRORS:
                        pass
                due = int(time.time()) + delay
                with self.db:
                    self.db.execute(
                        """INSERT OR REPLACE INTO delivery_retry(id,attempts,due)
                        SELECT id,?,? FROM outbox WHERE id=?""",
                        (attempts, due, alert["id"]),
                    )
                    if limited:
                        w.put(self.db, "telegram_after", due)
                LOG.warning("Уведомление отложено на %d с (%s)", delay, type(exc).__name__)
                # A rejected message should not block unrelated alerts. For a service
                # outage avoid a burst of additional requests in this poll.
                if isinstance(exc, HTTPError) and exc.code == 400:
                    continue
                break
            with self.db:
                self.db.execute("DELETE FROM outbox WHERE id=?", (alert["id"],))

    def timing(self):
        paused = w.setting(self.db, "backup_pause")
        if paused > time.time():
            return f"⏳ Лимит Check-Host до {w.stamp(paused)} МСК"
        return ""

    def overview(self, focus=False, now=None):
        now = time.time() if now is None else now
        rows = self.db.execute("SELECT * FROM servers ORDER BY id").fetchall()
        period = w.setting(self.db, "period", 5)
        lines = ["Мои серверы", f"Check-Host  ·  каждые {period} мин  ·  МСК"]
        controls = []
        if not rows:
            lines += ["", "Добавь свой сервер, чтобы увидеть задержку из России, Германии и Нидерландов.",
                      "", "Понадобятся только публичный IP и порт. Не отправляй VPN-ключи."]
        healthy = 0
        cutoff = w.setting(self.db, "check_host_v2")
        for row in rows:
            samples = w.latest(self.db, row)
            label = w.status(samples)
            if not row["last"]:
                label = "⏳ Первая проверка в очереди"
            elif now - row["last"] > period * 60 + 180 or row["last"] < cutoff:
                label = "⚪ Результат устарел"
            icon, info = label.split(" ", 1)
            if icon == "🟢":
                healthy += 1
                if focus:
                    continue
            name = row["name"] + ("  🔕" if row["muted"] else "")
            when = w.stamp(row["last"]) if row["last"] else ""
            lines.extend(["", f"{icon}  {name}    {when}".rstrip(), info])
            controls.append([(f"{icon}  {name}  ›", f"view:{row['id']}")])
        if rows:
            lines.insert(1, f"Доступны из всех стран · {healthy}/{len(rows)}")
            if focus and healthy == len(rows):
                lines.extend(["", "Все серверы отвечают."])
            controls.append([("Все серверы" if focus else f"Требуют внимания · {len(rows)-healthy}",
                              "home" if focus else "focus")])
        if self.timing():
            lines.extend(["", self.timing()])
        if len(rows) < w.MAX_SERVERS:
            controls.append([("＋ Добавить сервер", "add")])
        controls += [[("Настройки", "settings"), ("Как это работает", "help")],
                     [("↻ Обновить список", "focus" if focus else "home")]]
        self.screen("\n".join(lines), controls)

    def card(self, row, note=""):
        sid = row["id"]
        samples = w.latest(self.db, row)
        lines = [row["name"] + f"  ·  TCP {row['port']}"]
        if note:
            lines.extend(["", note])
        if row["last"]:
            old = time.time() - row["last"] > w.setting(self.db, "period", 5) * 60 + 180
            legacy = row["last"] < w.setting(self.db, "check_host_v2")
            lines += ["", "⚪ Результат устарел" if old or legacy else w.status(samples),
                      f"Последняя проверка · {w.stamp(row['last'])} МСК", "", w.details(samples)]
            if row["issue"] and not legacy:
                lines.extend(["", row["issue"]])
            past = w.previous(self.db, sid, samples)
            if past:
                lines.append(past)
        else:
            lines.extend(["", "⏳ Первая проверка в очереди"])
        if row["manual"]:
            lines.append("Результат придёт отдельным сообщением.")
        if self.timing():
            lines.append(self.timing())
        schedule = w.report(self.db, sid)
        interval = w.REPORTS.get(schedule["minutes"] if schedule else 0, "Выкл.")
        if schedule:
            lines.append("\nСледующий отчёт · " + w.stamp(schedule["due"]) + " МСК")
        controls = [
            [("Проверить сейчас", f"now:{sid}"), ("↻ Обновить", f"view:{sid}")],
            [("Статистика", f"day:{sid}"), ("График", f"chart:{sid}")],
            [("Журнал проверок", f"history:{sid}:all")],
            [(f"Отчёты · {interval}", f"reports:{sid}"),
             ("Тревоги · " + ("выкл" if row["muted"] else "вкл"), f"mute:{sid}")],
            [("Управление сервером", f"manage:{sid}")], HOME,
        ]
        jobs = self.db.execute("SELECT seq,job FROM check_reports WHERE sid=? AND ts=? ORDER BY seq",
                               (sid, row["last"]))
        links = [("Перепроверка ↗" if seq else "Check-Host ↗", "reportlink:" + job)
                 for seq, job in jobs if w.valid_id(job)]
        if links:
            controls.insert(1, links)
        self.screen("\n".join(lines), controls)

    def history(self, row, mode, cursor=0, newer=False):
        sid = row["id"]
        page, has_newer, has_older = w.history_page(self.db, sid, mode, cursor, newer)
        modes = {"all": "Все", "fail": "Сбои", "gap": "Пропуски"}
        lines = [f"{row['name']}  ·  Журнал", f"TCP {row['port']}  ·  МСК  ·  задержка в мс"]
        for ts, samples in page:
            details = []
            for key, label in w.REGIONS.items():
                ok, ms = samples.get(key, (None, None))
                value = "—" if ok is None else "×" if not ok else f"{ms:g}" if ms is not None else "✓"
                details.append(label.split()[0] + " " + value)
            lines += ["", w.status(samples).split()[0] + "  " + w.stamp(ts), "    ".join(details)]
        if not page:
            lines += ["", "Подходящих проверок нет."]
        lines += ["", "× две точки не ответили  ·  — нет подтверждения"]
        buttons = [[(("✓ " if name == mode else "") + label, f"history:{sid}:{name}")
                    for name, label in modes.items()]]
        arrows = []
        if page and has_newer:
            arrows.append(("‹ Новее", f"history:{sid}:{mode}:new:{page[0][0]}"))
        if page and has_older:
            arrows.append(("Раньше ›", f"history:{sid}:{mode}:old:{page[-1][0]}"))
        if arrows:
            buttons.append(arrows)
        buttons += [[("↻ К последним", f"history:{sid}:{mode}"), ("‹ К серверу", f"view:{sid}")]]
        self.screen("\n".join(lines), buttons)

    def settings(self):
        minutes = w.setting(self.db, "period", 5)
        daily = w.setting(self.db, "digest")
        queued = self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        self.screen(
            "Настройки\n\n"
            f"Проверять каждые {minutes} мин\n"
            "Выбери интервал в минутах для всех серверов.\n\n"
            "Check-Host перепроверяет сбой с другой точки. Тревога придёт после "
            "трёх подтверждённых сбоев подряд в одной стране.\n\n"
            f"Уведомлений в очереди · {queued}",
            [[(("✓ " if i == minutes else "") + str(i), f"period:{i}") for i in w.INTERVALS],
             [("Сводка в 20:00 МСК · " + ("вкл" if daily else "выкл"), "digest")], HOME],
        )

    def handle(self, update):
        call = update.get("callback_query")
        msg = (call or {}).get("message") or update.get("message") or {}
        sender = (call or msg).get("from", {}).get("id")
        if (
            sender != self.owner
            or msg.get("chat", {}).get("type") != "private"
            or msg["chat"]["id"] != self.owner
        ):
            return
        now = int(time.time())
        if self.dialog and now >= self.dialog["expires"]:
            self.dialog = None
        if call:
            old = self.last != msg.get("message_id")
            try:
                self.tg(
                    "answerCallbackQuery",
                    callback_query_id=call["id"],
                    text="Открой /start для нового меню." if old else "",
                )
            except SERVICE_ERRORS:
                LOG.debug("Callback expired")
            if old:
                return
            return self.action(call.get("data", ""), now)
        self.last = None
        text = msg.get("text", "").strip()
        if text in ("/settings", "/help"):
            return self.action(text[1:], now)
        if text in ("/start", "/status", "/cancel") or not self.dialog:
            self.dialog = None
            return self.overview()
        state = self.dialog
        if "rename" in state:
            name = " ".join(text.split())
            if not 1 <= len(name) <= 32 or "://" in name:
                return self.screen("Укажи название до 32 символов.", [HOME])
            with self.db:
                self.db.execute(
                    "UPDATE servers SET name=? WHERE id=?", (name, state["rename"])
                )
            self.dialog = None
            return self.overview()
        if "delete" in state:
            self.dialog = None
            return self.overview()
        if "name" not in state:
            if not 1 <= len(text) <= 32 or "://" in text:
                return self.screen(
                    "Укажи короткое название до 32 символов. Ссылки и ключи не нужны.",
                    [HOME],
                )
            state["name"] = " ".join(text.split())
            return self.screen(
                "2 / 3  ·  Адрес\n\nПришли IP или IP:порт. Без порта предложу 443.\n"
                "Если порт другой, укажи его как в Happ. Ключи не нужны.\n\n"
                "Сообщение пройдёт через Telegram. Чтобы не передавать IP в Telegram, добавь его в консоли VPS.",
                [HOME],
            )
        if "ip" in state:
            return self.confirm()
        try:
            state["ip"], state["port"] = w.endpoint(text)
        except ValueError:
            return self.screen(
                "Проверь публичный IP и порт. Ссылки не принимаются.",
                [HOME],
            )
        return self.confirm()

    def confirm(self):
        d = self.dialog
        title = "Изменить адрес" if "edit" in d else "3 / 3"
        detail = "Старые проверки останутся в архиве. " if "edit" in d else ""
        self.screen(
            f"{title}  ·  {d['name']}\n\n{d['ip']}  ·  TCP {d['port']}\n\n{detail}"
            "Check-Host и его точки получат IP и порт. Отчёт может быть публичным. "
            "Добавляй только свой сервер или сервер с разрешением владельца.",
            [[("Мой сервер · начать замеры", "accept:" + d["nonce"])], HOME],
        )

    def action(self, data, now):
        cmd, *args = data.split(":")
        if cmd == "accept":
            d = self.dialog
            if not d or args != [d.get("nonce")] or "ip" not in d or now >= d["expires"]:
                return self.screen("Подтверждение устарело.", [HOME])
            self.dialog = None
            try:
                if "edit" in d:
                    sid = d["edit"]
                    w.change_endpoint(self.db, sid, d["ip"], d["port"], now)
                else:
                    sid = w.add(self.db, d["name"], d["ip"], d["port"], notify=True)
            except ValueError as exc:
                return self.screen(str(exc), [HOME])
            WAKE.set()
            return self.card(w.current(self.db, sid))
        if cmd == "delete":
            d = self.dialog
            if d and "delete" in d and args == [d["nonce"]]:
                with self.db:
                    self.db.execute("DELETE FROM servers WHERE id=?", (d["delete"],))
            self.dialog = None
            return self.overview()
        self.dialog = None
        if cmd in ("home", "focus"):
            return self.overview(cmd == "focus", now)
        if cmd == "add":
            self.dialog = {"expires": now + 300, "nonce": secrets.token_hex(8)}
            return self.screen(
                "1 / 3  ·  Название\n\nНапиши имя сервера, например «Амстердам 01».\n"
                "Дальше потребуются IP и порт. Не отправляй VPN-ключи.",
                [HOME],
            )
        if cmd == "help":
            return self.screen(
                "Как читать проверку\n\n"
                "🟢 Порт отвечает из всех стран.\n"
                "🟡 Есть ответы, но часть результатов не подтверждена.\n"
                "🟠 Две точки в одной стране не подключились.\n"
                "🔴 Связи нет с двух точек в каждой стране.\n"
                "⚪ Нет свежих результатов.\n\n"
                "Задержка измеряется от точки Check-Host, не от твоего устройства. "
                "VPN может работать у тебя даже при сбое в отдельной стране.\n\n"
                "«Проверить сейчас» запускает замер. «Обновить» показывает сохранённые результаты.",
                [HOME],
            )
        if cmd in ("settings", "period", "digest"):
            with self.db:
                if cmd == "period" and args and args[0] in map(str, w.INTERVALS):
                    period = int(args[0])
                    w.put(self.db, "period", period)
                    self.db.execute(
                        "UPDATE servers SET due=last+? WHERE manual=0", (period * 60,)
                    )
                if cmd == "digest":
                    w.put(self.db, "digest", 1 - w.setting(self.db, "digest"))
            WAKE.set()
            return self.settings()
        if not args or not args[0].isdigit() or len(args[0]) > 18:
            return self.overview()
        sid = int(args[0])
        row = w.current(self.db, sid)
        if not row:
            return self.overview()
        back = [[("‹ " + row["name"], f"view:{sid}")]]
        if cmd == "history":
            if not re.fullmatch(r"history:[0-9]{1,18}:(all|fail|gap)(?::(old|new):[0-9]{1,18})?", data):
                return self.card(row, "Откройте журнал заново.")
            return self.history(row, args[1], int(args[3]) if len(args) == 4 else 0,
                                len(args) == 4 and args[2] == "new")
        if cmd in ("day", "stats"):
            periods = {"1h": (3600, "час"), "1": (86400, "24 часа"),
                       "7": (604800, "7 дней"), "30": (2592000, "30 дней")}
            selected = args[1] if len(args) == 2 and args[1] in periods else "1"
            seconds, label = periods[selected]
            choices = [(("✓ " if key == selected else "") + value[1], f"stats:{sid}:{key}")
                       for key, value in periods.items()]
            return self.screen(row["name"] + "  ·  за " + label + "\n\n" +
                               w.summary(self.db, sid, now - seconds) +
                               "\n\nВ проценты входят только подтверждённые результаты.",
                               [choices[:2], choices[2:], [("Журнал проверок", f"history:{sid}:all")], *back])
        if cmd == "manage":
            controls = [[("Изменить IP и порт", f"endpoint:{sid}")],
                        [("Переименовать", f"rename:{sid}")]]
            if w.past_endpoint(self.db, sid):
                controls.append([("Архив проверок", f"archive:{sid}")])
            return self.screen(f"{row['name']} · TCP {row['port']}\n\nИзменения затронут только мониторинг. "
                               "При смене адреса или порта статистика начнётся заново.",
                               controls + [[("Убрать из мониторинга", f"remove:{sid}")], *back])
        if cmd == "endpoint":
            self.dialog = {"edit": sid, "name": row["name"], "nonce": secrets.token_hex(8),
                           "expires": now + 300}
            return self.screen("Изменить IP и порт\n\nВведи публичный IP и порт через двоеточие "
                               "или пробел. Адрес получит Telegram. Ключи и подписка не нужны.", back)
        if cmd == "archive":
            before = int(args[1]) if len(args) == 2 and args[1].isdigit() and len(args[1]) <= 18 else 2**63 - 1
            archived = w.past_endpoint(self.db, sid, before)
            if not archived:
                return self.card(row, "Архив пуст.")
            end = archived["until_ts"]
            older = w.past_endpoint(self.db, sid, end)
            controls = [[("Ещё раньше", f"archive:{sid}:{end}")]] if older else []
            return self.screen(f"Архив · {row['name']} · TCP {archived['port']}\n"
                               f"До {w.stamp(end)} МСК\n\n" +
                               w.summary(self.db, sid, older["until_ts"] if older else 0, end),
                               controls + [[("‹ Управление", f"manage:{sid}")], *back])
        if cmd == "rename":
            self.dialog = {"rename": sid, "expires": now + 300}
            return self.screen(
                "Новое название\n\nПришли до 32 символов. История сохранится.", back
            )
        if cmd == "remove":
            self.dialog = {
                "delete": sid,
                "nonce": secrets.token_hex(8),
                "expires": now + 120,
            }
            return self.screen(
                "Удалить «"
                + row["name"]
                + "» и локальную историю? Уже начатый замер может завершиться.",
                [[("Да, удалить", "delete:" + self.dialog["nonce"])], *back],
            )
        if cmd == "reports":
            if len(args) == 2 and args[1] in map(str, w.REPORTS):
                minutes = int(args[1])
                w.set_report(self.db, sid, minutes, now)
                return self.card(row, "Отчёты отключены." if not minutes else "Интервал сохранён.")
            schedule = w.report(self.db, sid)
            active = schedule["minutes"] if schedule else 0
            choices = [(("✓ " if value == active else "") + label, f"reports:{sid}:{value}")
                       for value, label in w.REPORTS.items()]
            return self.screen(
                f"📬  {row['name']}\n\nКак часто присылать отчёт?\n"
                "Первый придёт через выбранный интервал. Частота проверок и тревоги не изменятся.\n\n"
                f"Сейчас проверяем каждые {w.setting(self.db, 'period', 5)} мин. "
                "Если выбрать интервал короче, часть отчётов может прийти без данных.",
                [choices[i:i+2] for i in range(0, len(choices), 2)] + back,
            )
        if cmd == "chart":
            return self.screen(
                f"📈  {row['name']}\n\n"
                + w.chart(self.db, sid)
                + "\n\nПоследние 20 замеров, новые справа.\n▁ до 40 мс · █ от 280 мс\n× нет ответа · точка — нет данных",
                back,
            )
        if cmd == "mute":
            with self.db:
                self.db.execute("UPDATE servers SET muted=1-muted WHERE id=?", (sid,))
            return self.card(w.current(self.db, sid), "Тревоги включены." if row["muted"] else "Тревоги отключены.")
        if cmd == "now":
            if not w.available(self.db, now):
                return self.card(row, "Ручной замер временно недоступен.")
            if row["manual"]:
                return self.card(row, "Проверка уже в очереди.")
            if now - row["last"] < 120:
                wait = 120 - (now - row["last"])
                return self.card(row, f"Следующая ручная проверка через {wait} с.")
            with self.db:
                self.db.execute("UPDATE servers SET manual=1,due=0 WHERE id=?", (sid,))
            WAKE.set()
        return self.card(w.current(self.db, sid))


def scheduler(path):
    # Reconnect even when the initial connection fails (e.g. transient database lock).
    while not STOP.is_set():
        try:
            scheduler_session(path)
        except Exception as exc:
            LOG.error("Перезапуск планировщика через 15 секунд (%s)", type(exc).__name__)
            STOP.wait(15)


def scheduler_session(path):
    db = w.connect(path)
    try:
        while not STOP.is_set():
            try:
                ts = int(time.time())
                try:
                    w.maintenance(db, ts)
                except (ArithmeticError, ValueError, TypeError, KeyError) as exc:
                    LOG.error("Ошибка подготовки отчёта (%s)", type(exc).__name__)
                row = w.claim(db, ts)
                if row:
                    w.run_check(db, row, ts)
                    continue
            except SERVICE_ERRORS as exc:
                LOG.error("Замер не завершён (%s)", type(exc).__name__)
            WAKE.wait(5)
            WAKE.clear()
    finally:
        db.close()


def run():
    import argparse

    parser = argparse.ArgumentParser(description="VPN-Watch")
    parser.add_argument(
        "--add", action="store_true", help="Добавить свой сервер локально без Telegram"
    )
    args = parser.parse_args()
    if hasattr(os, "umask"):
        os.umask(0o077)
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / "watch.db"
    db = w.connect(path)
    if args.add:
        print("Публичный IP и порт будут переданы в Check-Host. Только собственные серверы.")
        name = input("Название > ")
        ip, port = w.endpoint(input("IP и TCP-порт через пробел > "))
        if input("Подтверждаю отправку в Check-Host (да) > ").strip().lower() == "да":
            w.add(db, name, ip, port)
            print("Добавлено.")
        return
    token, owner = credentials()
    tg = Telegram(token)
    bot = Bot(db, tg, owner)

    def shutdown(*_):
        STOP.set()
        WAKE.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    # Discard a saved update offset only when switching to a different bot.
    bot_id = int(token.partition(":")[0])
    with db:
        if w.setting(db, "bot_id") != bot_id:
            w.put(db, "offset", 0)
            w.put(db, "bot_id", bot_id)
    try:
        tg(
            "setMyCommands",
            commands=[
                {"command": "start", "description": "Мои серверы"},
                {"command": "status", "description": "Последние измерения"},
                {"command": "settings", "description": "Настройки проверок"},
                {"command": "help", "description": "Что значат результаты"},
                {"command": "cancel", "description": "Отменить ввод"},
            ],
        )
    except HTTPError as exc:
        if exc.code in (401, 404):
            raise SystemExit(
                "Telegram отклонил токен. Проверьте конфигурацию."
            ) from None
        LOG.warning("Команды недоступны, Telegram HTTP %s", exc.code)
    except SERVICE_ERRORS:
        LOG.warning("Не удалось обновить команды Telegram.")
    # Fresh provider results after upgrading. Preserve history and existing schedules.
    if not w.setting(db, "check_host_diagnostics"):
        with db:
            db.execute("UPDATE servers SET due=min(due, last+120)")
            if not w.setting(db, "check_host_v2"):
                w.put(db, "check_host_v2", int(time.time()))
            w.put(db, "check_host_diagnostics", 1)
    offset = w.setting(db, "offset")
    rows = db.execute("SELECT * FROM servers ORDER BY id").fetchall()
    print(f"VPN-Watch 2.1 · Check-Host · серверов {len(rows)} · бот запущен. Откройте /start.", flush=True)
    for row in rows:
        if row["last"] and row["last"] >= w.setting(db, "check_host_v2"):
            print("Последняя сохранённая проверка", flush=True)
            print(w.console_result(row["last"], row["port"], w.latest(db, row), row["issue"]), flush=True)
    thread = threading.Thread(target=scheduler, args=(path,), daemon=True)
    thread.start()
    try:
        while not STOP.is_set():
            try:
                bot.deliver()
                updates = tg(
                    "getUpdates",
                    offset=offset,
                    timeout=8,
                    allowed_updates=["message", "callback_query"],
                )
                if not isinstance(updates, list):
                    raise ValueError("Telegram update list")
                for update in updates:
                    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                        LOG.warning("Telegram вернул некорректное обновление")
                        continue
                    try:
                        bot.handle(update)
                    except Exception as exc:
                        # Skip a single malformed event instead of replaying it on restart.
                        LOG.warning(
                            "Не удалось обработать сообщение (%s)", type(exc).__name__
                        )
                    offset = update["update_id"] + 1
                    with db:
                        w.put(db, "offset", offset)
            except HTTPError as exc:
                LOG.error(
                    "Telegram HTTP %d. Проверьте токен, ID владельца и отсутствие второго экземпляра.",
                    exc.code,
                )
                STOP.wait(15)
            except SERVICE_ERRORS as exc:
                LOG.error("Ошибка связи с Telegram (%s)", type(exc).__name__)
                STOP.wait(10)
    finally:
        shutdown()
        thread.join(timeout=3)
        db.close()


if __name__ == "__main__":
    try:
        run()
    except (sqlite3.Error, OSError) as exc:
        raise SystemExit(
            f"Ошибка хранилища ({type(exc).__name__}). Проверьте конфиг, права записи в WATCH_DATA и свободное место."
        ) from None
    except (ValueError, TypeError, AttributeError):
        raise SystemExit(
            "Проверьте config.json, токен, числовой ID владельца и параметры сервера."
        ) from None
