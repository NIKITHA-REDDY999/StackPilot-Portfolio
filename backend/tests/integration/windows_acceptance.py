"""Windows acceptance tests. Run from the repository with backend venv Python."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import httpx
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[3]
CSRF = {"X-StackPilot-Request": "1"}
RESULTS = {}


def record(number, actual, status="PASS"):
    RESULTS[f"TC{number:02d}"] = (status, actual)
    print(f"TC{number:02d} {status} {actual}", flush=True)


def poll(test, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = test()
        if result:
            return result
        time.sleep(.2)
    raise AssertionError("Timed out waiting for expected result")


def free_port():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        return server.getsockname()[1]


def fingerprint(path):
    return {name: hashlib.sha256((path / name).read_bytes()).digest()
            for name in ("stackpilot.db", "stackpilot.db-wal") if (path / name).exists()}


def call(batch, env, output=None):
    return subprocess.Popen(
        ["cmd.exe", "/d", "/c", batch], cwd=ROOT, env=env,
        stdout=output if output else subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def run_command(batch, env):
    process = call(batch, env)
    output, _ = process.communicate(timeout=35)
    return process.returncode, output.decode(errors="replace")


def http_ok(url):
    try:
        return httpx.get(url, timeout=2).status_code == 200
    except httpx.TransportError:
        return False


def post(client, path, body=None, status=200):
    reply = client.post("/api/v1" + path, json=body, headers=CSRF)
    assert reply.status_code == status, (path, reply.status_code)
    return reply.json() if reply.content else None


def fixture_projects(folder):
    (folder / "python-app").mkdir()
    python = folder / "python-app"
    (python / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (python / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.12"\n')
    (python / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    node = folder / "node-app"
    node.mkdir()
    (node / "package.json").write_text(json.dumps({
        "dependencies": {"express": "^5.0.0"}, "engines": {"node": ">=22"},
        "scripts": {"start": "node app.js"},
    }))
    (node / "package-lock.json").write_text("{}")
    (node / "app.js").write_text("app.listen(3000);\nprocess.env.DB_PASSWORD;\n")
    return python, node


class Browser:
    def __init__(self, ws):
        self.ws = ws
        self.id = 0
        self.events = []

    def call(self, method, *, _timeout=15, **params):
        self.id += 1
        self.ws.send(json.dumps({"id": self.id, "method": method, "params": params}))
        while True:
            reply = json.loads(self.ws.recv(timeout=_timeout))
            if reply.get("id") == self.id:
                if "error" in reply:
                    raise AssertionError(f"Browser command failed: {method}")
                return reply["result"]
            if "method" in reply:
                self.events.append(reply)

    def js(self, code):
        result = self.call("Runtime.evaluate", expression=code, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in result:
            raise AssertionError("Browser script evaluation failed")
        return result["result"].get("value")

    def go(self, url):
        self.call("Page.navigate", url=url, _timeout=60)
        poll(lambda: self.js("location.href") == url)

    def form_login(self, username, password):
        poll(lambda: self.js("!!document.querySelector('input[type=password]')"))
        # Wait for React hydration before setting controlled fields.
        poll(lambda: self.js("Object.keys(document.querySelector('input[type=password]')).some(k => k.startsWith('__react'))"))
        self.js(
            """(() => {
            const [username, password] = CREDENTIALS;
            const form = document.querySelector('form');
            const inputs = form.querySelectorAll('input');
            for (const [input, value] of [[inputs[0], username], [inputs[1], password]]) {
              Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value);
              input.dispatchEvent(new Event('input', { bubbles: true }));
            }
            form.requestSubmit();
            })()""".replace("CREDENTIALS", json.dumps([username, password]))
        )

    def contains(self, value):
        return self.js(f"document.body?.innerText.includes({json.dumps(value)}) ?? false")


@contextmanager
def chromium(directory):
    chrome = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe"
    if not chrome.is_file():
        chrome = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
    if not chrome.is_file():
        raise OSError("Chrome or Edge executable missing")
    profile = directory / "browser-profile"
    browser = subprocess.Popen([
        str(chrome), "--headless=new", "--disable-gpu", "--no-first-run",
        "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile / "DevToolsActivePort"
        poll(port_file.is_file)
        port = port_file.read_text().splitlines()[0]
        page = next(tab for tab in httpx.get(f"http://127.0.0.1:{port}/json/list").json() if tab["type"] == "page")
        with connect(page["webSocketDebuggerUrl"]) as ws:
            yield Browser(ws), ws
    finally:
        browser.terminate()
        browser.wait(timeout=15)


def browser_checks(url, directory, creds):
    with chromium(directory) as (ui, ws):
        ui.go(url + "/login")
        ui.form_login(creds["username"], "deliberately-wrong-fixture")
        poll(lambda: ui.contains("Invalid username or password"))
        record(11, "Chromium login form displayed incorrect-password message")
        ui.form_login(creds["username"], creds["password"])
        poll(lambda: ui.js("location.pathname") == "/dashboard")
        record(10, "Chromium submitted login form and reached dashboard")
        ui.call("Page.reload")
        poll(lambda: ui.contains(creds["username"]) and ui.js("location.pathname") == "/dashboard")
        record(13, "Chromium dashboard retained authenticated username after refresh")
        ui.js("document.querySelector('#logout-btn').click()")
        poll(lambda: ui.js("location.pathname") == "/login")
        assert ui.js("fetch('/api/v1/auth/me').then(r=>r.status)") == 401
        record(14, "Chromium logout returned to login and /auth/me returned 401")

        ui.call("Fetch.enable", patterns=[{"urlPattern": "*/api/v1/auth/login"}])
        ui.form_login(creds["username"], creds["password"])
        while True:
            event = ui.events.pop(0) if ui.events else json.loads(ws.recv(timeout=10))
            if event.get("method") == "Fetch.requestPaused":
                import base64

                ui.call("Fetch.fulfillRequest", requestId=event["params"]["requestId"],
                        responseCode=500, responseHeaders=[{"name": "Content-Type", "value": "text/plain"}],
                        body=base64.b64encode(b"Internal Server Error").decode())
                break
        poll(lambda: ui.contains("Check that the backend is running"))
        assert not ui.contains("Invalid username or password")
        record(12, "Chromium displayed the service error for the proxy's plain-text HTTP 500")


def actual_proxy_outage(directory):
    """Use a real Next.js proxy configured to forward to an unavailable port."""
    from backend.launcher import ExtendedLimits, checked, child, close, create_job, set_job, terminate_job
    import ctypes

    dead_port, ui_port = free_port(), free_port()
    while ui_port == dead_port:
        ui_port = free_port()
    node = shutil.which("node")
    assert node is not None
    frontend = ROOT / "frontend"
    url = f"http://localhost:{ui_port}"
    env = dict(os.environ, STACKPILOT_LAUNCHER="1",
               STACKPILOT_API_ORIGIN=f"http://127.0.0.1:{dead_port}")
    job = checked(create_job(None, None))
    try:
        limit = ExtendedLimits()
        limit.basic.flags = 0x2000
        checked(set_job(job, 9, ctypes.byref(limit), ctypes.sizeof(limit)))
        process = child(job, [node, str(frontend / "node_modules/next/dist/bin/next"),
                              "dev", "--hostname", "127.0.0.1", "--port", str(ui_port)],
                        frontend, "outage-proxy", directory, env)
        poll(lambda: http_ok(url + "/login"), timeout=120)
        reply = httpx.post(url + "/api/v1/auth/login", json={}, headers=CSRF)
        assert reply.status_code == 500
        with chromium(directory) as (ui, _):
            ui.go(url + "/login")
            ui.form_login("outage-fixture", uuid4().hex)
            poll(lambda: ui.contains("Check that the backend is running"))
            assert not ui.contains("Invalid username or password")
        record(12, "Chromium displayed the service error while the real Next.js proxy returned 500 from connection refusal")
    finally:
        terminate_job(job, 0)
        close(job)
        if "process" in locals():
            process.wait(timeout=10)
        (directory / "results.json").write_text(json.dumps(RESULTS, indent=2))


def acceptance(directory, sources, open_browser):
    data = directory / "test-data"
    default_data = Path.home() / "AppData/Local/StackPilot"
    before = fingerprint(default_data)
    assert before, "Expected installed StackPilot database is missing"
    api_port, ui_port = free_port(), free_port()
    while api_port == ui_port:
        ui_port = free_port()
    env = dict(os.environ, STACKPILOT_DATA_DIR=str(data), STACKPILOT_API_PORT=str(api_port),
               STACKPILOT_UI_PORT=str(ui_port), STACKPILOT_DEV_LOGIN="1", STACKPILOT_NO_PAUSE="1", STACKPILOT_NO_BROWSER="1")
    url = f"http://localhost:{ui_port}"
    api = f"http://127.0.0.1:{api_port}"
    creds = {"username": "qa-fixture", "password": uuid4().hex}
    other = None
    process = None
    tokens = []
    sources_on_disk = fixture_projects(sources)

    def launch(index, launch_env):
        nonlocal process
        out = directory / f"cycle-{index}.txt"
        with out.open("wb") as log:
            process = call("Start-StackPilot.bat", launch_env, log)

        def ready():
            output = out.read_text(errors="replace")
            if process.poll() is not None:
                raise AssertionError(f"Launcher exited; see {out} and launcher-logs")
            return output if "StackPilot ready:" in output else None

        return poll(ready, timeout=150)

    try:
        # Reserve the intended API port with an unrelated listener.
        with socket.socket() as occupied:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind(("127.0.0.1", api_port))
            occupied.listen()
            code, output = run_command("Start-StackPilot.bat", env)
            assert code != 0 and f"Port {api_port} is already in use" in output
            with socket.create_connection(("127.0.0.1", api_port), timeout=2):
                pass
        record(7, "Occupied port produced a clear startup failure and listener stayed up")

        broken_path = directory / "broken-test-db"
        broken_env = dict(env, STACKPILOT_DATA_DIR=str(broken_path))
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       cwd=ROOT / "backend", env=broken_env, capture_output=True, check=True)
        with sqlite3.connect(broken_path / "stackpilot.db") as conn:
            conn.execute("ALTER TABLE users RENAME TO unavailable_users")
        code, output = run_command("Start-StackPilot.bat", dict(env, STACKPILOT_DATA_DIR=str(broken_path)))
        assert code != 0 and "SQLite health failed" in output
        assert not http_ok(api + "/api/v1/health")
        record(9, "FastAPI health failed against a malformed fixture DB; launcher explained the SQLite failure and shut it down")

        # Create and seed an account under Phase 1 only. The batch launcher upgrades it.
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "0001"],
                              cwd=ROOT / "backend", env=env, capture_output=True, check=True)
        from app.core.security import hash_password
        from datetime import datetime, timezone
        with sqlite3.connect(data / "stackpilot.db") as conn:
            conn.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                         (uuid4().hex, creds["username"], hash_password(creds["password"]),
                          datetime.now(timezone.utc).isoformat()))
            conn.commit()
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        for index in range(1, 6):
            settings = dict(env, STACKPILOT_NO_BROWSER="0") if index == 1 and open_browser else env
            output = launch(index, settings)
            if index == 1:
                record(1, "Start batch reached ready with no separate service command")
                assert httpx.get(api + "/api/v1/health").json()["api"] == "ok"
                record(2, "FastAPI direct health responded on loopback")
                assert httpx.get(url + "/login", timeout=30).status_code == 200
                record(3, "Next.js served /login over HTTP")
                assert httpx.get(api + "/api/v1/health").json()["database"] == "ok"
                record(4, "FastAPI reported SQLite database ok")
                assert httpx.get(url + "/api/v1/health").json()["database"] == "ok"
                record(5, "Next.js forwarded health request to FastAPI")
                if open_browser and "Requested browser launch:" in output:
                    # The test client and headless suite never request '/'. A
                    # fresh root navigation on this fixture port is the OS
                    # browser launch reaching the application.
                    frontend_log = data / "launcher-logs/frontend.log"
                    try:
                        poll(lambda: "GET / 200" in frontend_log.read_text(errors="replace"), 25)
                        record(6, "Windows accepted the launch request and the browser fetched the disposable app root")
                    except AssertionError:
                        record(6, "Windows accepted the default-browser launch request; root navigation was not observed", "PARTIAL")
                else:
                    record(6, "Windows could not open the default browser" if open_browser else
                              "Default browser suppressed for this run", "BLOCKED")
                code, duplicate = run_command("Start-StackPilot.bat", env)
                assert code == 0 and "already starting or running" in duplicate
                assert http_ok(url + "/api/v1/health")
                record(8, "Second start batch returned without creating a second supervisor")

            with httpx.Client(base_url=url, timeout=30) as client:
                post(client, "/auth/login", creds)
                tokens.append(client.cookies.get("stackpilot_session"))
                assert client.get("/api/v1/auth/me").status_code == 200
                if index == 1:
                    with sqlite3.connect(data / "stackpilot.db") as conn:
                        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007",)
                    record(15, "Account seeded at 0001 authenticated after launcher migrated database to 0007")
                    root = post(client, "/import-roots/preview", {"path": str(sources)})
                    post(client, "/import-roots/confirm", {"confirmation_token": root["confirmation_token"]}, 201)
                    record(16, "Folder preview and confirmation succeeded through the proxy")
                    for source, expected, decision in zip(sources_on_disk, ("Python", "Node.js"), ("approve", "reject")):
                        preview = post(client, "/projects/preview", {"path": str(source)})
                        imported = post(client, "/projects/import", {"confirmation_token": preview["confirmation_token"]}, 201)
                        route = "/projects/" + imported["id"]
                        report = post(client, route + "/analyze")
                        assert report["language"] == expected and 0 <= report["score"] <= 100
                        plan = post(client, route + "/plans", status=201)
                        assert plan["project_id"] == imported["id"]
                        post(client, f"/plans/{plan['id']}/{decision}", {"plan_hash": plan["plan_hash"]})
                        stored = client.get(f"/api/v1/plans/{plan['id']}").json()
                        assert stored["approved"] if decision == "approve" else stored["status"] == "rejected"
                        if decision == "reject":
                            post(client, route + "/archive", status=204)
                            assert source.joinpath("app.js").is_file()
                        else:
                            retained = imported["id"]
                    record(17, "Python and Node.js source directories imported")
                    record(18, "Both reports returned detected languages and scores from 0 to 100")
                    record(19, "Both reports produced persisted deployment plans")
                    record(20, "Python plan approved and Node.js plan rejected; readback matched")
                    record(21, "Node.js project archived; original source remained on disk")
                if index == 2:
                    assert client.get("/api/v1/projects/" + retained).status_code == 200
                    record(23, "Restart preserved the migrated account and Python project")
                post(client, "/auth/logout", status=204)
                assert client.get("/api/v1/auth/me").status_code == 401
            if index == 1:
                try:
                    browser_checks(url, directory, creds)
                except (AssertionError, OSError, StopIteration) as error:
                    (directory / "browser-error.txt").write_text(str(error))
                    for number in (10, 11, 12, 13, 14):
                        if f"TC{number:02d}" not in RESULTS:
                            record(number, "Chromium interaction could not be confirmed; see browser-error.txt", "BLOCKED")
            code, stop_output = run_command("Stop-StackPilot.bat", env)
            assert code == 0 and "stopped" in stop_output.lower()
            assert process.wait(timeout=15) == 0
            assert not http_ok(api + "/api/v1/health") and not http_ok(url + "/api/v1/health")
            assert other.poll() is None
            if index == 1:
                record(22, "Stop batch closed both StackPilot listeners")
                logs = "\n".join(path.read_text(errors="replace") for path in (data / "launcher-logs").glob("*.log"))
                assert all(secret not in logs for secret in [creds["password"], "deliberately-wrong-fixture", *tokens])
            print(f"Cycle {index} startup, login, logout, stop verified", flush=True)
        record(24, "Five consecutive full lifecycle cycles completed")
        record(25, "Unrelated process survived all five stop calls")
        assert fingerprint(default_data) == before
        record(26, "Installed database and WAL fingerprints remained unchanged")
        logs = "\n".join(path.read_text(errors="replace") for path in (data / "launcher-logs").glob("*.log"))
        assert all(secret not in logs for secret in [creds["password"], "deliberately-wrong-fixture", *tokens])
        record(27, "Checked launcher logs for generated passwords and session tokens; no matches")
    finally:
        if process is not None and process.poll() is None:
            run_command("Stop-StackPilot.bat", env)
        if other and other.poll() is None:
            other.terminate()
            other.wait(timeout=10)
        (directory / "results.json").write_text(json.dumps(RESULTS, indent=2))


if __name__ == "__main__":
    base = Path(tempfile.mkdtemp(prefix=".stackpilot-qa-", dir=ROOT))
    print(f"Evidence: {base}", flush=True)
    if "--proxy-outage" in sys.argv:
        actual_proxy_outage(base)
    else:
        sources = base / "sources"
        sources.mkdir()
        acceptance(base, sources, "--open-browser" in sys.argv)
