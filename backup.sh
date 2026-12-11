#!/usr/bin/env bash
# Ночная копия базы и файлов. Cron (от root): 30 2 * * * /opt/zayavki/backup.sh >> /var/log/zayavki-backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")"
source .env
STAMP=$(date +%F)
mkdir -p backups
docker compose exec -T db pg_dump -U zayavki -Fc zayavki > "backups/db_$STAMP.dump"
find backups -name 'db_*.dump' -mtime +30 -delete
if [ -n "${BACKUP_TARGET:-}" ]; then
  rsync -a backups/ "$BACKUP_TARGET/db/"
  rsync -a data/files/ "$BACKUP_TARGET/files/"   # файлы только добавляются, удалённых нет
fi
echo "$(date '+%F %T') ok"
