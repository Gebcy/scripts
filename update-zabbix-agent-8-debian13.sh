#!/usr/bin/env bash
# Upgrade installed Zabbix agents on Debian 12/13 using the official repository.
set -Eeuo pipefail
fail() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }
trap 'printf "Ошибка в строке %s; обновление остановлено.\n" "$LINENO" >&2' ERR

(( EUID == 0 )) || fail 'Запустите скрипт от root.'
[[ -r /etc/os-release ]] || fail 'Не найден /etc/os-release.'
# shellcheck source=/dev/null
. /etc/os-release
[[ ${ID:-} == debian ]] || fail 'Поддерживается только Debian 12 или 13.'
case ${VERSION_ID:-} in
  12) suite=bookworm ;;
  13) suite=trixie ;;
  *) fail 'Поддерживается только Debian 12 или 13.' ;;
esac
for cmd in dpkg-query dpkg apt-get apt-cache apt-mark curl gpg systemctl; do
  command -v "$cmd" >/dev/null || fail "Не найдена команда $cmd."
done
arch=$(dpkg --print-architecture)
[[ $arch == amd64 || $arch == arm64 ]] || fail "Неподдерживаемая архитектура: $arch."

packages=(); versions=(); services=(); active=(); inactive=()
while read -r package status version; do
  [[ $status == installed ]] || continue
  package=${package%%:*}
  case "$package" in
    zabbix-agent|zabbix-agent2|zabbix-agent2-plugin-*) packages+=("$package"); versions+=("$version") ;;
  esac
done < <(dpkg-query -W -f='${binary:Package} ${db:Status-Status} ${Version}\n' 'zabbix-agent*' 2>/dev/null || true)
for service in zabbix-agent zabbix-agent2; do
  if dpkg-query -W -f='${db:Status-Status}' "$service" 2>/dev/null | grep -qx installed; then
    services+=("$service")
    if systemctl is-active --quiet "$service"; then active+=("$service"); else inactive+=("$service"); fi
  fi
done
((${#services[@]})) || fail 'Установленные пакеты Zabbix agent не найдены.'
printf 'Система: %s; архитектура: %s\n' "$PRETTY_NAME" "$arch"
dpkg-query -W "${packages[@]}"
needs_upgrade=0
for version in "${versions[@]}"; do
  version=${version#*:}
  [[ $version == 8.0.* ]] || needs_upgrade=1
done
if (( needs_upgrade == 0 )); then
  echo 'Все найденные компоненты уже версии 8.0.x. Изменения не требуются.'
  exit 0
fi
holds=$(apt-mark showhold)
for package in "${packages[@]}"; do
  if grep -Fxq "$package" <<< "$holds"; then fail "$package удерживается через apt-mark hold."; fi
done
printf '\nБудут использованы официальные пакеты Zabbix 8.0; репозиторий временный.\n'
printf 'APT может установить или обновить необходимые зависимости. Удаление пакетов запрещено.\n'
[[ -r /dev/tty ]] || fail 'Нужен терминал для подтверждения.'
read -r -p 'Продолжить и проверить транзакцию? Введите yes: ' answer </dev/tty
[[ $answer == yes ]] || { echo 'Отменено.'; exit 0; }

work=$(mktemp -d /run/zabbix-agent8.XXXXXXXX)
source_file=''
cleanup() { [[ -z $source_file ]] || rm -f -- "$source_file"; rm -rf -- "$work"; }
trap cleanup EXIT
chmod 755 "$work"
mkdir -m 700 "$work/gnupg"
export GNUPGHOME="$work/gnupg"
curl -fsSL https://repo.zabbix.com/RPM-GPG-KEY-ZABBIX-B5333005 -o "$work/key.asc"
fingerprints=$(gpg --batch --with-colons --show-keys "$work/key.asc" 2>/dev/null | awk -F: '$1=="pub" {p=1; next} $1=="fpr" && p {print $10; p=0}')
[[ $fingerprints == 4C3D6F2CC75F5146754FC374D913219AB5333005 ]] || fail 'Отпечаток ключа Zabbix не совпадает.'
gpg --batch --yes --dearmor -o "$work/key.gpg" "$work/key.asc"
chmod 644 "$work/key.gpg"
source_file=$(mktemp /etc/apt/sources.list.d/zabbix-agent8-XXXXXXXX.list)
chmod 644 "$source_file"
printf 'deb [arch=%s signed-by=%s/key.gpg] https://repo.zabbix.com/zabbix/8.0/stable/debian %s main\n' "$arch" "$work" "$suite" > "$source_file"
# Refresh only this source; retain other package lists for dependencies.
apt-get -o "Dir::Etc::sourcelist=$source_file" \
  -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 \
  -o APT::Update::Error-Mode=any update

specs=()
for package in "${packages[@]}"; do
  candidate=$(apt-cache madison "$package" | awk -F ' *\\| *' '$2 ~ /^([0-9]+:)?8[.]0[.]/ && $3 ~ /https:\/\/repo[.]zabbix[.]com\/zabbix\/8[.]0\/stable\/debian/ {print $2; exit}')
  [[ -n $candidate ]] || fail "Пакет $package версии 8.0.x не найден в официальном репозитории."
  specs+=("$package=$candidate")
done
printf '\nПредварительная проверка транзакции:\n'
apt-get -s --only-upgrade --no-remove install "${specs[@]}"
read -r -p 'Выполнить показанную транзакцию? Введите yes: ' answer </dev/tty
[[ $answer == yes ]] || { echo 'Отменено.'; exit 0; }
DEBIAN_FRONTEND=noninteractive apt-get -y --only-upgrade --no-remove -o Dpkg::Options::=--force-confold install "${specs[@]}"
for package in "${packages[@]}"; do
  version=$(dpkg-query -W -f='${Version}' "$package"); version=${version#*:}
  [[ $version == 8.0.* ]] || fail "$package имеет версию $version, а не 8.0.x."
done
for service in "${active[@]}"; do
  systemctl restart "$service"
  systemctl is-active --quiet "$service" || fail "$service не запущен после обновления."
done
for service in "${inactive[@]}"; do
  if systemctl is-active --quiet "$service"; then systemctl stop "$service"; fi
done
printf '\nВерсии после обновления:\n'
dpkg-query -W "${packages[@]}"
for service in "${services[@]}"; do printf '%s: %s\n' "$service" "$(systemctl is-active "$service" || true)"; done
echo 'Проверьте поступление данных на сервер Zabbix.'
