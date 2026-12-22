"""Test the real batch launcher and Chromium without stopping the installed copy."""

import atexit
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import tempfile
from uuid import uuid4

import httpx

from backend.tests.integration.deployment_acceptance import plan_for, wait_deployment
from backend.tests.integration.public_https_acceptance import owned_tunnel, revoked, wait_public
from backend.tests.integration.windows_acceptance import ROOT, chromium, fixture_projects, free_port, poll, post


def listen():
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock


def listener_present(port):
    with socket.socket() as probe:
        probe.settimeout(.3)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def install_batch_fixture(work, preferred):
    """Use the shipped batch commands, scoped to a separate Windows launcher job."""
    identifier = uuid4().hex
    package = work / "backend"
    package.mkdir()
    (package / "launcher.py").write_text(f"""
import os
from pathlib import Path
import sys
sys.path.insert(0, {str(ROOT / 'backend')!r})
from importlib.util import spec_from_file_location, module_from_spec
spec = spec_from_file_location("real_launcher", {str(ROOT / 'backend/launcher.py')!r})
launcher = module_from_spec(spec)
spec.loader.exec_module(launcher)
launcher.KEY = {identifier!r}
launcher.MUTEX = "Local\\\\StackPilot-QA-" + launcher.KEY
launcher.STOP_EVENT = launcher.MUTEX + "-stop"
launcher.STOP_CONFIRMED = launcher.MUTEX + "-stop-confirmed"
launcher.OPEN_EVENT = launcher.MUTEX + "-open"
launcher.DEFAULT_PORTS = {preferred!r}
real_bootstrap = launcher.bootstrap_files
def bootstrap(*args):
    flag = Path({str(work / 'fail-bootstrap')!r})
    if flag.exists():
        flag.unlink()
        raise OSError("Disposable grant write failure")
    return real_bootstrap(*args)
launcher.bootstrap_files = bootstrap
def capture_open(path):
    with Path({str(work / 'browser-launches.txt')!r}).open("a", encoding="utf-8") as stream:
        stream.write(path + "\\n")
os.startfile = capture_open
sys.exit((launcher.start if sys.argv[1] == "start" else launcher.stop)())
""", encoding="utf-8")
    for name in ("Start-StackPilot.bat", "Stop-StackPilot.bat"):
        original = (ROOT / name).read_text()
        interpreter = ROOT / "backend/.venv/Scripts/python.exe"
        (work / name).write_text(original.replace(r"%~dp0backend\.venv\Scripts\python.exe", str(interpreter)))


