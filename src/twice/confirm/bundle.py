"""Collects the files that a confirm stack runs on Lambda."""

import ast
import shutil
import sys
from pathlib import Path

from twice.config import HandlerConfig

IN_LAMBDA_RUNTIME = {"boto3", "botocore"}
TWICE_PACKAGE = Path(__file__).parent.parent


def stage_bundle(cfg: HandlerConfig, out_dir: Path) -> Path:
    """Copy the handler's folder, the shim and the parts of Twice that it needs."""
    confirm_dir = out_dir / "twice" / "confirm"
    confirm_dir.mkdir(parents=True, exist_ok=True)
    for source in cfg.entry_file.parent.glob("*.py"):
        shutil.copyfile(source, out_dir / source.name)
    shutil.copyfile(
        TWICE_PACKAGE / "confirm" / "twice_shim.py", out_dir / "twice_shim.py"
    )
    for module in ("recorder.py", "faults.py", "confirm/faultplan.py"):
        shutil.copyfile(TWICE_PACKAGE / module, out_dir / "twice" / module)
    # Empty, because the real twice/__init__.py may import what only exists locally.
    (out_dir / "twice" / "__init__.py").write_bytes(b"")
    (confirm_dir / "__init__.py").write_bytes(b"")
    return out_dir


def unbundled_imports(entry_file: Path) -> set[str]:
    """Name the packages that a handler needs and that Lambda would not have.

    It follows imports into the handler's own helper modules. Other files in the
    folder do not count, because the handler runs without them.
    """
    missing: set[str] = set()
    seen = {entry_file}
    waiting = [entry_file]
    while waiting:
        for package in _imported_packages(waiting.pop()):
            helper = entry_file.parent / f"{package}.py"
            if helper.is_file():
                if helper not in seen:
                    seen.add(helper)
                    waiting.append(helper)
            elif package not in sys.stdlib_module_names | IN_LAMBDA_RUNTIME:
                missing.add(package)
    return missing


def _imported_packages(file: Path) -> set[str]:
    packages = set()
    for node in ast.walk(ast.parse(file.read_bytes())):
        if isinstance(node, ast.Import):
            packages |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            packages.add(node.module.partition(".")[0])
    return packages
