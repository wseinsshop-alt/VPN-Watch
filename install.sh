#!/usr/bin/env bash
# VPN-Watch • Ubuntu 22.04/24.04 or Debian 12+ with systemd
set -Eeuo pipefail
umask 077
sea='' sky='' reset=''
if [[ -t 1 && ${TERM:-dumb} != dumb && ! -v NO_COLOR ]]; then
  sea=$'\033[1;36m' sky=$'\033[1;34m' reset=$'\033[0m'
  if [[ $TERM == *256color* ]]; then sea=$'\033[38;5;86m' sky=$'\033[38;5;111m'; fi
fi
printf '\n%s' "$sea"
printf '%s\n' '  █  █ █▀▀▄ █▄  █    ▄      ▄' '  █  █ █▄▄▀ █ ▀▄█  ▄██▄   ▄██▄' '  ▀▄▄▀ █    █   █ ▀▀  ▀▄▄▀   ▀▀'
printf '  %sVPN WATCH%s    /    Telegram  +  Globalping\n\n' "$sky" "$reset"
steps=('Подготовка системы' 'Загрузка и проверка кода' 'Подключение Telegram' 'Запуск службы')
step() {
  printf '\n  %s%02d / 04%s  %s\n' "$sea" "$1" "$reset" "${steps[$1-1]}"
}
finish() {
  printf '\n  Откройте /start в личном чате с ботом.\n'
  printf '  Журнал   sudo journalctl -u vpn-watch -n 40 -f\n'
  printf '  Данные   /var/lib/vpn-watch\n\n'
}
case "$#:$*" in
  1:--preview) echo '  ПРЕДПРОСМОТР · без изменений'; for i in 1 2 3 4; do step "$i"; done; finish; exit 0 ;;
  1:--help|1:-h) echo 'sudo bash install.sh [--configure] · bash install.sh --preview'; exit 0 ;;
  0:|1:--configure) ;;
  *) exit 2 ;;
esac
[[ $EUID == 0 && -d /run/systemd/system ]] || { echo 'Нужны root и systemd.'; exit 1; }
exec 9>/run/vpn-watch-install.lock
flock -n 9 || { echo 'Установщик уже работает.'; exit 1; }
app=/opt/vpn-watch
data=/var/lib/vpn-watch
conf=/etc/vpn-watch.json
unit=/etc/systemd/system/vpn-watch.service
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
step 1
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
apt-get update -qq
apt-get install -y -qq curl ca-certificates python3
python3 -c 'import ssl,sqlite3,sys; sys.exit(0 if sys.version_info >= (3,10) else "Требуется Python 3.10+")'
step 2
curl -fsSL --retry 3 https://codeload.github.com/wseinsshop-alt/VPN-Watch/tar.gz/refs/heads/main -o "$temp/src.tgz"
mkdir "$temp/src"
tar -xzf "$temp/src.tgz" --strip-components=1 -C "$temp/src"
source_dir="$temp/src"
(cd "$source_dir" && python3 -B -m unittest -q test_watch)
if ! id vpn-watch >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin vpn-watch
fi
install -d -m 700 -o vpn-watch -g vpn-watch "$data"
install -d -m 755 "$app"
step 3
if [[ ! -s $conf || ${1:-} == --configure ]]; then
  python3 -c '
import getpass,json,re,sys
token=getpass.getpass("  Токен BotFather (скрыт) › ").strip()
owner=input("  Числовой Telegram ID › ").strip()
if not re.fullmatch(r"[0-9]{1,18}:[a-zA-Z0-9_-]{20,}",token) or not re.fullmatch(r"[1-9][0-9]{0,17}",owner):
    sys.exit("Проверьте токен и ID.")
with open(sys.argv[1],"w") as f: json.dump({"bot_token":token,"owner_id":owner},f)
' "$temp/config" </dev/tty
else
  echo '  Используется сохранённая конфигурация.'
fi
cat > "$temp/unit" <<'UNIT'
[Unit]
Description=VPN-Watch Telegram monitor
After=network-online.target
Wants=network-online.target
[Service]
User=vpn-watch
Group=vpn-watch
WorkingDirectory=/opt/vpn-watch
Environment=WATCH_CONFIG=/etc/vpn-watch.json
Environment=WATCH_DATA=/var/lib/vpn-watch
ExecStart=/usr/bin/python3 -Bu /opt/vpn-watch/main.py
Restart=on-failure
RestartSec=10
TimeoutStopSec=45
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/vpn-watch
[Install]
WantedBy=multi-user.target
UNIT
step 4
files=("$app/main.py" "$app/watch.py" "$conf" "$unit")
for file in "${files[@]}"; do
  if [[ -f $file ]]; then cp -p "$file" "$temp/${file##*/}.old"; fi
done
active=0
if systemctl is-active --quiet vpn-watch; then active=1; fi
rollback() {
  trap - ERR
  systemctl stop vpn-watch || true
  for file in "${files[@]}"; do
    if [[ -f "$temp/${file##*/}.old" ]]; then cp -p "$temp/${file##*/}.old" "$file"; else rm -f -- "$file"; fi
  done
  systemctl daemon-reload
  if (( active )); then systemctl start vpn-watch; fi
  echo 'Не удалось запустить обновление. Проверьте journalctl -u vpn-watch.' >&2
  exit 1
}
trap rollback ERR
if (( active )); then systemctl stop vpn-watch; fi
install -m 644 "$source_dir/main.py" "$source_dir/watch.py" "$app/"
if [[ -f $temp/config ]]; then install -m 640 -g vpn-watch "$temp/config" "$conf"; fi
install -m 644 "$temp/unit" "$unit"
systemctl daemon-reload
systemctl start vpn-watch
sleep 3
systemctl is-active --quiet vpn-watch
systemctl enable vpn-watch
trap - ERR
printf '\n  %s✓%s  Служба vpn-watch запущена\n' "$sea" "$reset"
finish
