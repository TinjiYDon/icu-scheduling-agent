"""Launch only on loopback, without interrupting any existing service."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
ADDRESS = "127.0.0.1"


def available_port(start=8532):
    for port in range(start, min(start + 20, 65536)):
        with socket.socket() as sock:
            try:
                sock.bind((ADDRESS, port))
            except OSError:
                continue
            return port
    raise SystemExit(f"No free local port starting at {start}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8532, help="Preferred local port.")
    parser.add_argument("--headless", action="store_true", help="Do not open a browser.")
    parser.add_argument("--check", action="store_true", help="Validate the default archive and exit.")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("Use a port in the range 1024 to 65535.")
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    os.environ["PYTHONPATH"] = str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")
    import streamlit as st

    if not hasattr(st.components, "v2"):
        raise SystemExit("Use the project environment with Streamlit >= 1.60.")
    if args.check:
        from application import v1_console as api
        book = api.evidence()
        current = api.solve(api.DEFAULT, api.MAIN, choices=book["cases"], archive=True)
        print(f'OK: {len(book["cases"])} cases, {len(book["methods"])} policies, '
              f'{len(current["frames"])} archived frames in the default case.')
        return 0
    port = available_port(args.port)
    print(f"ICU V1   http://{ADDRESS}:{port}/   (Ctrl+C to stop)", flush=True)
    command = [sys.executable, "-B", "-m", "streamlit", "run",
               "presentation/streamlit_app.py", "--server.address", ADDRESS,
               "--server.port", str(port), "--browser.serverAddress", ADDRESS,
               "--server.headless", str(args.headless).lower(),
               "--browser.gatherUsageStats", "false", "--server.fileWatcherType", "none"]
    try:
        return subprocess.call(command, cwd=ROOT)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
