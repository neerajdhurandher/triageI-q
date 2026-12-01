"""Runs the whole ShopSphere stack on the host without Docker.

    python scripts/run_local.py [--only payments-service-1 ...] [--no-traffic] [--reset]

Each instance logs to var/run/<instance>.log. Ctrl-C stops everything.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import gen_config  # noqa: E402
import make_env  # noqa: E402


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env").read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            values[key.strip()] = value.strip()
    return values


def host_url(value: str) -> str:
    return value.replace("host.docker.internal", "127.0.0.1")


def package_exists(package: str) -> bool:
    patterns = (f"services/*/{package}", f"external-sim/{package}", f"ops/{package}")
    return any(p.is_dir() for pattern in patterns for p in ROOT.glob(pattern))


def wait_healthy(url: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url + "/health/live", timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", help="instance ids to start")
    parser.add_argument("--no-traffic", action="store_true")
    parser.add_argument("--reset", action="store_true", help="delete var/ (databases, state and log spool) first")
    args = parser.parse_args()

    make_env.main()
    gen_config.main()
    if args.reset:
        shutil.rmtree(ROOT / "var", ignore_errors=True)
    run_dir = ROOT / "var" / "run"
    run_dir.mkdir(parents=True, exist_ok=True)

    dotenv = load_env()
    env = {**os.environ, **dotenv}
    for key in ("SHOPSPHERE_HUMIO_URL", "SHOPSPHERE_JIRA_URL", "SHOPSPHERE_BEACON_URL"):
        if key in env:
            env[key] = host_url(env[key])
    env.update(
        SHOPSPHERE_CATALOG_PATH="catalog/services.local.yaml",
        SHOPSPHERE_DATA_DIR=str(ROOT / "var" / "data"),
        SHOPSPHERE_LOG_SPOOL_DIR=str(ROOT / "var" / "log-spool"),
        SHOPSPHERE_LOG_STDOUT=env.get("SHOPSPHERE_LOG_STDOUT", "true"),
        PYTHONPATH=os.pathsep.join([str(ROOT / "libs"), str(ROOT / "traffic-gen")]),
        PYTHONUNBUFFERED="1",
    )

    services = gen_config.load()
    ports = gen_config.local_ports(services)
    wanted = [(svc, inst) for svc, inst, _ in gen_config.instances(services) if not args.only or inst["id"] in args.only]
    procs: list[tuple[str, subprocess.Popen]] = []

    def stop(*_: object) -> None:
        for _name, proc in procs:
            if proc.poll() is None:
                proc.terminate()
        for _name, proc in procs:
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()

    signal.signal(signal.SIGTERM, lambda *a: (stop(), sys.exit(0)))
    try:
        # Backends first, then the gateway and ops, so readiness checks pass quickly.
        order = {"shopsphere-ops": 2, "api-gateway": 1}
        for svc, inst in sorted(wanted, key=lambda item: order.get(item[0]["name"], 0)):
            module = svc.get("module")
            if not module:
                continue
            package = module.split(".")[0]
            if not package_exists(package):
                print(f"skip {inst['id']}: package {package} not found")
                continue
            log = open(run_dir / f"{inst['id']}.log", "w")
            proc = subprocess.Popen(
                [sys.executable, "-m", "shopsphere_common.launch", inst["id"], "--catalog", "catalog/services.local.yaml"],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
            procs.append((inst["id"], proc))
        for name, proc in procs:
            port = ports[name]
            if wait_healthy(f"http://127.0.0.1:{port}", 30):
                print(f"up   {name:<26} http://127.0.0.1:{port}")
            else:
                print(f"FAIL {name:<26} see var/run/{name}.log")
        if not args.no_traffic and not args.only and (ROOT / "traffic-gen" / "trafficgen").is_dir():
            log = open(run_dir / "traffic-gen.log", "w")
            procs.append(("traffic-gen", subprocess.Popen([sys.executable, "-m", "trafficgen"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)))
            print("up   traffic-gen")
        print("storefront: http://127.0.0.1:8080   ops: http://127.0.0.1:8090   Ctrl-C to stop")
        while True:
            time.sleep(1)
            for name, proc in procs:
                if proc.poll() is not None:
                    print(f"{name} exited with {proc.returncode}, see var/run/{name}.log")
                    procs[:] = [p for p in procs if p[0] != name]
                    break
    except KeyboardInterrupt:
        pass
    finally:
        stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
