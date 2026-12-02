"""Sync version from root package.json into the backend and frontend packages."""

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PACKAGE_JSON = ROOT / "package.json"
VERSION_FILE = ROOT / "src" / "version.py"
FRONTEND_PACKAGE_JSON = ROOT / "frontend" / "package.json"
FRONTEND_PACKAGE_LOCK = ROOT / "frontend" / "package-lock.json"


def main() -> None:
    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    version = package["version"]

    VERSION_FILE.write_text(
        f'"""Single-source package version, synced from root package.json by release-it."""\n\n__version__ = "{version}"\n',
        encoding="utf-8",
    )

    frontend_package = json.loads(FRONTEND_PACKAGE_JSON.read_text(encoding="utf-8"))
    frontend_package["version"] = version
    FRONTEND_PACKAGE_JSON.write_text(
        json.dumps(frontend_package, indent=2) + "\n",
        encoding="utf-8",
    )

    # npm ci accepts a stale lockfile version, but the lockfile is still release
    # metadata. JSON round-trips byte-identically for this npm-formatted file.
    lock = json.loads(FRONTEND_PACKAGE_LOCK.read_text(encoding="utf-8"))
    lock["version"] = version
    root_package = lock.get("packages", {}).get("")
    if root_package is None:
        raise RuntimeError(f"Could not find root package in {FRONTEND_PACKAGE_LOCK}")
    root_package["version"] = version
    FRONTEND_PACKAGE_LOCK.write_text(
        json.dumps(lock, indent=2) + "\n",
        encoding="utf-8",
    )

    print(
        f"Synced version {version} to {VERSION_FILE}, "
        f"{FRONTEND_PACKAGE_JSON}, and {FRONTEND_PACKAGE_LOCK}"
    )


if __name__ == "__main__":
    main()
