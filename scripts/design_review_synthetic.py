"""Throwaway webapp for the design-review walk's synthetic run.

``/design-review home-automation --synthetic`` (and ``measure --e2e``) runs this
(``[design.review.synthetic]`` in ``.fleet.toml``) with the repo's venv python,
from the repo root. It boots a disposable webapp on a free loopback port with
the e2e autoboot's environment (``tests/e2e/conftest.py::_autoboot_env``): every
automation engine off, every runtime database and the config root in a temp
directory (seeded from the ``config/*.sample.json`` twins), no credential and no
``.env``. It prints ``URL=<base>`` once ``/healthz`` answers, then waits until
stdin closes and tears the webapp down.

As in the e2e autoboot, mDNS discovery is switched off
(``tests/e2e/_isolation.py::block_lan_discovery``), so ``/api/lights`` and
``/api/circuits`` never sweep the LAN or read a device.
The UPS read is pinned to one fixed reading (``tests/e2e/_isolation.py::pin_ups_reading``),
so the host's own battery never shows and the runtime label is the same on every run.

Never points at the live tray on :8447. The environment is imported, not copied,
so a new engine switch added to the autoboot is off here too.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

logger = logging.getLogger("design_review_synthetic")
STARTUP_TIMEOUT_S = 60.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _serve(port: int, ssl_files: Optional[Tuple[str, str]]) -> int:
    """Child process: switch the mDNS sweep off, then serve the app."""
    from app.webapp.event_loop import selector_loop_factory
    from app.webapp.serve import run
    from tests.e2e._isolation import block_lan_discovery, pin_ups_reading

    block_lan_discovery()
    pin_ups_reading()
    certfile, keyfile = ssl_files if ssl_files else (None, None)
    run(
        "127.0.0.1", port, certfile=certfile, keyfile=keyfile,
        log_level="warning", loop_factory=selector_loop_factory,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--cert", help=argparse.SUPPRESS)
    parser.add_argument("--key", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        return _serve(args.serve, (args.cert, args.key) if args.cert and args.key else None)

    from tests.e2e.conftest import _CERT, _KEY, _autoboot_env, _healthz_ok

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    port = _free_port()
    https = _CERT.exists() and _KEY.exists()
    base = f"{'https' if https else 'http'}://127.0.0.1:{port}"
    data_dir = Path(tempfile.mkdtemp(prefix="ha_synthetic_data_"))
    cmd = [sys.executable, str(Path(__file__).resolve()), "--serve", str(port)]
    if https:
        cmd += ["--cert", str(_CERT), "--key", str(_KEY)]
    env = _autoboot_env(data_dir)
    log_fp = (data_dir / "webapp.log").open("w", encoding="utf-8", errors="replace")
    kwargs: dict = dict(cwd=str(ROOT), stdout=log_fp, stderr=subprocess.STDOUT, env=env)
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        deadline = time.time() + STARTUP_TIMEOUT_S
        while not _healthz_ok(base):
            if proc.poll() is not None:
                logger.error("❌ synthetic webapp exited early; log: %s", data_dir / "webapp.log")
                return 1
            if time.time() > deadline:
                logger.error("❌ synthetic webapp not reachable after %ss", STARTUP_TIMEOUT_S)
                return 1
            time.sleep(0.2)
        logger.info("✅ synthetic webapp up on %s (data %s)", base, data_dir)
        print(f"URL={base}", flush=True)
        # The walk closes our stdin when it is done; reading to EOF blocks until then.
        sys.stdin.read()
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fp.close()
        shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
