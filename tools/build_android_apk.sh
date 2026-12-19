#!/bin/bash
# Воспроизводимая сборка APK «Панель колонки» из полного стендового дерева.
#
# Полные исходники приложения живут не в репозитории, а в стендовом дереве
# (по умолчанию /devel/tmp/kolonka-home-Z2b6h6qm/integrated/fixed/android, переопределяется ANDROID_TREE);
# в репозитории трекается только генерируемый HelpContent.java - он здесь
# синхронизируется в дерево перед компиляцией (источник правды - panel_app.js
# через tools/gen_android_help.py).
#
# Версия (code/name) берётся из downloads/version.json репозитория, а не
# хардкодится. Подпись - release.keystore из дерева; после сборки SHA-256
# сертификата сверяется с архивным APK той же версии в downloads/archive -
# несовпадение = exit 4 (обновление с другой подписью сломает установку).
# Артефакт остаётся в дереве ($TREE/kolonka-panel.apk); деплой в downloads/
# и бамп version.json - отдельный ручной шаг релиза.
set -euo pipefail

REPO="${REPO:-/opt/kolonka}"
TREE="${ANDROID_TREE:-/devel/tmp/kolonka-home-Z2b6h6qm/integrated/fixed/android}"
SDK="${ANDROID_SDK:-/opt/android-sdk}"
BT="$SDK/build-tools/36.0.0"
PLAT="$SDK/platforms/android-34/android.jar"
OUT="$TREE/build"

VC=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version_code'])" "$REPO/downloads/version.json")
VN=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version_name'])" "$REPO/downloads/version.json")
echo "build: tree=$TREE version=$VN ($VC) SDK=$SDK"

# Источник правды HelpContent - репозиторий.
cp "$REPO/android/src/ru/kolonka/panel/HelpContent.java" \
   "$TREE/src/ru/kolonka/panel/HelpContent.java"

rm -rf "$OUT"
mkdir -p "$OUT/dex" "$OUT/classes" "$OUT/gen"

"$BT/aapt2" compile --dir "$TREE/res" -o "$OUT/res.zip"
"$BT/aapt2" link -o "$OUT/unsigned.apk" -I "$PLAT" --manifest "$TREE/AndroidManifest.xml" \
    --min-sdk-version 24 --target-sdk-version 34 --version-code "$VC" --version-name "$VN" \
    --java "$OUT/gen" \
    "$OUT/res.zip"

javac --release 8 -encoding UTF-8 -Xlint:-options -classpath "$PLAT" -d "$OUT/classes" \
    "$OUT/gen/ru/kolonka/panel/R.java" "$TREE"/src/ru/kolonka/panel/*.java
"$BT/d8" --release --min-api 24 --lib "$PLAT" --output "$OUT/dex" \
    "$OUT"/classes/ru/kolonka/panel/*.class

if command -v zip >/dev/null 2>&1; then
    (cd "$OUT/dex" && zip -q "$OUT/unsigned.apk" classes.dex)
else
    jar uf "$OUT/unsigned.apk" -C "$OUT/dex" classes.dex
fi

"$BT/zipalign" -f 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"
KS_PASS=$(cat "$TREE/keystore.pass")
"$BT/apksigner" sign --ks "$TREE/release.keystore" --ks-pass "pass:$KS_PASS" \
    --key-pass "pass:$KS_PASS" --ks-key-alias kolonka --out "$TREE/kolonka-panel.apk" "$OUT/aligned.apk"
"$BT/apksigner" verify "$TREE/kolonka-panel.apk"
echo "badging: $("$BT/aapt2" dump badging "$TREE/kolonka-panel.apk" | head -1)"

ARCHIVE="$REPO/downloads/archive/kolonka-$VN.apk"
if [ -f "$ARCHIVE" ]; then
    digest() { "$BT/apksigner" verify --print-certs "$1" 2>/dev/null | grep "SHA-256 digest" | awk '{print tolower($NF)}' | head -1; }
    NEW_DIGEST=$(digest "$TREE/kolonka-panel.apk")
    OLD_DIGEST=$(digest "$ARCHIVE")
    if [ "$NEW_DIGEST" != "$OLD_DIGEST" ]; then
        echo "SIGNER MISMATCH: built=$NEW_DIGEST archive=$OLD_DIGEST" >&2
        exit 4
    fi
    echo "signer continuity OK vs $ARCHIVE"
fi
echo "OK: $TREE/kolonka-panel.apk ($(stat -c%s "$TREE/kolonka-panel.apk") байт, версия $VN/$VC)"
