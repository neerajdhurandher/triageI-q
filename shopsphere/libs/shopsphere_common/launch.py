"""Starts one ShopSphere process: `python -m shopsphere_common.launch <instance-id>`.

The instance id is looked up in the service catalog, which supplies the module, port and version.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import uvicorn

from .catalog import ServiceCatalog
from .settings import ROOT, resolve_catalog_path


def add_component_paths(root: Path = ROOT) -> None:
    """Every component directory goes on sys.path so `payments.app` and friends import."""
    candidates = [root / "libs"]
    candidates += sorted((root / "services").glob("*"))
    candidates += [root / "external-sim", root / "ops", root / "traffic-gen", root / "sim"]
    for path in candidates:
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("instance", help="instance id from the service catalog, for example payments-service-1")
    parser.add_argument("--host", default=os.environ.get("SHOPSPHERE_BIND_HOST", "127.0.0.1"))
    parser.add_argument("--catalog", default=os.environ.get("SHOPSPHERE_CATALOG_PATH", "catalog/services.yaml"))
    args = parser.parse_args(argv)

    catalog_path = resolve_catalog_path(args.catalog)
    catalog = ServiceCatalog.load(catalog_path)
    entry, instance = catalog.instance_by_id(args.instance)
    if not entry.module:
        raise SystemExit(f"{entry.name} has no module in the catalog")

    os.environ["SHOPSPHERE_SERVICE"] = entry.name
    os.environ["SHOPSPHERE_INSTANCE_ID"] = instance.id
    os.environ["SHOPSPHERE_CATALOG_PATH"] = catalog_path
    add_component_paths()
    uvicorn.run(entry.module, factory=True, host=args.host, port=instance.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