def main():
    work = Path(tempfile.mkdtemp(dir=ROOT, prefix=".stackpilot-qa-launcher-"))
    print(f"Disposable launcher evidence: {work}", flush=True)
    data = work / "data"
    sources = work / "sources"
    sources.mkdir()
    python, _ = fixture_projects(sources)
    (python / "requirements.txt").write_text("fastapi==0.115.12\nuvicorn==0.34.3\n")
    (python / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n@app.get('/')\ndef home():\n    return {'fixture': 'launcher public smoke'}\n")
    env = {key: value for key, value in os.environ.items() if key not in {"STACKPILOT_API_PORT", "STACKPILOT_UI_PORT"}}
    env.update(LOCALAPPDATA=str(work / "profile"), STACKPILOT_DATA_DIR=str(data),
               STACKPILOT_NO_BROWSER="0", STACKPILOT_NO_PAUSE="1", STACKPILOT_DEV_LOGIN="0",
               STACKPILOT_VERIFY_BUILD_DIR=".next-verify-" + uuid4().hex)
    dist = env["STACKPILOT_VERIFY_BUILD_DIR"]
    def remove_generated_tsconfig_includes():
        path = ROOT / "frontend/tsconfig.json"
        before = path.read_text()
        after = re.sub(r',\n[ \t]+"' + re.escape(dist) + r'/(?:dev/)?types/\*\*/\*\.ts"', "", before)
        if before != after:
            path.write_text(after)
    atexit.register(remove_generated_tsconfig_includes)

    def batch(action, output=subprocess.PIPE, settings=env):
        return subprocess.Popen(["cmd.exe", "/d", "/c", f"{action}-StackPilot.bat"], cwd=work, env=settings,
                                stdout=output, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)

    def run_batch(action, settings=env):
        return batch(action, settings=settings).communicate(timeout=75)[0].decode(errors="replace")

    def launches():
        target = work / "browser-launches.txt"
        return target.read_text(encoding="utf-8").splitlines() if target.exists() else []

    original = None
    public = None
    with listen() as unrelated, chromium(work) as (ui, _):
        with listen() as api_conflict, listen() as ui_conflict:
            preferred = api_conflict.getsockname()[1], ui_conflict.getsockname()[1]
            install_batch_fixture(work, preferred)
            refused = run_batch("Start")
            assert f"Port {preferred[0]} is already in use or unavailable" in refused
            assert all(listener_present(port) for port in preferred)
            api_conflict.close()
            refused = run_batch("Start")
            assert f"Port {preferred[1]} is already in use or unavailable" in refused
            assert listener_present(preferred[1])
        print("Occupied API and browser ports failed safely and left their listeners running.", flush=True)
        launch_count = 0
        for cycle in range(3):
            log = work / f"cycle-{cycle + 1}.log"
            with log.open("wb") as stream:
                process = batch("Start", stream)
                try:
                    def initial_open():
                        if process.poll() is not None:
                            raise AssertionError(f"Fixture launcher exited. See {log}.")
                        recorded = launches()
                        return recorded[launch_count] if len(recorded) > launch_count else None
                    browser_file = Path(poll(initial_open, 150))
                    launch_count += 1
                    text = browser_file.read_text(encoding="utf-8")
                    base = re.search(r'action="(http://localhost:\d+)/api/', text)[1]
                    ui_port = int(base.rsplit(":", 1)[1])
                    api_port = int(re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)",
                                             (data / "launcher-logs" / "backend.log").read_text())[1])
                    assert (api_port, ui_port) == preferred
                    ui.call("Page.navigate", url=browser_file.as_uri())
                    poll(lambda: ui.js("location.pathname") == "/dashboard" and ui.contains("Overview"), 90)
                    if cycle == 0:
                        replay = work / "replay.html"
                        replay.write_text(text, encoding="utf-8")
                        ui.call("Page.navigate", url=replay.as_uri())
                        poll(lambda: ui.js("location.pathname") == "/dashboard" and ui.contains("Overview"), 45)
                        replay.unlink()
                        ui.call("Network.clearBrowserCookies")
                        (work / "fail-bootstrap").touch()
                        assert "Requested the dashboard" in run_batch("Start")
                        poll(lambda: "dashboard could not be opened" in log.read_text(encoding="utf-8"))
                        assert listener_present(api_port) and listener_present(ui_port)
                        assert "Requested the dashboard" in run_batch("Start")
                        reopened = Path(poll(lambda: launches()[launch_count] if len(launches()) > launch_count else None, 30))
                        launch_count += 1
                        ui.call("Page.navigate", url=reopened.as_uri())
                        poll(lambda: ui.js("location.pathname") == "/dashboard" and ui.contains("Overview"), 45)
                        cookies = ui.call("Network.getCookies", urls=[base])["cookies"]
                        session = next(cookie for cookie in cookies if cookie["name"] == "stackpilot_session")
                        assert session["secure"] and session["httpOnly"]
                        with httpx.Client(base_url=base, cookies={"stackpilot_session": session["value"]}, timeout=55) as client:
                            root = post(client, "/import-roots/preview", {"path": str(sources)})
                            post(client, "/import-roots/confirm", {"confirmation_token": root["confirmation_token"]}, 201)
                            plan = plan_for(client, python)
                            post(client, f"/plans/{plan['id']}/approve", {"plan_hash": plan["plan_hash"]})
                            if "--public" in os.sys.argv:
                                public = post(client, f"/plans/{plan['id']}/deploy",
                                              {"plan_hash": plan["plan_hash"], "public_consent": True}, 202)["id"]
                                wait_deployment(client, public, {"running"}, 690)
                                address = wait_public(client, public)
                                assert httpx.get(address, timeout=10).json() == {"fixture": "launcher public smoke"}
                                tunnel = owned_tunnel(public)
                                post(client, f"/deployments/{public}/public-access/stop")
                                revoked(address, tunnel)
                                post(client, f"/deployments/{public}/actions/remove")
                                wait_deployment(client, public, {"removed"}, 150)
                                print("Public HTTPS creation, app response, revocation and cleanup passed.", flush=True)
                        print("A duplicate browser POST returned to the dashboard, and a second Start reopened it without new servers.", flush=True)
                    with sqlite3.connect(data / "stackpilot.db") as db:
                        snapshot = tuple(db.execute("SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM projects)").fetchone())
                    if original is None:
                        original = snapshot
                    assert snapshot == original == (1, 1)
                finally:
                    result = run_batch("Stop")
                    assert "StackPilot stopped." in result, result
                    assert process.wait(timeout=12) == 0
            assert not listener_present(api_port) and not listener_present(ui_port)
            assert listener_present(unrelated.getsockname()[1])
            print(f"Cycle {cycle + 1}: dashboard opened, fixture data was preserved, and both owned ports were released.", flush=True)


if __name__ == "__main__":
    main()
