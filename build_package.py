"""Build the manually installed Home Assistant package for SW Kamstrup M-Bus."""

import argparse
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile


DOMAIN = "sw_kamstrup_mbus"
PACKAGE_ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = PACKAGE_ROOT / "dist"


def build_package(output_dir: Path) -> Path:
    """Write a ZIP whose paths are relative to the HA configuration directory."""
    component = PACKAGE_ROOT / "custom_components" / DOMAIN
    output_dir = output_dir.resolve()
    if output_dir.is_relative_to(component.resolve()):
        raise ValueError("Write the ZIP outside the integration source directory")
    for filename in ("manifest.json", "__init__.py", "config_flow.py", "sensor.py"):
        path = component / filename
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing integration file {filename}")

    manifest = json.loads((component / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("domain") != DOMAIN:
        raise ValueError(f"Expected manifest domain {DOMAIN}")
    version = manifest.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", version):
        raise ValueError("Expected a version in the Kamstrup manifest")

    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / f"{DOMAIN}-{version}.zip"
    paths = sorted(component.rglob("*"))
    with TemporaryDirectory(dir=output_dir) as temp_dir:
        archive_path = Path(temp_dir) / destination.name
        with ZipFile(archive_path, "w", compression=ZIP_DEFLATED) as archive:
            for path in paths:
                relative_path = path.relative_to(PACKAGE_ROOT)
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and "__pycache__" not in relative_path.parts
                    and path.suffix not in {".pyc", ".pyo"}
                ):
                    archive.write(path, relative_path.as_posix())
        archive_path.replace(destination)
    return destination


def main() -> None:
    """Build a package from the source adjacent to this script."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args()
    print(build_package(args.output_dir))


if __name__ == "__main__":
    main()
