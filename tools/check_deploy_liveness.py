#!/usr/bin/env python3
"""Контроль лайвнеса деплоя + дрейфа дерева служб kolonka: правка != запущенный код.

Два класса риска (главный урок проекта: правки /opt/kolonka живут в рабочем
дереве и не всегда попадают ни в процесс службы, ни в git):
  1) STALE — файл службы на диске новее её работающего процесса;
  2) DRIFT — рабочее дерево /opt/kolonka грязное (git status --porcelain != пусто),
  3) UNIT_DRIFT — зеркало tools/units расходится с юнитами в /etc/systemd/system;
  4) APK_DRIFT — развёрнутый APK не равен архивному по version.json;
     т.е. развёрнутый код расходится с историей репо.

Использование:
  python3 tools/check_deploy_liveness.py            # exit(0 если всё fresh и дерево чистое)
  python3 tools/check_deploy_liveness.py --restart  # рестартовать STALE-службы
"""
import argparse
import os
import hashlib
import datetime
import ssl
import shutil
import sqlite3
import json
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(os.environ.get("KOLONKA_ROOT", "/opt/kolonka")).expanduser()
# Валид-копия, с которой гоняются тесты (инвентарь = git ls-files /opt vs копия).
# Риск №1 из заметок: на добавленных в /opt файлах (tests/tools/...) копия «не знает»
# о них → тесты гоняются против уже разошедшегося кода. Guard: проверка инвентаря.
VALIDATION_PATH = Path("/devel/kolonka-validation-20261207")
DB_PATH = ROOT / "data" / "assistant.sqlite3"
SNAPSHOT_DIR = Path("/srv/backups/.zfs/snapshot")
SNAPSHOT_PREFIX = "projects-daily-"
BACKUP_LIMIT_HOURS = 48.0
FORK_REF = "fork/improve/hygiene-20261214"
LE_KOLONKA_CERT = Path("/etc/letsencrypt/live/kolonka.ssh24.ru/fullchain.pem")
CERT_LIMIT_DAYS = 30
DISK_PATHS = ["/opt/kolonka", "/srv/backups"]
DISK_LIMIT_PCT = 90.0
# Службы-«oneshot по дизайну» (пока не работают — это штатно, не DOWN).
SERVICE_DOWN_EXCLUDE = {"kolonka-liveness.service"}
# Модули, правка которых ТРЕБУЕТ рестарта bridge (импортируются при старте uvicorn):
# панельная route()/паритет intents + handle/conversation + реальный процесс, web-static
# НЕ входит — раздаётся с диска на каждый запрос и не требует рестарта процесса.
def _bridge_files():
    """Все .py модули пакета (импортируются при старте uvicorn); web-static не входит - раздаётся по запросу."""
    return sorted(str(p.relative_to(ROOT)) for p in (ROOT / "alice_server").rglob("*.py"))


BRIDGE_FILES = _bridge_files() + (["config.toml"] if (ROOT / "config.toml").exists() else [])


def unit_mirror_drift(root, etc_path):
    """Имена в tools/units, расходящиеся с /etc/systemd/system (зеркало юнитов служб)."""
    mirror = Path(root) / "tools" / "units"
    drift = []
    if not mirror.is_dir():
        return ["tools/units missing"]
    for p in sorted(mirror.glob("kolonka-*")):
        live = Path(etc_path) / p.name
        if p.is_dir():
            for f in sorted(p.iterdir()):
                if f.is_file():
                    other = live / f.name
                    if not other.is_file() or other.read_bytes() != f.read_bytes():
                        drift.append(p.name + "/" + f.name)
        elif p.is_file():
            if not live.is_file() or live.read_bytes() != p.read_bytes():
                drift.append(p.name)
    for p in sorted(Path(etc_path).glob("kolonka-*.service")) + sorted(Path(etc_path).glob("kolonka-*.timer")):
        if not (mirror / p.name).exists():
            drift.append(p.name + " (not mirrored)")
    return drift


