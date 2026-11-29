"""Launch a local authenticated browser session without exposing tokens on stdout."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from services.boss_control.files import RUNTIME, atomic_json


def main() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    def ready() -> bool:
        try:
            with httpx.Client(trust_env=False, timeout=1) as client:
                result = client.get("http://127.0.0.1:2927/health")
                return result.status_code == 200 and result.json().get("service") == "boss-control"
        except (httpx.HTTPError, ValueError):
            return False
    if not ready():
        with (RUNTIME / "control-server.log").open("ab") as log:
            subprocess.Popen([sys.executable, str(ROOT / "boss_control_server.py")], cwd=ROOT,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        deadline = time.monotonic() + 45
        while not ready():
            if time.monotonic() > deadline:
                raise SystemExit("Control server did not become ready. See runtime/boss-control/control-server.log")
            time.sleep(.5)
    token = secrets.token_urlsafe(48)
    atomic_json(RUNTIME / "bootstrap.json", {"token": token, "expires": time.time() + 120})
    webbrowser.open("http://127.0.0.1:2927/#token=" + token)
    print("BOSS control panel: http://127.0.0.1:2927")


if __name__ == "__main__":
    main()
