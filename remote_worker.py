"""Sent as a fixed Python -c program over the operator's transport. Requires Python 3.10+."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile


def main():
    parent, device, *options = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="rsi-", dir=parent or None) as tmp:
        root = Path(tmp)
        with tempfile.TemporaryFile(dir=root) as stream:
            shutil.copyfileobj(sys.stdin.buffer, stream)
            with zipfile.ZipFile(stream) as source:
                for item in source.infolist():
                    path = Path(source.extract(item, root))
                    if item.external_attr >> 16 & 0o111:
                        path.chmod(0o700)
        if device:
            os.environ["RSI_DEVICE"] = device
        project = str(root / "workspace/project")
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [project, os.getenv("PYTHONPATH")]))
        result = subprocess.run([sys.executable, "-I", "-B", "verification.py", *options], cwd=root,
                                stdin=subprocess.DEVNULL, stdout=sys.stderr)
        if result.returncode not in (0, 1):
            return 2
        # stdout is exclusively for the archive. Keep diagnostics on the SSH stderr channel.
        with zipfile.ZipFile(sys.stdout.buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            output = root / "experiments"
            if output.is_symlink() or not output.is_dir():
                raise ValueError("Unsafe evidence directory")
            for path in output.rglob("*"):
                if path.is_symlink() or not path.resolve().is_relative_to(output.resolve()):
                    raise ValueError("Unsafe evidence path")
                if path.is_file() and path.stat().st_nlink == 1:
                    archive.write(path, path.relative_to(output).as_posix())
                elif not path.is_dir():
                    raise ValueError("Unsafe evidence entry")
    return 0


if __name__ == "__main__":
    sys.exit(main())