def apk_drift(root):
    """Расхождение развёрнутого APK с архивным релизом по version.json, '' если совпадают."""
    base = Path(root) / "downloads"
    try:
        version = json.loads((base / "version.json").read_text(encoding="utf-8")).get("version_name", "")
    except Exception:
        return "version.json unreadable"
    if not version:
        return "version.json: empty version_name"
    archive = base / "archive" / f"kolonka-{version}.apk"
    deployed = base / "kolonka-panel.apk"
    if not archive.is_file():
        return "archive missing: " + archive.name
    if not deployed.is_file():
        return "deployed missing: " + deployed.name

    def _sha(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    if _sha(deployed) != _sha(archive):
        return deployed.name + " != archive/" + archive.name
    return ""


def inventories_diverge(prod_paths, valid_paths):
    """Чистое сравнение двух git ls-files инвентарей /opt vs валид-копия.

    Возвращает (diverged: bool, sample: list). Расхождение = файлы, которые
    отслеживает ровно один из двух (новое в /opt ещё не в копии, или убранное).
    Оба входа уже должны быть отфильтрованы до mirrorable-(suffix/ымена) набора;
    сюда приходят полные множества → фильтруются внутри через mirrorable().
    """
    return inventories_diverge_inner(set(prod_paths), set(valid_paths))


def mirrorable_path(p):
    s = str(p)
    return (Path(s).suffix in {".py", ".js", ".html", ".svg", ".png", ".webp", ".md", ".java", ".sh",
                               ".ps1", ".service", ".timer", ".desc", ".onnx", ".css"}
            or s in {".gitignore", "requirements.txt", "home/requirements.txt",
                     "tests/spoken_examples.txt", "config.example.toml", "ruff.toml",
                     "alice_server/assets/SILERO_VAD_LICENSE", "downloads/version.json"})


def inventories_diverge_inner(prod, valid):
    prod_m = {p for p in prod if mirrorable_path(p)}
    valid_m = {p for p in valid if mirrorable_path(p)}
    extra_in_prod = sorted(p for p in prod_m - valid_m if str(p).strip())
    only_in_valid = sorted(p for p in valid_m - prod_m if str(p).strip())
    diverged = bool(extra_in_prod) or bool(only_in_valid)
    sample = extra_in_prod[:5] + only_in_valid[:5]
    return diverged, sample


def service_is_down(state: str, name: str) -> bool:
    """Активен ли контролируемый сервис. Неактивный — 5-й класс DEAD (rc1),
    НО oneshot `kolonka-liveness.service` (выполняется и гаснет) — исключение:
    процесс-будильник по дизайну неактивен после каждого тика и не является DEAD."""
    if not state or not name:
        return False
    return state != "active" and name != "kolonka-liveness.service"


def svc_field(unit, field):
    try:
        out = subprocess.run(["systemctl", "show", "-p", field, "--value", unit],
                             capture_output=True, text=True)
        return out.stdout.strip()
    except Exception:
        return ""


def parse_ts(ts):
    try:
        return time.mktime(time.strptime(ts, "%a %Y-%m-%d %H:%M:%S %Z"))
    except Exception:
        return 0.0


def fresh(file_mtime: float, enter_epoch: float) -> bool:
    """STALE-проверка в чистом виде: код свеж, если файл НЕ новее старта процесса.

    file_mtime <= enter_epoch -> fresh. Процесс, стартовавший ПОСЛЕ правки файла,
    гарантированно загрузил эти байты. Правило про «правка != задеплоил» живёт здесь.
    enter_epoch == 0 (время старта неизвестно) -> считаем свежим (нет сигнала стагнации).
    """
    if not enter_epoch:
        return True
    return file_mtime <= enter_epoch


def script_from_pid(pid):
    if not pid or not pid.isdigit():
        return "", 0.0
    try:
        cmd = (Path("/proc") / pid / "cmdline").read_text().replace("\x00", " ")
        m = re.search(r"(/opt/kolonka/\S+\.py)", cmd)
        if m:
            p = Path(m.group(1))
            if p.exists():
                return str(p), p.stat().st_mtime
    except Exception:
        pass
    return "", 0.0


def git_porcelain(repo):
    if not (repo / ".git").is_dir():
        return 0, []
    try:
        out = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "-z"],
                             capture_output=True, text=True)
        items = [x for x in out.stdout.split("\0") if x.strip()]
        return len(items), items[:8]
    except Exception:
        return -1, []


def _ls_files(repo):
    try:
        out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"],
                             capture_output=True, text=True, timeout=30)
        return {p for p in out.stdout.split("\0") if p.strip()}
    except Exception:
        return set()


