"""System document opening and file-manager reveal for explicit local UI actions."""

import shutil
import subprocess
import sys
from pathlib import Path


class SystemLocalFileOpener:
    def open(self, path: Path, *, reveal: bool) -> None:
        executable = shutil.which("open" if sys.platform == "darwin" else "xdg-open")
        if executable is None:
            raise OSError("The system file opener is unavailable")
        if sys.platform == "darwin":
            command = (
                [executable, "-R", str(path)] if reveal else [executable, str(path)]
            )
        else:
            command = [executable, str(path.parent if reveal else path)]
        try:
            subprocess.run(command, check=True, timeout=10, capture_output=True)
        except subprocess.SubprocessError as error:
            raise OSError("The system file opener failed") from error
