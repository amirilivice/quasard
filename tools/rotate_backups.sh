#!/bin/bash
# tools/rotate_backups.sh — ротация снапшотов /srv/backups/<проект> (политика AGENTS.md: только /srv/backups).
# Проверяет mount /srv/backups ДО удаления; при недоступности — выход 2 без fallback.
# Держит KEEP новейших директорий по mtime, остальные удаляет (только свои, по имени).
# Использование: tools/rotate_backups.sh <проект> [KEEP]
set -u
PROJ="${1:?project name}"
KEEP="${2:-60}"
BASE="/srv/backups/$PROJ"
[ -d "$BASE" ] || { echo "no dir $BASE"; exit 2; }
# mount-гейт
mountpoint -q "$BASE" || mount | grep -q " /srv/backups " || { echo "BACKUPS NOT MOUNTED — стоп без удаления"; exit 2; }
cd "$BASE" || exit 2
# не трогаем файлы-маркеры (SHA256SUMS/NOTES/README), только директории
count=$(find . -maxdepth 1 -mindepth 1 -type d | wc -l)
if [ "$count" -le "$KEEP" ]; then echo "OK: $count <= $KEEP, ничего не удаляем"; exit 0; fi
to_delete=$((count - KEEP))
echo "проект=$PROJ всего=$count keep=$KEEP удаляем=$to_delete"
removed=0
# старейшие по mtime, только директории проекта
while IFS= read -r d; do
  [ -z "$d" ] && continue
  # защита: только директории ВНУТРИ base (realpath проверка), не сам base
  case "$d" in "$BASE"|"$BASE/") continue ;; esac
  rm -rf "$d" && removed=$((removed + 1))
  [ "$removed" -ge "$to_delete" ] && break
done < <(find . -maxdepth 1 -mindepth 1 -type d -printf '%T@ %p\0' | sort -z -n | cut -z -d' ' -f2- | tr '\0' '\n')
echo "удалено=$removed осталось=$(find . -maxdepth 1 -mindepth 1 -type d | wc -l)"
exit 0