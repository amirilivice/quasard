#!/bin/bash
# Keep the validation repository local. Only known source paths may enter its index.
set -euo pipefail
export PATH=/usr/bin:/bin
PROD=/opt/kolonka
VALID=/devel/kolonka-validation-20261207
[[ $(realpath -e "$PROD") == "$PROD" && $(realpath -e "$VALID") == "$VALID" ]]
[[ -d "$VALID/.git" && ! -L "$VALID/.git" ]]
cd "$VALID"
exec 9>.git/validation.lock
flock -n 9
[[ $(git rev-parse --show-toplevel) == "$VALID" ]]
[[ -z $(git remote) ]] || { echo "Use a local validation repository"; exit 2; }
git diff --quiet HEAD --
stage=$(mktemp -d /devel/tmp/kolonka-sync-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
git ls-files -z >"$stage/list"
mkdir "$stage/files"
python3 -IB - "$PROD" "$stage/list" <<'PY'
import os
from pathlib import Path
import sys

source = Path(sys.argv[1])
tracked = {Path(os.fsdecode(f)) for f in Path(sys.argv[2]).read_bytes().split(b"\0") if f}
required = {Path("alice_server/static/panel_app.js"), Path("alice_server/assistant_panel.py"),
            Path("alice_server/uniproxy.py"), Path("wake_listener.py")}
for folder in ("alice_server", "tests", "tools", "home"):
    required.update(p.relative_to(source) for p in (source / folder).rglob("*")
                    if p.suffix in {".py", ".js", ".sh"} and p.is_file())
if not required <= tracked:
    raise SystemExit("Source list incomplete. Update the reviewed validation inventory.")
for path in tracked:
    if (path.suffix not in {".py", ".js", ".html", ".svg", ".png", ".webp", ".md", ".java", ".sh",
                             ".ps1", ".service", ".desc", ".onnx", ".css"}
            and str(path) not in {".gitignore", "requirements.txt", "home/requirements.txt",
                                  "tests/spoken_examples.txt", "config.example.toml", "ruff.toml",
                                  "alice_server/assets/SILERO_VAD_LICENSE", "downloads/version.json"}):
        raise SystemExit("Unexpected file in validation index")
    for root in (source, Path.cwd()):
        file = root / path
        if not file.is_file() or file.resolve(strict=True) != file:
            raise SystemExit(f"Missing or redirected source: {path}")
PY
# Stop on any transfer error. Check the actual served assets and all other tracked files.
rsync -r --from0 --files-from="$stage/list" "$PROD/" "$stage/files/"
(cd "$PROD" && xargs -0 sha256sum -- <"$stage/list") >"$stage/hashes"
(cd "$stage/files" && sha256sum --check --status "$stage/hashes")
rsync -r --checksum --from0 --files-from="$stage/list" "$stage/files/" ./
sha256sum --check --status "$stage/hashes"
(cd "$PROD" && sha256sum --check --status "$stage/hashes")
git add -u --
if ! git diff --cached --quiet; then
    git -c user.name="Kolonka validation" -c user.email="validation@localhost" commit -qm "Verified runtime sources $(date -Iseconds)"
fi
git diff --quiet HEAD --
echo "SYNC_OK $(git rev-parse HEAD)"
