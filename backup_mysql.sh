#!/bin/bash
# Резервная копия базы АСКУЭ (контейнер meters_mysql) - запускается cron в 02:00.
#
#  - mysqldump --single-transaction: без блокировки таблиц, роботы и сайт работают;
#  - пароль берётся из окружения контейнера (MYSQL_ROOT_PASSWORD из app/cEnergo.env),
#    в этом скрипте и в списке процессов хоста его нет;
#  - копия сжимается gzip и проверяется: архив читается целиком и дамп дописан до конца;
#  - хранятся последние KEEP копий;
#  - затем копии отправляются на отдельный сервер (send_backup.sh); если он недоступен,
#    локальная копия остаётся, а скрипт завершается с кодом 1.
#
# Восстановление (во временный контейнер, боевую базу не трогает) - см. CLAUDE.md, «Резервные копии».

set -o pipefail

CONTAINER="meters_mysql"
BACKUP_DIR="/home/sql/meter_project/backups/mysql"
KEEP=14

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }

mkdir -p "$BACKUP_DIR"
STAMP="$(date '+%Y%m%d_%H%M%S')"
FILE="$BACKUP_DIR/infoenergo_${STAMP}.sql.gz"
TMP="$FILE.part"

log "Старт резервного копирования -> $FILE"

if ! docker exec "$CONTAINER" sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot \
        --single-transaction --quick --routines --triggers --events \
        --hex-blob --no-tablespaces --set-gtid-purged=OFF \
        --databases "$MYSQL_DATABASE"' | gzip -6 > "$TMP"; then
    log "ОШИБКА: mysqldump завершился с ошибкой"
    rm -f "$TMP"
    exit 1
fi

# Проверка: архив цел и дамп завершён (mysqldump пишет «-- Dump completed» последней строкой)
if ! gzip -t "$TMP"; then
    log "ОШИБКА: архив повреждён"
    rm -f "$TMP"
    exit 1
fi
if ! zcat "$TMP" | tail -n 1 | grep -q -- "-- Dump completed"; then
    log "ОШИБКА: дамп не завершён (нет строки «Dump completed»)"
    rm -f "$TMP"
    exit 1
fi

mv "$TMP" "$FILE"
log "Готово: $(du -h "$FILE" | cut -f1)"

# Ротация: оставляем последние KEEP копий
ls -1t "$BACKUP_DIR"/infoenergo_*.sql.gz 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
    rm -f "$old" && log "Удалена старая копия: $(basename "$old")"
done

# Копия вне сервера: ошибка отправки не отменяет локальную копию
"$(dirname "$(readlink -f "$0")")/send_backup.sh" || exit 1

exit 0
