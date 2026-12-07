#!/bin/bash
# Раз в минуту (amura-pull.timer): есть изменения на GitHub — забираем и применяем deploy/apply.sh, итог — в систему AMURA.
set -uo pipefail
APP=/opt/amura/app
cd "$APP" || exit 1
# Репозиторий закрывается (07.12.2026): код забираем по ключу развёртывания (только чтение). Ключ создаётся здесь один раз,
# секретная часть не покидает сервер; публичная — в /opt/amura/deploy_key.pub (её показывает api.amura.kz/ops/deploy-key,
# владелец добавляет её в GitHub: Settings → Deploy keys). Пока ключ не добавлен или GitHub по ssh недоступен — https.
KEY=/etc/amura/deploy_key
export GIT_TERMINAL_PROMPT=0
if [ ! -f "$KEY" ] && command -v ssh-keygen >/dev/null; then
  install -d -m 700 /etc/amura && ssh-keygen -q -t ed25519 -N "" -C "amura-server-deploy" -f "$KEY" && chmod 600 "$KEY"
fi
VIA=""
if [ -f "$KEY" ]; then
  install -m 644 "$KEY.pub" /opt/amura/deploy_key.pub 2>/dev/null
  KH=/etc/amura/github_known_hosts     # ключ GitHub (опубликован GitHub) — без «доверять первому ответу»
  GHK="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
  printf 'github.com %s\n[ssh.github.com]:443 %s\n' "$GHK" "$GHK" > "$KH"
  SSHC="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$KH"
  for URL in git@github.com:Mussarov402/amura-shop.git ssh://git@ssh.github.com:443/Mussarov402/amura-shop.git; do
    if GIT_SSH_COMMAND="$SSHC" timeout 60 git fetch -q "$URL" +main:refs/remotes/origin/main 2>/dev/null; then
      VIA="ssh ${URL%%/Mussarov402*}"; break
    fi
  done
fi
[ -z "$VIA" ] && timeout 60 git fetch -q origin main 2>/dev/null && VIA="https"
echo "${VIA:-нет} $(date -u +%FT%TZ)" > /opt/amura/fetch.txt 2>/dev/null
[ -z "$VIA" ] && exit 0
NEW=$(git rev-parse origin/main); OLD=$(git rev-parse HEAD)
[ "$NEW" = "$OLD" ] && [ ! -f /var/lib/amura/retry ] && exit 0
# только данные сайтов (выгрузка каталога, фото, страницы сайтов, документы) — приложение читает их с диска на каждый запрос:
# забираем без apply.sh, чтобы не перезапускать систему AMURA несколько раз в день из-за выгрузки каталога
if [ ! -f /var/lib/amura/retry ] && ! git diff --name-only "$OLD" "$NEW" | grep -qvE '^(catalog\.json|prices\.bin|img/|shop/|retail/|opt/|docs/|cards/|motion/|index\.html$|[^/]*\.md$)'; then
  git reset -q --hard origin/main
  exit 0
fi
git reset -q --hard origin/main
python3 deploy/report.py hello >/dev/null 2>&1 || true        # пока ключ сервера не закреплён в репозитории
if OUT=$(bash deploy/apply.sh 2>&1); then
  rm -f /var/lib/amura/retry
  python3 deploy/report.py send ok "применено ${NEW:0:7}: $(echo "$OUT" | tail -n 3 | tr '\n' ' ')"
else
  touch /var/lib/amura/retry
  if echo "$OUT" | grep -qE "HTTP Error (404|5[0-9][0-9])"; then      # система AMURA ещё без нужной части — ждём деплой Render
    python3 deploy/report.py send info "⏳ жду деплой Render (${NEW:0:7}): $(echo "$OUT" | grep -oE 'HTTP Error [0-9]+[^ ]*' | tail -n 1)"
  else
    python3 deploy/report.py send alert "ошибка применения ${NEW:0:7}: $(echo "$OUT" | tail -n 8 | tr '\n' ' ')"
  fi
fi
