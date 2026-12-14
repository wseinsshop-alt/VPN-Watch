#!/usr/bin/env bash
# VPN-Watch • Ubuntu 22.04/24.04 or Debian 12+ with systemd
set -Eeuo pipefail
umask 077
accent='' second='' bold='' green='' red='' reset=''
if [[ -t 1 && -t 2 && ${TERM:-dumb} != dumb && ! -v NO_COLOR ]]; then
  accent=$'\033[1;36m' second=$'\033[1;34m'
  if [[ $TERM == *256color* || ${COLORTERM:-} == truecolor ]]; then
    accent=$'\033[38;5;86m' second=$'\033[38;5;111m'
  fi
  bold=$'\033[1m' green=$'\033[1;32m' red=$'\033[1;31m' reset=$'\033[0m'
fi

phases=(
  'Подготовка VPS'
  'Проверка кода'
  'Доступ к боту'
  'Запуск VPN-Watch'
)
hints=(
  'Python и сертификаты'
  'Загрузка и тесты'
  'Токен и Telegram ID'
  'Служба systemd'
)

# Keep the installer self-contained for downloads and SSH sessions.
ui_width=${COLUMNS:-}
if [[ -z $ui_width && -t 1 ]] && ui_size=$(stty size 2>/dev/null <&1); then
  ui_width=${ui_size##* }
fi
if [[ $ui_width =~ ^[0-9]{1,4}$ ]] && (( 10#$ui_width > 0 )); then
  ui_width=$((10#$ui_width))
else
  ui_width=80
fi

banner() {
  printf '\n'
  if (( ui_width >= 60 )); then
    printf '  %s%s %s%s%s\n' "$accent" '█  █ █▀▀▄ █▄  █' "$second" '   ▄      ▄' "$reset"
    printf '  %s%s %s%s%s\n' "$accent" '█  █ █▄▄▀ █ ▀▄█' "$second" ' ▄██▄   ▄██▄' "$reset"
    printf '  %s%s %s%s%s\n' "$accent" '▀▄▄▀ █    █   █' "$second" '▀▀  ▀▄▄▀   ▀▀' "$reset"
    printf '  %s%s%s   /   %s\n' "$bold" 'VPN-Watch' "$reset" 'Telegram × Check-Host'
    printf '  %s%s%s   ·   %s\n' "$second" "$1" "$reset" 'Python 3.10+  ·  SQLite'
  else
    printf '  %s%s%s' "$accent" 'VPN-Watch' "$reset"
    if (( ui_width < 32 )); then printf '\n  '; else printf '  ·  '; fi
    printf '%s%s%s\n' "$second" "$1" "$reset"
  fi
}

section() {
  printf '\n  %s◆%s  %s%s%s\n' "$accent" "$reset" "$bold" "$1" "$reset"
}

# The preview is a plan. The progress bar is for the running installer only.
preview_plan() {
  local LC_ALL=C.UTF-8 i total=${#phases[@]}
  section 'План установки'
  for ((i=0; i<total; i++)); do
    printf '  %s%02d/%02d%s  %s' "$accent" "$((i+1))" "$total" "$reset" "${phases[i]}"
    if (( ui_width >= 60 )); then
      printf '%*s%s│%s  %s' "$((22-${#phases[i]}))" '' "$second" "$reset" "${hints[i]}"
    fi
    printf '\n'
  done
}

stage() {
  local LC_ALL=C.UTF-8 i total=${#phases[@]}
  printf '\n  %s%02d/%02d%s  %s%s%s' "$accent" "$1" "$total" "$reset" "$bold" "${phases[$1-1]}" "$reset"
  if (( ui_width >= 48 )); then
    printf '%*s%s' "$((22-${#phases[$1-1]}))" '' "$second"
    for ((i=1; i<=total; i++)); do
      if (( i <= $1 )); then printf '━━'; else printf '┄┄'; fi
    done
    printf '%s' "$reset"
  fi
  printf '\n'
}

fail() {
  printf '\n  %s×%s  %s\n\n' "$red" "$reset" "$1" >&2
  exit 1
}

commands() {
  section 'Управление на VPS'
  printf '  %s\n' 'sudo systemctl status vpn-watch --no-pager' \
    'sudo journalctl -u vpn-watch -n 30 -f'
  printf '\n'
}

next_steps() {
  section 'После установки'
  printf '  Откройте /start в чате.\n  Добавьте сервер в меню.\n'
  printf '  Данные  /var/lib/vpn-watch\n'
  commands
}

case "$#:${1:-}" in
  1:--preview)
    banner 'ПРЕДПРОСМОТР'
    printf '  Без изменений на сервере.\n'
    preview_plan
    next_steps
    exit 0 ;;
  1:--help|1:-h)
    printf '%s\n' 'VPN-Watch  /  Telegram × Check-Host' \
      '  sudo bash install.sh               Установка или обновление' \
      '  sudo bash install.sh --configure   Изменить токен и ID' \
      '  bash install.sh --preview          Показать план без установки' \
      '  NO_COLOR=1                         Отключить цвет'
    exit 0 ;;
  0:|1:--configure) ;;
  *) fail 'Проверьте параметры. См. bash install.sh --help.' ;;
esac
mode='УСТАНОВКА'
if [[ ${1:-} == --configure ]]; then mode='НАСТРОЙКА'
elif [[ -f /etc/systemd/system/vpn-watch.service ]]; then mode='ОБНОВЛЕНИЕ'; fi
banner "$mode"
[[ $EUID == 0 && -d /run/systemd/system ]] || { echo 'Нужны root и systemd.'; exit 1; }
exec 9>/run/vpn-watch-install.lock
flock -n 9 || { echo 'Установщик уже работает.'; exit 1; }
app=/opt/vpn-watch
data=/var/lib/vpn-watch
conf=/etc/vpn-watch.json
unit=/etc/systemd/system/vpn-watch.service
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
stage 1
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
apt-get update -qq
apt-get install -y -qq curl ca-certificates python3
python3 -c 'import ssl,sqlite3,sys; sys.exit(0 if sys.version_info >= (3,10) else "Требуется Python 3.10+")'
stage 2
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
stage 3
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
stage 4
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
printf '\n  %s✓%s  Служба vpn-watch запущена\n' "$green" "$reset"
next_steps
