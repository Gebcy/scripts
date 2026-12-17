#!/usr/bin/env bash
# Upgrade installed Zabbix agents on CentOS 7 / CentOS Stream 9.
set -Eeuo pipefail

fail() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }
trap 'printf "Ошибка в строке %s; обновление остановлено.\n" "$LINENO" >&2' ERR

(( EUID == 0 )) || fail 'Запустите скрипт от root.'
[[ -r /etc/os-release ]] || fail 'Не найден /etc/os-release.'
# shellcheck source=/dev/null
. /etc/os-release
[[ ${ID:-} == centos ]] || fail "Поддерживается только CentOS: ${PRETTY_NAME:-unknown}"
case ${VERSION_ID:-} in
  7|7.*) family=rhel; release=7; pm=yum ;;
  9|9.*) [[ ${NAME:-} == *Stream* || ${PRETTY_NAME:-} == *Stream* ]] || fail 'Для версии 9 поддерживается только CentOS Stream.'
         family=centos; release=9; pm=dnf ;;
  *) fail "Неподдерживаемая версия: ${PRETTY_NAME:-unknown}" ;;
esac
command -v "$pm" >/dev/null || fail "Не найден $pm."
arch=$(rpm --eval '%{_arch}')
case "$release:$arch" in 7:x86_64|9:x86_64|9:aarch64) ;; *) fail "Архитектура не поддерживается скриптом: $arch" ;; esac

packages=()
services=()
active=()
for p in zabbix-agent zabbix-agent2; do
  if rpm -q "$p" >/dev/null 2>&1; then
    packages+=("$p"); services+=("$p")
    if systemctl is-active --quiet "$p"; then active+=("$p"); fi
  fi
done
((${#packages[@]})) || fail 'Установленные RPM агента не найдены; установка нового агента не выполняется.'
while IFS= read -r p; do
  if [[ $p == zabbix-agent2-plugin-* ]]; then packages+=("$p"); fi
done < <(rpm -qa --qf '%{NAME}\n')

printf 'Система: %s\nАрхитектура: %s\nТекущие пакеты:\n' "$PRETTY_NAME" "$arch"
rpm -q "${packages[@]}"
printf '\nБудут обновлены указанные пакеты и необходимые зависимости до Zabbix 8.0.\n'
printf 'Репозиторий используется только для этой операции; постоянные репозитории не меняются.\n'
[[ -r /dev/tty ]] || fail 'Нужен терминал для подтверждения.'
read -r -p 'Введите yes для продолжения: ' answer </dev/tty
[[ $answer == yes ]] || { echo 'Отменено.'; exit 0; }

base="https://repo.zabbix.com/zabbix/8.0/stable/$family/$release/$arch/"
"$pm" -y --disablerepo='zabbix*' \
  --repofrompath="hermes-zabbix-8,$base" \
  --enablerepo=hermes-zabbix-8 \
  --setopt=hermes-zabbix-8.gpgcheck=1 \
  --setopt=hermes-zabbix-8.gpgkey='https://repo.zabbix.com/RPM-GPG-KEY-ZABBIX-A14FE591 https://repo.zabbix.com/RPM-GPG-KEY-ZABBIX-B5333005' \
  update "${packages[@]}"

for p in "${packages[@]}"; do
  version=$(rpm -q --qf '%{VERSION}' "$p")
  [[ $version == 8.0.* ]] || fail "$p имеет версию $version, а не 8.0.x. Проверьте репозитории и пакетные ограничения."
done
for p in "${active[@]}"; do
  echo "Перезапуск $p..."
  systemctl restart "$p"
  systemctl is-active --quiet "$p" || fail "$p не запущен после обновления."
done
printf '\nВерсии после обновления:\n'
rpm -q "${packages[@]}"
for p in "${services[@]}"; do
  status=$(systemctl is-active "$p" || true)
  printf '%s: %s\n' "$p" "$status"
done
echo 'Проверьте поступление данных на сервер Zabbix.'
