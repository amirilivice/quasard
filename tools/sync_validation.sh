#!/bin/bash
# Keep the validation repository LOCAL and its inventory COMPLETE on the prod
# tracked set (lesson risk #1 2026-12-13/15: the copy never learned NEW /opt-tracked
# paths because the file list was copied from the validation ls-files, so the prod
# suite kept passing while validating an incomplete tree — the exact "tests гоняются
# против устаревшей копии" failure). Change: build the file list from PROD ls-files
# (what is deployed), rsync ALL prod tracked files into the copy, `git add -A` the copy
# so new /opt tracked paths enter the validation index (idempotent; `.venv`/`data`/
# secrets are gitignored in prod hence never in ls-files, never copied). Per-path
# gate keeps only known source suffixes (no secrets/venv can enter the index) and
# requires the prod source to exist; the post-rsync sha256 gate proves byte-equality
# of every tracked path prod<->copy. Returns 0 only when the copy inventory == prod
# tracked set AND contents match AND copy has no uncommitted change (SYNC_OK commit
# when content changes). Prod is read-only source.
set -euo pipefail
export PATH=/usr/bin:/bin
PROD=/opt/kolonka
VALID=/devel/kolonka-validation-20261207
[[ "$(realpath -e "$PROD")" == "$PROD" && "$(realpath -e "$VALID")" == "$VALID" ]]
[[ -d "$VALID/.git" && ! -L "$VALID/.git" ]]
cd "$VALID"
exec 9>.git/validation.lock
flock -n 9
[[ "$(git rev-parse --show-toplevel)" == "$VALID" ]]
[[ -z "$(git remote)" ]] || { echo "Use a local validation repository"; exit 2; }
git diff --quiet HEAD --
list=$(mktemp /devel/tmp/kolonka-sync-list-XXXXXX)
trap 'rm -f "$list"' EXIT
git -C "$PROD" ls-files -z >"$list"
stage=$(mktemp -d /devel/tmp/kolonka-sync-XXXXXXXX)
trap 'rm -rf -- "$stage" "$list"' EXIT
mkdir -p "$stage/files"
python3 -IB - "$PROD" "$list" <<'PY'
import os
from pathlib import Path
import sys
source = Path(sys.argv[1])
tracked = {Path(os.fsdecode(f)) for f in Path(sys.argv[2]).read_bytes().split(b"\0") if f}
required = {Path("alice_server/static/panel_app.js"), Path("alice_server/assistant_panel.py"),
            Path("alice_server/intents.py"), Path("alice_server/assistant.py"),
            Path("alice_server/uniproxy.py"), Path("wake_listener.py")}
for folder in ("alice_server", "tests", "tools", "home"):
    required.update(p.relative_to(source) for p in (source / folder).rglob("*")
                    if p.suffix in {".py", ".js", ".sh"} and p.is_file())
if not required <= tracked:
    raise SystemExit("Source list incomplete. Deploy /opt tracks paths the inventory lacks.")
for path in tracked:
    if (path.suffix not in {".py", ".js", ".html", ".svg", ".png", ".webp", ".md", ".java", ".sh",
                             ".ps1", ".service", ".timer", ".desc", ".onnx", ".css"}
            and str(path) not in {".gitignore", "requirements.txt", "home/requirements.txt",
                                  "tests/spoken_examples.txt", "config.example.toml", "ruff.toml",
                                  "alice_server/assets/SILERO_VAD_LICENSE", "downloads/version.json"}):
        raise SystemExit("Unexpected file in PROD tracked set: " + str(path))
    if not (source / path).is_file() or (source / path).resolve(strict=True) != (source / path):
        raise SystemExit("Missing or redirected source: " + str(path))
    if path.is_symlink():
        raise SystemExit("Refusing symlink in tracked set: " + str(path))
PY
rsync -r --files-from="$list" --from0 "$PROD/" "$stage/files/"
(cd "$PROD" && xargs -0 sha256sum -- <"$list") >"$stage/hashes"
(cd "$stage/files" && sha256sum --check --status "$stage/hashes")
rsync -r --checksum --files-from="$list" --from0 "$stage/files/" ./
sha256sum --check --status "$stage/hashes"
(cd "$PROD" && sha256sum --check --status "$stage/hashes")
git add -A --
if ! git diff --cached --quiet; then
    git -c user.name="Kolonka validation" -c user.email="validation@localhost" commit -qm "Verified prod-tracked inventory $(date -Iseconds)"
fi
git diff --quiet HEAD --
echo "SYNC_OK $(git rev-parse HEAD)"