def file_sha256(path):
    """sha256 файла; пустая строка, если файла нет; крупные файлы - маркер с размером."""
    try:
        p = Path(path)
        if not p.is_file():
            return ""
        size = p.stat().st_size
        if size > 128 * 1024 * 1024:
            return "large:" + str(size)
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def content_drift(prod_root, valid_root, paths):
    """Сравнение байтов mirrorable-путей в двух деревьях по sha256.
    Возвращает (diverged, sample): различающиеся пути (включая отсутствующие).
    Не-mirrorable пути игнорируются - они по контракту живут только в проде."""
    prod_root = Path(prod_root)
    valid_root = Path(valid_root)
    diffs = []
    for rel in sorted({str(p) for p in paths if mirrorable_path(p)}):
        if file_sha256(prod_root / rel) != file_sha256(valid_root / rel):
            if rel not in diffs:
                diffs.append(rel)
    return bool(diffs), diffs[:5]


def validation_inventory_diverged():
    """Читает git ls-files /opt/kolonka и валид-копии /devel/... и сравнивает.

    Инвентарь = множество отслеживаемых путей. Разошлись = в /opt добавлены (или
    убраны) файлы, о которых валид-копия не знает → её тесты гоняются по коду,
    которого в ней нет (риск №1 из урока). Read-only (git ls-files, без rsync).
    Нейтрально (False,[]), если нет .git у копии/прода или нет копии на хосте."""
    if not (ROOT / ".git").is_dir() or not (VALIDATION_PATH / ".git").is_dir():
        return False, []
    return inventories_diverge(_ls_files(ROOT), _ls_files(VALIDATION_PATH))


def validation_content_diverged():
    """Содержимое mirrorable-файлов /opt/kolonka vs валид-копии по sha256.
    Инвентарь может совпадать (191=191), а байты уже разошлись: коммит в проде
    ещё не синкнут в копию, и тесты гоняются по старому коду. Read-only;
    нейтрально, если нет .git у прода или копии."""
    if not (ROOT / ".git").is_dir() or not (VALIDATION_PATH / ".git").is_dir():
        return False, []
    paths = _ls_files(ROOT) | _ls_files(VALIDATION_PATH)
    return content_drift(ROOT, VALIDATION_PATH, paths)


def disk_over(pcts, limit=DISK_LIMIT_PCT):
    """Чистый порог: пути с заполнением строго выше limit."""
    return sorted(p for p, pct in pcts.items() if pct > limit)


def disk_pressures():
    """Заполнение (pct) DISK_PATHS, превысившие порог и отсутствующие пути. Read-only, дешево."""
    pcts = {}
    missing = []
    for p in DISK_PATHS:
        try:
            u = shutil.disk_usage(p)
            pcts[p] = (100.0 * u.used / u.total) if u.total else 0.0
        except Exception:
            missing.append(p)
    return disk_over(pcts), pcts, missing


def sqlite_integrity(path):
    """integrity_check + foreign_key_check на read-only соединении.
    Возвращает (ok, sample): ok только если обе проверки чисты."""
    try:
        con = sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True, timeout=5)
        try:
            bad = [str(r[0]) for r in con.execute("PRAGMA integrity_check") if r[0] != "ok"]
            fk = con.execute("PRAGMA foreign_key_check").fetchall()
            sample = bad[:3] + [str(x) for x in fk[:3]]
            return (not bad and not fk), sample
        finally:
            con.close()
    except Exception as e:
        return False, [type(e).__name__]


def db_integrity():
    """Целостность рабочей БД помощника; отсутствующий файл - тоже Bad."""
    if not DB_PATH.is_file():
        return False, ["missing:" + str(DB_PATH)]
    return sqlite_integrity(DB_PATH)


def cert_expiring(days_left, limit=CERT_LIMIT_DAYS):
    """Чистый порог: дней строго меньше лимита; None (файл не читается) - fail-closed, алертим."""
    return days_left is None or days_left < limit


def webroot_missing(path="/var/www/letsencrypt"):
    return not Path(path).is_dir()

def cert_days_left(path=LE_KOLONKA_CERT):
    """Дней до notAfter сертификата через stdlib ssl decode; None при любой ошибке."""
    try:
        info = ssl._ssl._test_decode_cert(str(path))
        na = info.get("notAfter")
        dt = datetime.datetime.strptime(na, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=datetime.timezone.utc)
        return (dt - datetime.datetime.now(datetime.timezone.utc)).days
    except Exception:
        return None


def unpushed_over(count):
    """Чистый порог: локальные коммиты вне форка - риск потери единственной копии."""
    return count is not None and count > 0


