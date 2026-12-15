#!/bin/bash
# Keep the validation repository LOCAL and its source inventory COMPLETE on the
# set of files /opt/kolonka actually tracks (lesson 2026-12-13 risk #1: the copy
# never learned NEW /opt-tracked paths, because its file list was copied from the
# copy's own ls-files, so the prod suite kept passing while validating an
# incomplete tree). Current contract: build the file list from PRODU ls-files
# (deployed reality), mirror ONLY mirrorable source paths into the copy
# (suffix whitelist + safe name exceptions), sha256-gate every mirrored path
# prod<->copy, and `git add -A` the copy so new mirrorable /opt paths enter its
# index (idempotent). Non-mirrorable paths (config/secrets/gitignored names) are
# intentionally NOT mirrored (prod-only); the guard compares mirrorable sets.
# Returns 0 only when the mirrorable inventory == prod mirrorable inventory,
# content of every mirrored path matches, and the copy tree is clean.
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
list_mirror=$(mktemp /devel/tmp/kolonka-sync-mirror-XXXXXX)
trap 'rm -f "$list" "$list_mirror"' EXIT
git -C "$PROD" ls-files -z >"$list"
stage=$(mktemp -d /devel/tmp/kolonka-sync-XXXXXXXX)
trap 'rm -rf -- "$stage" "$list" "$list_mirror"' EXIT
mkdir -p "$stage/files"
python3 -I -B - "$PROD" "$list" "$list_mirror" <<'PY'
import os
from pathlib import Path
import sys

allowed_suffix = {".py", ".js", ".html", ".svg", ".png", ".webp", ".md", ".java", ".sh",
                  ".ps1", ".service", ".timer", ".desc", ".onnx", ".css"}
safe_names = {".gitignore", "requirements.txt", "home/requirements.txt",
              "tests/spoken_examples.txt", "config.example.toml", "ruff.toml",
              "alice_server/assets/SILERO_VAD_LICENSE", "downloads/version.json"}


def mirrorable(p):
    return p.suffix in allowed_suffix or str(p) in safe_names


source = Path(sys.argv[1])
tracked = [Path(os.fsdecode(f)) for f in Path(sys.argv[2]).read_bytes().split(b"\0") if f]
required = {Path("alice_server/static/panel_app.js"), Path("alice_server/assistant_panel.py"),
            Path("alice_server/intents.py"), Path("alice_server/assistant.py"),
            Path("alice_server/uniproxy.py"), Path("wake_listener.py")}
for folder in ("alice_server", "tests", "tools", "home"):
    required.update(p.relative_to(source) for p in (source / folder).rglob("*")
                    if p.suffix in {".py", ".js", ".sh"} and p.is_file())
if not required <= set(tracked):
    raise SystemExit("Source list incomplete. Deploy /opt tracks paths the inventory lacks.")
out = []
for p in tracked:
    if not mirrorable(p):
        continue
    if not (source / p).is_file() or (source / p).resolve(strict=True) != (source / p):
        raise SystemExit("Missing or redirected source: " + str(p))
    if (source / p).is_symlink():
        raise SystemExit("Refusing symlink in mirror set: " + str(p))
    out.append(str(p))
Path(sys.argv[3]).write_bytes("\0".join(out).encode() + (b"\0" if out else b""))
PY
rsync -r --files-from="$list_mirror" --from0 "$PROD/" "$stage/files/"
(cd "$PROD" && xargs -0 sha256sum -- <"$list_mirror") >"$stage/hashes"
(cd "$stage/files" && sha256sum --check --status "$stage/hashes")
rsync -r --checksum --files-from="$list_mirror" --from0 "$stage/files/" ./
sha256sum --check --status "$stage/hashes"
(cd "$PROD" && sha256sum --check --status "$stage/hashes")
git add -A --
if ! git diff --cached --quiet; then
    git -c user.name="Kolonka validation" -c user.email="validation@localhost" commit -qm "Mirrorable prod-tracked inventory $(date -Iseconds)"
fi
git diff --quiet HEAD --
echo "SYNC_OK $(git rev-parse HEAD)"