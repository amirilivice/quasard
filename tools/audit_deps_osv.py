#!/usr/bin/env python3
"""Аудит зависимостей прод-venv по OSV (только stdlib, read-only).

Зачем: в .venv нет pip (uv-venv), uv не в PATH ssh-сессии, pip-audit не установлен.
Метод: инвентарь пакетов из dist-info METADATA каждого окружения -> один
querybatch в OSV API (api.osv.dev) -> сгруппированный отчёт с фиксированными
версиями. Прод при этом не меняется.

Использование:
  python3 tools/audit_deps_osv.py                # .venv и .venv-iot, если есть
  python3 tools/audit_deps_osv.py /path/to/venv  # произвольные окружения

Exit 0 - уязвимых пакетов нет; 1 - есть (список в stdout); 0 с пометкой,
если OSV недоступен (сеть), - это не зелёный аудит.
"""
import glob
import json
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

DEFAULT_VENVS = ["/opt/kolonka/.venv", "/opt/kolonka/.venv-iot"]


def inventory(venv):
    pkgs = []
    for meta in sorted(glob.glob(venv + "/lib/python*/site-packages/*.dist-info/METADATA")):
        name = version = None
        with open(meta, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.startswith("Name: ") and not name:
                    name = line[6:].strip()
                elif line.startswith("Version: ") and not version:
                    version = line[9:].strip()
                if name and version:
                    break
        if name and version:
            pkgs.append((name, version))
    return pkgs


def query_osv(pkgs):
    queries = [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in pkgs]
    req = urllib.request.Request(
        "https://api.osv.dev/v1/querybatch",
        data=json.dumps({"queries": queries}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def fixed_versions(vuln_ids):
    fixes = set()
    for vid in vuln_ids:
        try:
            with urllib.request.urlopen("https://api.osv.dev/v1/vulns/" + vid, timeout=20) as r:
                vuln = json.loads(r.read().decode())
        except Exception:
            continue
        for aff in vuln.get("affected", []):
            for rng in aff.get("ranges", []):
                for ev in rng.get("events", []):
                    if "fixed" in ev:
                        fixes.add(ev["fixed"])
    return sorted(fixes)


def audit(venv):
    pkgs = inventory(venv)
    if not pkgs:
        print(venv + ": no dist-info packages found (skipped)")
        return False
    try:
        data = query_osv(pkgs)
    except Exception as e:
        print(venv + ": OSV unavailable (" + type(e).__name__ + ") - audit INCONCLUSIVE")
        return False
    by_pkg = defaultdict(list)
    for (name, version), res in zip(pkgs, data.get("results", [])):
        for v in res.get("vulns") or []:
            by_pkg[(name, version)].append(v.get("id"))
    if not by_pkg:
        print(venv + ": packages=" + str(len(pkgs)) + " vulnerable=NONE")
        return False
    print(venv + ": packages=" + str(len(pkgs)) + " VULNERABLE " + str(len(by_pkg)))
    for (name, version), ids in sorted(by_pkg.items()):
        fixes = fixed_versions(ids[:3])
        print("  " + name + "==" + version
              + " advisories=" + str(len(ids))
              + " sample=" + ",".join(ids[:3])
              + " fixes=" + (",".join(fixes[:4]) if fixes else "?"))
    return True


def main(argv):
    venvs = argv[1:] or [v for v in DEFAULT_VENVS if Path(v).is_dir()]
    if not venvs:
        print("no venvs to audit")
        return 0
    # uv живёт вне PATH ssh-сессии; подсказка оператору, не часть аудита.
    bad = False
    for venv in venvs:
        bad = audit(venv) or bad
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
