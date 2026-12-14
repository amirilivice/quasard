#!/usr/bin/env python3
"""Контроль лайвнеса деплоя служб kolonka: правка файла != запущенный код.

Правки /opt/kolonka попадают в работающий сервис только после `systemctl restart`.
Скрипт сравнивает mtime исполняемого файла каждой службы с её ActiveEnterTimestamp:
файл изменён ПОСЛЕ старта процесса => в проде крутится старый код (STALE).

Использование:
  python3 tools/check_deploy_liveness.py            # таблица + exit(0 если всё fresh)
  python3 tools/check_deploy_liveness.py --restart  # рестартовать STALE-службы

Кolonka-bridge запускается uvicorn-модулем (путь .py не в cmdline) — для него отдельно
сравниваются mtime alice_server/app.py и alice_server/assistant_panel.py.
Возвращает 0 без STALE, 1 при наличии STALE (до --restart).
"""
import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/opt/kolonka")
BRIDGE_FILES = ["alice_server/app.py", "alice_server/assistant_panel.py"]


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--restart", action="store_true", help="рестартовать обнаруженные STALE-службы")
    args = ap.parse_args()

    units = [l.split()[0] for l in
             subprocess.run(["systemctl", "list-units", "--type=service", "--all", "--no-pager"],
                            capture_output=True, text=True).stdout.splitlines() if "kolonka-" in l]

    stale = []
    rows = []
    for u in sorted(units):
        state = svc_field(u, "ActiveState")
        enter = svc_field(u, "ActiveEnterTimestamp")
        enter_epoch = parse_ts(enter)
        pid = svc_field(u, "MainPID")
        script, mt = script_from_pid(pid)
        verdict = "n/a"
        if state == "active" and script:
            fresh = mt <= enter_epoch if enter_epoch else True
            verdict = "fresh" if fresh else "STALE(mtime>service-start)"
            if not fresh:
                stale.append(u)
        name = Path(script).name if script else "(no .py in cmdline)"
        mt_s = time.strftime("%m-%d %H:%M", time.localtime(mt)) if mt else "?"
        rows.append(f"{u:24} {state:8} enter={enter[:16]:16} script={name:30} "
                    f"mtime={mt_s:10} {verdict}")

    bridge_units = [u for u in units if u.startswith("kolonka-bridge.service")]
    if bridge_units:
        u = bridge_units[0]
        state = svc_field(u, "ActiveState")
        enter = svc_field(u, "ActiveEnterTimestamp")
        enter_epoch = parse_ts(enter)
        verdict = "n/a"
        stalest = ""
        if state == "active":
            all_fresh = True
            worst = ""
            for rel in BRIDGE_FILES:
                p = ROOT / rel
                if p.exists():
                    mt = p.stat().st_mtime
                    fresh = mt <= enter_epoch if enter_epoch else True
                    if not fresh:
                        all_fresh = False
                        worst = rel
                        stale.append(u)
            verdict = "fresh" if all_fresh else "STALE(" + worst + ")"
        rows.append(f"{u:24} {state:8} enter={enter[:16]:16} script=(uvicorn module) "
                    f"mtime=bridge-files {verdict}")

    print("\n".join(rows))
    if stale:
        print("\nSTALE: файл(ы) новее работающего процесса — прод отдаёт старый код.")
        for u in stale:
            print(f"  systemctl restart {u}")
        if args.restart:
            for u in stale:
                r = subprocess.run(["systemctl", "restart", u], capture_output=True, text=True)
                print(f"  restart {u}: rc={r.returncode} {r.stderr.strip()}")
        return 1
    print("\nOK: все активные службы kolonka свежие (mtime <= старта процесса).")
    return 0


if __name__ == "__main__":
    sys.exit(main())