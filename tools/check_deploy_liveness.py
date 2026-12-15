#!/usr/bin/env python3
"""Контроль лайвнеса деплоя + дрейфа дерева служб kolonka: правка != запущенный код.

Два класса риска (главный урок проекта: правки /opt/kolonka живут в рабочем
дереве и не всегда попадают ни в процесс службы, ни в git):
  1) STALE — файл службы на диске новее её работающего процесса;
  2) DRIFT — рабочее дерево /opt/kolonka грязное (git status --porcelain != пусто),
     т.е. развёрнутый код расходится с историей репо.

Использование:
  python3 tools/check_deploy_liveness.py            # exit(0 если всё fresh и дерево чистое)
  python3 tools/check_deploy_liveness.py --restart  # рестартовать STALE-службы
"""
import argparse
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path("/opt/kolonka")
# Модули, правка которых ТРЕБУЕТ рестарта bridge (импортируются при старте uvicorn):
# панельная route()/паритет intents + handle/conversation + реальный процесс, web-static
# НЕ входит — раздаётся с диска на каждый запрос и не требует рестарта процесса.
BRIDGE_FILES = ["alice_server/app.py", "alice_server/assistant_panel.py",
                "alice_server/intents.py", "alice_server/assistant.py",
                "alice_server/uniproxy.py"]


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


def bridge_serving(timeout: float = 3.0):
    """Раздаёт ли живой мост панель (GET http://127.0.0.1:9080/ -> 200).

    PID службы может быть жив (STALE/DRIFT зелёные), а ASGI-обработчик лежать —
    тогда / вернёт не-200/timeout. Это третий класс сбоя, не покрытый mtime/git.
    Возвращает (serving: bool, detail: str).
    """
    url = "http://127.0.0.1:9080/"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"ERR {type(e).__name__}"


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
            if fresh(mt, enter_epoch):
                verdict = "fresh"
            else:
                verdict = "STALE(mtime>service-start)"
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
        # Третий класс: мост PID-жив, но панель не раздаёт / (обработчик упал).
        serving, detail = bridge_serving()
        if state == "active" and not serving:
            rows.append(f"{u:24} {state:8} panel-serving=NO ({detail}) -> restart suggested")
            stale.append(u)
        elif state == "active":
            rows.append(f"{u:24} {state:8} panel-serving=yes root=200")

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
        return 1
    if drift_count:
        print("\nDRIFT: рабочее дерево /opt/kolonka грязное — развёрнутый код расходится с git:")
        for item in drift_sample:
            print(f"  {item}")
        return 1
    print("\nOK: службы kolonka свежие (mtime <= старта процесса) и рабочее дерево git чистое.")
    return 0


if __name__ == "__main__":
    sys.exit(main())