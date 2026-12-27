"""The start smoke of ``[clean_tree_ratchet]``: one disposable boot of the webapp.

The stage runs this from the repo root with a free port and a scratch folder.
It boots the server the browser suite autoboots, with the same isolation:
sample config, no ``.env``, no automation engine, no device write. On top of
that the server process refuses every connection that leaves this machine, so a
start reaches no live account, device or service. The stage stops the whole
process tree once ``/healthz`` has answered.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

# Run in the child: the off-host guard has to be in the server's own process.
_BOOT = (
    "import sys\n"
    "from tests.e2e._isolation import main, watch_off_host\n"
    "watch_off_host()\n"
    "sys.exit(main(sys.argv[1:]))\n"
)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Boot a disposable webapp instance.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    from src.no_window import NO_WINDOW
    from src.runtime_files import LOG_DIR_ENV
    from tests.e2e.conftest import _autoboot_env

    env = _autoboot_env(args.data_dir)
    env[LOG_DIR_ENV] = str(args.data_dir / "logs")
    return subprocess.run(
        [
            sys.executable, "-c", _BOOT, str(args.data_dir / "isolation.log"),
            "--host", "127.0.0.1", "--port", str(args.port), "--log-level", "warning",
        ],
        env=env,
        creationflags=NO_WINDOW,
        check=False,
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
