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
        "now": "primary",
        "accept": "success",
        "delete": "danger",
    }

    def button(text, data):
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


HOME = [("‹ Обзор", "home")]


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

    def pauses(self):
        lines = []
        for key, name in (("pause", "Globalping"), ("backup_pause", "Check-Host")):
            until = w.setting(self.db, key)
            if until > time.time() and (key == "pause" or w.backup_enabled(self.db)):
                lines.append(f"⏳ Лимит {name} до {w.stamp(until)} МСК")
        return lines

    def overview(self):
        rows = self.db.execute("SELECT * FROM servers ORDER BY id").fetchall()
        period = w.setting(self.db, "period", 5)
        lines = [
            "📡  VPN WATCH    /    Обзор",
            f"🇷🇺   🇩🇪   🇳🇱      TCP  ·  каждые {period} мин.",
        ]
        controls = []
        counts = {"ok": 0, "bad": 0, "unknown": 0}
        for row in rows:
            samples = w.latest(self.db, row)
            icon = w.status(samples).split()[0]
            if time.time() - row["last"] > period * 60 + 180:
                icon = "⚪"
            category = (
                "ok" if icon == "🟢" else "bad" if icon in ("🟠", "🔴") else "unknown"
            )
            counts[category] += 1
            suffix = "  🔕" if row["muted"] else ""
            controls.append([(f"{icon}   {row['name']}{suffix}", f"view:{row['id']}")])
        if rows:
            lines += [
                "",
                f"🟢  {counts['ok']}   ·   Все точки отвечают",
                f"🟠  {counts['bad']}   ·   Есть пропуски",
                f"⚪  {counts['unknown']}   ·   Не хватает данных",
                "",
                "Выбери сервер, чтобы увидеть задержку и историю.",
            ]
        else:
            lines += [
                "",
                "Добавь первый сервер. Достаточно IP и номера TCP-порта из Happ.",
                "",
                "Не присылай ключи или ссылку VLESS.",
            ]
        lines.extend(self.pauses())
        if len(rows) < w.MAX_SERVERS:
            controls.append([("＋ Добавить сервер", "add")])
        controls += [
            [("↻ Обновить экран", "home"), ("⚙ Настройки", "settings")],
            [("Как читать результаты", "help")],
        ]
        self.screen("\n".join(lines), controls)

    def card(self, row, note=""):
        sid = row["id"]
        samples = w.latest(self.db, row)
        lines = [f"📡  {row['name']}    /    TCP {row['port']}", ""]
        if note:
            lines.append(note)
        if row["last"]:
            lines += [
                w.status(samples),
                w.stamp(row["last"]) + " МСК",
                "",
                w.details(samples),
            ]
            if row["issue"]:
                lines.append(row["issue"])
            past = w.previous(self.db, sid, samples)
            if past:
                lines.append(past)
            if time.time() - row["last"] > w.setting(self.db, "period", 5) * 60 + 180:
                lines.append("\n⚪ Это прошлый замер. Свежих данных нет.")
        else:
            lines.append("Первый замер в очереди.")
        if row["manual"]:
            lines.append("Результат придёт отдельным сообщением.")
        lines.extend(self.pauses())
        schedule = w.report(self.db, sid)
        interval = w.REPORTS[schedule["minutes"] if schedule else 0]
        if schedule:
            lines.append("\n📬 Следующий отчёт · " + w.stamp(schedule["due"]) + " МСК")
        controls = [
            [("Проверить сейчас", f"now:{sid}"), ("↻ Обновить", f"view:{sid}")],
            [(f"📬 Интервал отчётов · {interval}", f"reports:{sid}")],
            [
                ("График", f"chart:{sid}"),
                ("🔔 Включить" if row["muted"] else "🔕 Отключить", f"mute:{sid}"),
            ],
            [("Переименовать", f"rename:{sid}"), ("Удалить", f"remove:{sid}")],
            HOME,
        ]
        if row["last"] and len(samples) < len(w.REGIONS) and not w.backup_enabled(self.db):
            controls.insert(1, [("Резерв Check-Host", "backup")])
        self.screen("\n".join(lines), controls)

    def settings(self):
        minutes = w.setting(self.db, "period", 5)
        daily = w.setting(self.db, "digest")
        backup = w.backup_enabled(self.db)
        queued = self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        servers = self.db.execute("SELECT count(*) FROM servers").fetchone()[0]
        used = (
            3
            * self.db.execute(
                "SELECT count(*) FROM budget WHERE ts>?", (time.time() - 3600,)
            ).fetchone()[0]
        )
        self.screen(
            f"⚙  Настройки\n\nИнтервал в минутах · {minutes}\n"
            f"По расписанию до {servers * 3 * 60 // minutes} тестов в час.\n"
            f"Локальный счётчик за час · {used} из {w.BUDGET}\n"
            "Резерв заполняет пропуски в результатах Globalping.\n\n"
            f"Уведомлений в очереди · {queued}\n"
            "Тревога после трёх пропусков подряд в одной стране. Время московское.",
            [
                [
                    (("✓ " if i == minutes else "") + str(i), f"period:{i}")
                    for i in w.INTERVALS
                ],
                [("Отчёт в 20:00  ·  " + ("вкл" if daily else "выкл"), "digest")],
                [("Резерв Check-Host · " + ("вкл" if backup else "выкл"), "backup")],
                HOME,
            ],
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
        if "delete" in state or "backup" in state:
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
        providers = "Globalping и Check-Host" if w.backup_enabled(self.db) else "Globalping"
        self.screen(
            f"3 / 3  ·  {d['name']}\n\n{d['ip']}  ·  TCP {d['port']}\n\n"
            f"{providers} и внешние точки получат IP и порт. Считай эти сведения публичными. "
            "Добавляй только свой сервер или сервер с разрешением владельца.",
            [[("Мой сервер · начать замеры", "accept:" + d["nonce"])], HOME],
        )

    def action(self, data, now):
        cmd, *args = data.split(":")
        if cmd == "backup_on":
            d, self.dialog = self.dialog, None
            if not d or args != [d.get("backup")] or now >= d["expires"]:
                return self.settings()
            with self.db:
                w.put(self.db, "check_host", 1)
            WAKE.set()
            return self.settings()
        if cmd == "accept":
            d = self.dialog
            if not d or args != [d.get("nonce")] or "ip" not in d:
                return self.screen("Подтверждение устарело.", [HOME])
            self.dialog = None
            try:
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
        if cmd == "backup":
            if w.backup_enabled(self.db):
                with self.db:
                    w.put(self.db, "check_host", 0)
                return self.settings()
            nonce = secrets.token_hex(8)
            self.dialog = {"backup": nonce, "expires": now + 300}
            return self.screen(
                "Резерв Check-Host\n\nЕсли у Globalping нет результата, бот запросит "
                "TCP-проверку из пропущенных стран. Подключение без ключа и оплаты.\n\n"
                "Это касается всех текущих и новых серверов. Check-Host и его точки "
                "получат IP и порт. Отчёт по ссылке может быть публичным.",
                [[("Включить резерв", "backup_on:" + nonce)], [("‹ Настройки", "settings")]],
            )
        if cmd == "add":
            self.dialog = {"expires": now + 300, "nonce": secrets.token_hex(8)}
            return self.screen(
                "1 / 3  ·  Название\n\nНапиши имя сервера, например «Амстердам 01».\n"
                "Дальше потребуются IP и порт. Не отправляй VPN-ключи.",
                [HOME],
            )
        if cmd == "help":
            return self.screen(
                "📡  Как читать результаты\n\n🟢 Есть TCP-ответ со всех трёх точек.\n"
                "🟡 Часть точек не дала данных.\n🟠 Есть пропуски TCP-ответа.\n🔴 Нет ответа со всех трёх точек.\n"
                "⚪ Нет замера или данные устарели.\n\n"
                "Если ответ пропал только из России, возможна проблема на маршруте. "
                "Это не доказательство блокировки. Точка Globalping может отличаться от твоего провайдера. "
                "Вход VLESS и работа туннеля не проверяются.",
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
        if cmd == "now":
            if not w.available(self.db, now):
                return self.card(row, "Ручной замер временно недоступен.")
            if row["manual"] or now - row["last"] < 120:
                return self.card(
                    row, "Замер уже в очереди или прошло меньше двух минут."
                )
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
        providers = "Globalping и Check-Host" if w.backup_enabled(db) else "Globalping"
        print(f"Публичный IP и порт будут переданы в {providers}. Только собственные серверы.")
        name = input("Название > ")
        ip, port = w.endpoint(input("IP и TCP-порт через пробел > "))
        if input(f"Подтверждаю отправку в {providers} (да) > ").strip().lower() == "да":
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
                {"command": "start", "description": "Обзор серверов"},
                {"command": "status", "description": "Последние измерения"},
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
    thread = threading.Thread(target=scheduler, args=(path,), daemon=True)
    thread.start()
    offset = w.setting(db, "offset")
    print("VPN-Watch запущен. Откройте /start в личном чате.", flush=True)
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
