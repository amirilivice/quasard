#!/bin/bash
# tools/sync_validation.sh — единый источник истины /opt/kolonka (прод) -> валид-копия тестов
# Политика AGENTS.md: /opt — эксплуатация, проверки гоняются на сервере в /devel.
# Делает копию для прогона тестов РАВНОЙ прод-коду (md5-гейт), ничего в прод не пишет.
# Возвращает 0 только если копия совпадает (тесты потом гоняются против копии).
set -u
PROD=/opt/kolonka
VALID=/devel/kolonka-validation-20261207
EXCLUDE="--exclude=.git --exclude=.venv --exclude=.venv-iot --exclude=.cache --exclude=data --exclude=certs --exclude=voice --exclude=models --exclude=logs --exclude=backups --exclude=downloads --exclude=__pycache__ --exclude=.gitignore --exclude=.dsh"

echo "[1/3] rsync $PROD -> $VALID (проверочная копия, без прод-данных)"
rsync -a --delete $EXCLUDE "$PROD/" "$VALID/" 2>&1 | tail -3
echo "[2/3] md5-гейт ключевых файлов прод vs копия (ожидаем пустой список различий)"
FAIL=0
for f in alice_server/assistant.py alice_server/uniproxy.py alice_server/intents.py \
         alice_server/emby.py alice_server/emby_commands.py alice_server/emby_plan.py \
         alice_server/assistant_panel.py alice_server/panel_app.js alice_server/config.py \
         alice_server/__main__.py wake_listener.py zgpd_stream_proxy.py; do
  a=$(md5sum "$PROD/$f" | cut -d' ' -f1)
  b=$(md5sum "$VALID/$f" 2>/dev/null | cut -d' ' -f1)
  if [ "$a" != "$b" ]; then echo "MISMATCH $f prod=$a valid=$b"; FAIL=1; fi
done
echo "[3/3] итог"
if [ $FAIL -eq 0 ]; then echo "SYNC_OK md5-гейт пройден: прод и валид-копия идентичны по контрольным файлам"; else echo "SYNC_FAIL: копия отстаёт/расходится — править тесты/копию, не прод"; fi
exit $FAIL
# авто-фиксация состояния копии в её собственный git (дрейф виден как diff, не как отставание)
if [ -d "$VALID/.git" ]; then
  (cd "$VALID" && git add -A && git commit -q -m "sync $(date +%F_%T) прод->валид: rsync+md5-гейт $([ $FAIL -eq 0 ] && echo OK || echo FAIL)" >/dev/null 2>&1)
fi
