#!/usr/bin/env bash
# Обновление с GitHub: ./update.sh            — код (сборка app, миграция базы)
#                      ./update.sh --import   — плюс справочники, норма-час и документы из папки import/
set -euo pipefail
cd "$(dirname "$0")"
git pull --ff-only origin main
docker compose up -d --build
docker compose exec -T app python -m zayavki.manage migrate
if [[ "${1:-}" == "--import" ]]; then
  docker compose exec -T app python -m zayavki.manage import /import/база-станков
  [[ -f import/норма-час.xlsx ]] && docker compose exec -T app python -m zayavki.manage import-rates /import/норма-час.xlsx
  docker compose exec -T app python -m zayavki.manage import-docs /import/база-станков
  docker compose exec -T app python -m zayavki.manage import-docs /import/расчёты
fi
echo "Готово: $(git log -1 --format='%h %s')"
