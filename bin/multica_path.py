"""Resolve the metadata CLI without executing the generated shell config."""
import os
from pathlib import Path
import shutil
import sys


def resolve_multica(workspace: Path) -> Path:
    root = Path(__file__).resolve().parent.parent
    config = root / "quant-context.env"
    managed = root.parent.name == ".quant-releases"
    if config.is_symlink():
        raise ValueError("unsafe harness configuration")
    if config.exists():
        if not config.is_file() or config.stat().st_mode & 0o022:
            raise ValueError("unsafe harness configuration")
        value = ""
        for line in config.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, _, raw = line.partition("=")
            if key.strip() == "MULTICA_BIN":
                value = raw.strip().strip("'\"")
                break
    elif managed:
        raise ValueError("missing managed harness configuration")
    else:
        value = os.environ.get("MULTICA_BIN") or shutil.which("multica") or ""

    cli = Path(value)
    if (not cli.is_absolute() or "\n" in value or cli.is_symlink()
            or not cli.is_file() or not os.access(cli, os.X_OK)
            or cli.stat().st_mode & 0o022):
        raise ValueError("missing or unsafe MULTICA_BIN")
    parents = cli.resolve(strict=True).parents
    if workspace.resolve() in parents or (managed and root.parent.parent in parents):
        raise ValueError("unsafe MULTICA_BIN inside workspace")
    return cli


if __name__ == "__main__":
    try:
        print(resolve_multica(Path(sys.argv[1])))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"multica: {exc}", file=sys.stderr)
        sys.exit(2)