def unpushed_count():
    """Коммитов HEAD сверх tracking-ref форка; None при любой ошибке git."""
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "rev-list", "--count", FORK_REF + "..HEAD"],
                           capture_output=True, text=True, timeout=10)
        return int(out.stdout.strip()) if out.returncode == 0 else None
    except Exception:
        return None


def backup_stale(age_hours, limit=BACKUP_LIMIT_HOURS):
    """Чистый порог: возраст строго выше лимита; None (снапшоты не найдены) - fail-closed, алертим."""
    return age_hours is None or age_hours > limit


def parse_snapshot_ts(name):
    """projects-daily-20261215T022806Z-<суффикс> -> epoch или None."""
    try:
        core = str(name)[len(SNAPSHOT_PREFIX):].split("-", 1)[0]
        dt = datetime.datetime.strptime(core, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def newest_snapshot_age_hours(now_ts=None):
    """Возраст новейшего projects-daily снапшота в часах; None если не найден."""
    try:
        names = [p.name for p in SNAPSHOT_DIR.iterdir() if p.name.startswith(SNAPSHOT_PREFIX)]
    except Exception:
        return None
    stamps = [t for t in (parse_snapshot_ts(n) for n in names) if t is not None]
    if not stamps:
        return None
    now = time.time() if now_ts is None else now_ts
    return (now - max(stamps)) / 3600.0


def station_state(data):
    """Match the actual registered station, not historical or anonymous sockets."""
    if not isinstance(data, dict):
        return "invalid"
    devices, connections = data.get("devices"), data.get("connections")
    if not isinstance(devices, list) or not isinstance(connections, dict):
        return "invalid"
    if any(type(n) is not int or n < 0 for n in connections.values()):
        return "invalid"
    known = {d["id"] for d in devices if isinstance(d, dict) and isinstance(d.get("id"), str)
             and d["id"] and d["id"] != "unknown" and not d["id"].startswith("acc:")}
    live = {k for k, count in connections.items() if count}
    if not live:
        return "offline"
    if not live <= known:
        return "unknown"
    if sum(connections.values()) != 1:
        return "ambiguous"
    return "online"


def bridge_serving(timeout: float = 3.0):
    """A responding HTTP process does not guarantee a connected station."""
    req = urllib.request.Request("http://127.0.0.1:9080/_status", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            state = station_state(json.loads(resp.read(65536)))
            return state == "online", f"HTTP 200 station={state}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"ERR {type(e).__name__}"


def station_route():
    """Check the local TLS virtual host with its CA and SNI. Never use public DNS."""
    host = "uniproxy.alice.yandex.net"
    try:
        result = subprocess.run(
            ["curl", "-q", "--silent", "--fail", "--noproxy", "*", "--max-time", "4",
             "--resolve", f"{host}:443:127.0.0.1", "--cacert", str(ROOT / "certs/ca.crt"),
             "--write-out", "%{http_code}", f"https://{host}/assistant/"],
            capture_output=True, timeout=6)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, type(exc).__name__
    if result.returncode:
        return False, f"curl={result.returncode}"
    if not result.stdout.endswith(b"200") or b"/assistant/static/panel_app.js?v=" not in result.stdout:
        return False, "unexpected response"
    return True, "TLS + panel HTML"


def panel_ask_auth(timeout: float = 3.0):
    """Only the expected unauthenticated response confirms this route works."""
    url = "http://127.0.0.1:9080/assistant/ask"
    body = json.dumps({"text": "что дальше в очереди ЗГПД?"}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
    except urllib.error.HTTPError as e:
        status = e.code
    except Exception as e:
        return False, f"не удалось достучаться: {type(e).__name__}"
    return status == 401, f"HTTP {status}"


def bridge_checks():
    checks = (("STATION_CONNECTION", bridge_serving), ("STATION_ROUTE", station_route),
              ("PANEL_ASK_AUTH", panel_ask_auth))
    return [(name, *probe()) for name, probe in checks]


def parse_units(text):
    """Имена юнитов из вывода systemctl list-units.
    Строка неактивного/проблемного юнита может начинаться с маркера-буллета,
    поэтому берём первый токен, оканчивающийся на .service, а не первый токен строки.
    """
    units = []
    for line in text.splitlines():
        if "kolonka-" not in line:
            continue
        toks = [t for t in line.split() if t.endswith(".service")]
        if toks and toks[0] not in units:
            units.append(toks[0])
    return units


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--restart", action="store_true", help="рестартовать обнаруженные STALE-службы")
    args = ap.parse_args()

    units = parse_units(subprocess.run(["systemctl", "list-units", "--type=service", "--all", "--no-pager"],
                                       capture_output=True, text=True).stdout)

    stale = []
    dead = []
    rows = []
    for u in sorted(units):
        state = svc_field(u, "ActiveState")
        enter = svc_field(u, "ActiveEnterTimestamp")
        enter_epoch = parse_ts(enter)
        pid = svc_field(u, "MainPID")
        script, mt = script_from_pid(pid)
        verdict = "n/a"
        if state == "active" and script:
            if fresh(mt, enter_epoch):
                verdict = "fresh"
            else:
                verdict = "STALE(mtime>service-start)"
                stale.append(u)
        elif service_is_down(state, u):
            verdict = "DEAD(inactive/not running)"
            dead.append(u)
        name = Path(script).name if script else "(no .py in cmdline)"
        mt_s = time.strftime("%m-%d %H:%M", time.localtime(mt)) if mt else "?"
        rows.append(f"{u:24} {state:8} enter={enter[:16]:16} script={name:30} "
                    f"mtime={mt_s:10} {verdict}")

    failed_checks = []
    bridge_units = [u for u in units if u == "kolonka-bridge.service"]
    if not bridge_units:
        failed_checks.append("BRIDGE_MISSING")
    if bridge_units:
        u = bridge_units[0]
        state = svc_field(u, "ActiveState")
        enter = svc_field(u, "ActiveEnterTimestamp")
        enter_epoch = parse_ts(enter)
        all_fresh, worst = True, ""
        verdict = "n/a"
        if state == "active":
            for rel in BRIDGE_FILES:
                p = ROOT / rel
                if p.exists():
                    if not fresh(p.stat().st_mtime, enter_epoch):
                        all_fresh, worst = False, rel
                        stale.append(u)
            verdict = "fresh" if all_fresh else "STALE(" + worst + ")"
        rows.append(f"{u:24} {state:8} enter={enter[:16]:16} script=(uvicorn module) "
                    f"mtime=bridge-files {verdict}")
        # Restarting a healthy bridge cannot bring an unplugged speaker back.
        if state == "active":
            for label, ok, detail in bridge_checks():
                rows.append(f"{label}={'ok' if ok else 'FAIL'} ({detail})")
                if not ok:
                    failed_checks.append(label)
        elif not state:
            failed_checks.append("BRIDGE_STATE_UNKNOWN")

    stale = sorted(set(stale))
    over, pcts, disk_missing = disk_pressures()
    rows.append("disk: " + " ".join(p + "=" + format(pcts.get(p, 0.0), ".1f") + "%" for p in DISK_PATHS) + " (limit " + str(DISK_LIMIT_PCT) + "%)")
    if disk_missing:
        rows[-1] += " missing=" + ",".join(disk_missing)
    db_ok, db_sample = db_integrity()
    rows.append("db: integrity=" + ("ok" if db_ok else "BAD " + ";".join(db_sample)))
    cert_days = cert_days_left()
    webroot_gone = webroot_missing()
    rows.append("cert: kolonka.ssh24.ru " + (str(cert_days) + "d" if cert_days is not None else "unknown") + " (limit " + str(CERT_LIMIT_DAYS) + "d)" + (" webroot=MISSING" if webroot_gone else ""))
    unpushed_n = unpushed_count()
    rows.append("git: unpushed=" + (str(unpushed_n) if unpushed_n is not None else "unknown"))
    backup_age_h = newest_snapshot_age_hours()
    rows.append("backup: zfs-latest=" + (format(backup_age_h, ".1f") + "h" if backup_age_h is not None else "unknown") + " (limit " + str(int(BACKUP_LIMIT_HOURS)) + "h)")
    unit_drift = unit_mirror_drift(ROOT, "/etc/systemd/system")
    rows.append("units: mirror=" + ("ok" if not unit_drift else "DRIFT " + ",".join(unit_drift[:4])))
    apk_detail = apk_drift(ROOT)
    rows.append("apk: " + ("ok" if not apk_detail else "DRIFT " + apk_detail))
    drift_count, drift_sample = git_porcelain(ROOT)
    rows.append("")
    rows.append(f"git /opt/kolonka: {drift_count} dirty path(s)" + (
        (" " + " | ".join(drift_sample)) if drift_sample else " (clean)"))

    print("\n".join(rows))
    if stale:
        print("\nSTALE: файл(ы) новее работающего процесса — прод отдаёт старый код:")
        for u in stale:
            print(f"  systemctl restart {u}")
        if args.restart:
            for u in stale:
                r = subprocess.run(["systemctl", "restart", u], capture_output=True, text=True)
                print(f"  restart {u}: rc={r.returncode} {r.stderr.strip()}")
    if dead:
        print("\nDEAD: служба kolonka-* неактивна (процесс не работает):")
        for u in dead:
            print(f"  systemctl status {u}")
        if args.restart:
            for u in dead:
                r = subprocess.run(["systemctl", "restart", u], capture_output=True, text=True)
                print(f"  restart {u}: rc={r.returncode} {r.stderr.strip()}")
    if failed_checks:
        print("Проверь связь станции, локальный HTTPS и доступ к панели: " + ", ".join(failed_checks))
    if stale or dead or failed_checks:
        return 1
    vdiv, vsample = validation_inventory_diverged()
    if vdiv:
        print("\nVALIDATION_INVENTORY_DRIFT: git-инвентарь /opt/kolonka расходится с валид-копией"
              " /devel/kolonka-validation-20261207 (тесты гоняются не на том коде):")
        for item in vsample:
            print(f"  {item}")
        return 1
    cdiv, csample = validation_content_diverged()
    if cdiv:
        print("\nVALIDATION_CONTENT_DRIFT: содержимое mirrorable-файлов /opt/kolonka расходится с валид-копией (инвентарь совпадает, байты - нет; нужен tools/sync_validation.sh):")
        for item in csample:
            print(f"  {item}")
        return 1
    if not db_ok:
        print("\nDB_INTEGRITY: проверка целостности БД не пройдена (integrity_check / foreign_key_check):")
        for item in db_sample:
            print(f"  {item}")
        return 1
    if webroot_gone:
        print("\nCERT_WEBROOT: каталог /var/www/letsencrypt отсутствует — webroot-renewal сертификата упадёт: mkdir -p /var/www/letsencrypt")
        return 1
    if cert_expiring(cert_days):
        _cd = "неизвестен (файл не читается)" if cert_days is None else str(cert_days) + " суток"
        print("\nCERT_EXPIRY: сертификат kolonka.ssh24.ru недоступен или истекает меньше чем за " + str(CERT_LIMIT_DAYS) + " суток (осталось " + _cd + "): проверь certbot.timer и файл сертификата")
        return 1
    if unpushed_over(unpushed_n):
        print("\nUNPUSHED: локальных коммитов нет на форке (" + str(unpushed_n) + "): git push fork HEAD:improve/hygiene-20261214")
        return 1
    if backup_stale(backup_age_h):
        _ba = "неизвестен (снапшоты не найдены)" if backup_age_h is None else format(backup_age_h, ".1f") + "ч"
        print("\nBACKUP_STALE: последний nightly ZFS-снапшот старше " + str(int(BACKUP_LIMIT_HOURS)) + "ч (возраст " + _ba + "): проверь автосниматель и пул backups")
        return 1
    if over or disk_missing:
        print("\nDISK_PRESSURE: заполнение выше " + str(DISK_LIMIT_PCT) + "% или путь недоступен:")
        for p in over:
            print("  " + p + ": " + format(pcts[p], ".1f") + "%")
        for p in disk_missing:
            print("  " + p + ": НЕДОСТУПЕН (disk_usage упал)")
        return 1
    if unit_drift:
        print("\nUNIT_DRIFT: зеркало tools/units разошлось с установленными юнитами /etc/systemd/system:")
        for item in unit_drift[:8]:
            print(f"  {item}")
        return 1
    if apk_detail:
        print("\nAPK_DRIFT: развёрнутый APK расходится с архивным релизом: " + apk_detail)
        return 1
    if drift_count:
        print("\nDRIFT: рабочее дерево /opt/kolonka грязное — развёрнутый код расходится с git:")
        for item in drift_sample:
            print(f"  {item}")
        return 1
    print("\nOK: службы kolonka свежие (mtime <= старта процесса), активные, станция подключена, локальный HTTPS и авторизация панели проверены, рабочее дерево git чистое.")
    return 0


if __name__ == "__main__":
    sys.exit(main())