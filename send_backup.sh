#!/bin/bash
# Отправка копий базы АСКУЭ на отдельный сервер по SSH. Вызывается из backup_mysql.sh,
# можно запускать и вручную.
#
#  - вход только по ключу ~/.ssh/askue_backup (пароль здесь не нужен и не используется);
#  - адрес и папка - из app/cEnergo.env: BACKUP_SSH_HOST, BACKUP_SSH_PORT, BACKUP_SSH_USER,
#    BACKUP_REMOTE_DIR;
#  - отправляются все локальные копии, которых на сервере ещё нет (или другого размера),
#    поэтому пропущенные из-за недоступности сервера досылаются в следующий раз;
#  - файл пишется в .part, сверяется по SHA-256 и только потом переименовывается;
#  - на сервере хранятся последние REMOTE_KEEP копий; другие файлы не трогаются.

set -o pipefail

PROJECT_DIR="/home/sql/meter_project"
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/app/cEnergo.env}"
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_DIR/backups/mysql}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/askue_backup}"
KNOWN_HOSTS="${KNOWN_HOSTS:-$HOME/.ssh/askue_backup_known_hosts}"
REMOTE_KEEP="${REMOTE_KEEP:-30}"
PATTERN='infoenergo_????????_??????.sql.gz'

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }
fail() { log "ОШИБКА отправки: $*"; exit 1; }

# Значение из env-файла. Файл не выполняется как скрипт: в паролях бывают спецсимволы.
env_value() {
    grep -E "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" "$ENV_FILE" | tail -n 1 |
        sed -E "s/^[^=]*=[[:space:]]*//; s/[[:space:]]+\$//; s/^\"(.*)\"\$/\1/; s/^'(.*)'\$/\1/"
}

# Только один экземпляр: ручной запуск не должен пересечься с ночным
exec 9>"${TMPDIR:-/tmp}/askue_send_backup.lock"
flock -n 9 || fail "отправка уже идёт"

[ -r "$ENV_FILE" ] || fail "нет файла $ENV_FILE"
HOST="$(env_value BACKUP_SSH_HOST)"
PORT="$(env_value BACKUP_SSH_PORT)"
USER_NAME="$(env_value BACKUP_SSH_USER)"
REMOTE_DIR="$(env_value BACKUP_REMOTE_DIR)"
[ -n "$HOST" ] && [ -n "$USER_NAME" ] && [ -n "$REMOTE_DIR" ] ||
    fail "в env-файле не заданы BACKUP_SSH_HOST, BACKUP_SSH_USER или BACKUP_REMOTE_DIR"
# путь подставляется в команды на сервере: только обычные символы
[[ "$REMOTE_DIR" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "недопустимые символы в BACKUP_REMOTE_DIR"

SSH_CMD=(ssh -i "$SSH_KEY" -p "${PORT:-22}" -o BatchMode=yes -o IdentitiesOnly=yes
         -o UserKnownHostsFile="$KNOWN_HOSTS" -o StrictHostKeyChecking=yes
         -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=4)
TARGET="$USER_NAME@$HOST"
remote() { "${SSH_CMD[@]}" "$TARGET" "$@" </dev/null; }

# Список копий на сервере: «имя размер». Папка не создаётся: опечатка в пути должна быть видна
listing="$(remote "cd '$REMOTE_DIR' && find . -maxdepth 1 -type f -name '$PATTERN' -printf '%f %s\n'")" ||
    fail "сервер $HOST недоступен или нет папки $REMOTE_DIR"

sent=0
errors=0
# от старых к новым: имя содержит дату и время
for file in "$BACKUP_DIR"/$PATTERN; do
    [ -f "$file" ] || continue
    name="$(basename "$file")"
    size="$(stat -c %s "$file")"
    grep -qxF "$name $size" <<<"$listing" && continue
    # копии старше той, что уже вытеснена ротацией на сервере, заново не отправляем
    newer="$(awk '{print $1}' <<<"$listing" | awk -v n="$name" '$0 > n' | wc -l)"
    [ "$newer" -ge "$REMOTE_KEEP" ] && continue

    part="$REMOTE_DIR/$name.part"
    local_sum="$(sha256sum "$file" | awk '{print $1}')"
    if ! rsync --chmod=F600 --timeout=300 -e "${SSH_CMD[*]}" "$file" "$TARGET:$part"; then
        log "ОШИБКА отправки: $name не передан"
        errors=$((errors + 1))
        continue
    fi
    remote_sum="$(remote "sha256sum '$part'" | awk '{print $1}')"
    if [ "$local_sum" != "$remote_sum" ]; then
        log "ОШИБКА отправки: $name, не совпала контрольная сумма"
        remote "rm -f '$part'"
        errors=$((errors + 1))
        continue
    fi
    if ! remote "mv -f '$part' '$REMOTE_DIR/$name'"; then
        log "ОШИБКА отправки: $name не переименован"
        errors=$((errors + 1))
        continue
    fi
    log "Отправлено на $HOST: $name ($(du -h "$file" | cut -f1)), сумма совпала"
    sent=$((sent + 1))
done

# Ротация на сервере - только после удачной отправки: при сбоях старые копии не удаляем
if [ "$errors" -eq 0 ]; then
    remote "cd '$REMOTE_DIR' && ls -1 $PATTERN 2>/dev/null | sort -r | tail -n +$((REMOTE_KEEP + 1)) |
            while read -r old; do rm -f -- \"\$old\" && echo \"Удалена старая копия на сервере: \$old\"; done" |
        while read -r line; do log "$line"; done
fi

total="$(remote "cd '$REMOTE_DIR' && ls -1 $PATTERN 2>/dev/null | wc -l")"
log "На $HOST копий: $total, отправлено сейчас: $sent, ошибок: $errors"
[ "$errors" -eq 0 ]
