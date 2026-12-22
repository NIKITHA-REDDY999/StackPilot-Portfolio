"""Capture the existing UI against a disposable Windows launcher instance."""

import base64
from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

import httpx

from backend.tests.integration.windows_acceptance import (
    ROOT, call, chromium, fixture_projects, free_port, http_ok, poll, post, run_command,
)


@contextmanager
def previous_build(work, env, build):
    """Serve an existing pre-redesign production build against disposable data."""
    from backend.launcher import ExtendedLimits, checked, child, close, create_job, require_free_port, set_job, terminate_job

    previous = json.loads((build / "required-server-files.json").read_text(encoding="utf-8"))
    routes = json.loads((build / "routes-manifest.json").read_text(encoding="utf-8"))
    destination = routes["rewrites"]["afterFiles"][0]["destination"]
    api = httpx.URL(destination)
    assert api.host == "127.0.0.1" and api.port is not None
    require_free_port(api.port)
    require_free_port(int(env["STACKPILOT_UI_PORT"]))
    env = dict(env, __NEXT_PRIVATE_STANDALONE_CONFIG=json.dumps(previous["config"]))
    backend = ROOT / "backend"
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                   env=env, cwd=backend, check=True, capture_output=True)
    jobs = []
    processes = []
    try:
        for name, cwd, command in (
            ("backend", backend, [sys.executable, "-m", "uvicorn", "app.main:app",
                                  "--host", "127.0.0.1", "--port", str(api.port)]),
            ("frontend", ROOT / "frontend", [shutil.which("node"), "node_modules/next/dist/bin/next",
                                           "start", "--hostname", "127.0.0.1", "--port", env["STACKPILOT_UI_PORT"]]),
        ):
            job = checked(create_job(None, None))
            jobs.append(job)
            limit = ExtendedLimits()
            limit.basic.flags = 0x2000
            checked(set_job(job, 9, ctypes.byref(limit), ctypes.sizeof(limit)))
            processes.append(child(job, command, cwd, name, work, env))
        yield processes[-1]
    finally:
        for job in jobs:
            terminate_job(job, 0)
            close(job)
        for process in processes:
            process.wait(timeout=10)


@contextmanager
def current_build(work, env):
    # Long Windows acceptance runs must measure Docker and HTTP time, not suspended time.
    keep_awake = ctypes.windll.kernel32.SetThreadExecutionState
    if not keep_awake(0x80000001):  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        raise OSError("Windows could not keep the system awake during the test")
    env = dict(env, LOCALAPPDATA=str(work / "windows-profile"))
    try:
        with (work / "launcher.log").open("wb") as log:
            process = call("Start-StackPilot.bat", env, log)
        try:
            yield process
        finally:
            if process.poll() is None:
                run_command("Stop-StackPilot.bat", env)
            process.wait(timeout=20)
    finally:
        keep_awake(0x80000000)  # ES_CONTINUOUS


def capture(target: Path):
    target.mkdir(parents=True, exist_ok=True)
    # Keep fixtures and browser data separate from the screenshot output.
    with tempfile.TemporaryDirectory(prefix=".stackpilot-qa-", dir=ROOT, ignore_cleanup_errors=True) as directory:
        work = Path(directory)
        sources = work / "sources"
        sources.mkdir()
        python, node = fixture_projects(sources)
        api_port, ui_port = (8000, 3000) if "--standard-ports" in sys.argv else (free_port(), free_port())
        while ui_port == api_port:
            ui_port = free_port()
        base = f"http://localhost:{ui_port}"
        env = dict(os.environ, STACKPILOT_DATA_DIR=str(work / "data"),
                   STACKPILOT_API_PORT=str(api_port), STACKPILOT_UI_PORT=str(ui_port),
                   STACKPILOT_NO_BROWSER="1", STACKPILOT_NO_PAUSE="1")
        previous = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 and sys.argv[2] == "--previous" else None
        with (previous_build(work, env, previous) if previous else current_build(work, env)) as process:
            def ready():
                if process.poll() is not None:
                    log = work / ("frontend.log" if previous else "launcher.log")
                    logs = log.read_text(errors="replace")
                    raise AssertionError(f"Launcher exited. {logs}")
                return http_ok(base + "/api/v1/health")

            poll(ready, timeout=170)
            for path in ("/setup", "/login", "/dashboard"):
                assert httpx.get(base + path, timeout=90).status_code == 200
            with chromium(work) as (ui, _):
                def screenshot(name):
                    result = ui.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
                    (target / f"{name}.png").write_bytes(base64.b64decode(result["data"]))

                ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850,
                        deviceScaleFactor=1, mobile=False)
                ui.go(base + "/setup")
                poll(lambda: ui.js("!!document.querySelector('form')"))
                screenshot("setup")
                credentials = {"username": "visual-qa", "password": uuid4().hex}
                with httpx.Client(base_url=base, timeout=20) as client:
                    post(client, "/auth/setup", credentials, 201)
                    grant = post(client, "/import-roots/preview", {"path": str(sources)})
                    post(client, "/import-roots/confirm", {"confirmation_token": grant["confirmation_token"]}, 201)
                    preview = post(client, "/projects/preview", {"path": str(python)})
                    project = post(client, "/projects/import", {"confirmation_token": preview["confirmation_token"]}, 201)
                    post(client, f"/projects/{project['id']}/analyze")
                    post(client, f"/projects/{project['id']}/plans", status=201)
                assert httpx.get(base + f"/dashboard/projects/{project['id']}", timeout=90).status_code == 200
                ui.go(base + "/login")
                poll(lambda: ui.js("!!document.querySelector('form')"))
                screenshot("login")
                if len(sys.argv) > 2 and sys.argv[2] == "--responsive":
                    ui.form_login(credentials["username"], "incorrect-fixture-password")
                    poll(lambda: ui.contains("Invalid username or password"))
                ui.form_login(credentials["username"], credentials["password"])
                poll(lambda: ui.js("location.pathname") == "/dashboard" and ui.contains("visual-qa"))
                poll(lambda: ui.contains("python-app"))
                screenshot("overview")
                ui.go(base + f"/dashboard/projects/{project['id']}")
                poll(lambda: ui.contains("Deployment readiness"))
                screenshot("project")
                if len(sys.argv) > 2 and sys.argv[2] == "--responsive":
                    for path in ("/dashboard/projects", "/dashboard/settings"):
                        assert httpx.get(base + path, timeout=90).status_code == 200
                    ui.go(base + "/dashboard/projects")
                    poll(lambda: ui.contains("python-app"))
                    for width in (1920, 1440, 1280, 768, 390):
                        ui.call("Emulation.setDeviceMetricsOverride", width=width, height=850,
                                deviceScaleFactor=1, mobile=False)
                        assert ui.js("document.documentElement.scrollWidth <= innerWidth"), width
                        print(f"Projects width {width}: no document overflow", flush=True)
                    screenshot("projects-mobile")
                    ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850,
                            deviceScaleFactor=1, mobile=False)
                    screenshot("projects")
                    ui.call("Input.dispatchKeyEvent", type="keyDown", key="Tab", code="Tab", windowsVirtualKeyCode=9)
                    ui.call("Input.dispatchKeyEvent", type="keyUp", key="Tab", code="Tab", windowsVirtualKeyCode=9)
                    assert ui.js("document.activeElement.matches(':focus-visible')")
                    ui.go(base + "/dashboard/projects?import=1")
                    poll(lambda: ui.contains("Absolute folder path"))
                    screenshot("import")
                    ui.js("document.querySelector('#project-path').focus()")
                    ui.call("Input.insertText", text=str(node))
                    ui.js("document.querySelector('form').requestSubmit()")
                    poll(lambda: ui.contains("Add this folder to your projects?"))
                    ui.js("document.querySelector('form').requestSubmit()")
                    poll(lambda: ui.contains("Project imported.") and ui.contains("node-app"))
                    print("Browser confirmed project preview and import", flush=True)
                    ui.js("document.querySelector('[aria-label=\"Collapse navigation\"]').click()")
                    poll(lambda: ui.js("!!document.querySelector('.workspace-compact')"))
                    ui.js("document.querySelector('[aria-label=\"Expand navigation\"]').click()")
                    poll(lambda: ui.js("!document.querySelector('.workspace-compact')"))
                    print("Browser collapsed and expanded navigation", flush=True)
                    ui.go(base + f"/dashboard/projects/{project['id']}")
                    poll(lambda: ui.contains("Preview Dockerfile"))
                    ui.js("[...document.querySelectorAll('button')].find(b => b.textContent === 'Preview Dockerfile').click()")
                    poll(lambda: ui.contains("FROM python:3.12-slim"))
                    ui.js("document.querySelector('.code-panel').scrollIntoView({block:'center'})")
                    screenshot("dockerfile-preview")
                    ui.go(base + "/dashboard/settings")
                    poll(lambda: ui.contains("Local Docker") and ui.contains("Build execution"))
                    screenshot("settings")
                    ui.call("Page.reload")
                    poll(lambda: ui.contains("visual-qa") and ui.js("location.pathname") == "/dashboard/settings")
                    ui.js("document.querySelector('#logout-btn').click()")
                    poll(lambda: ui.js("location.pathname") == "/login")
                    assert ui.js("fetch('/api/v1/auth/me').then(r=>r.status)") == 401
                    print("Browser verified wrong password, login, refresh, logout and session revocation", flush=True)
    print(f"Screenshots written to {target}", flush=True)


if __name__ == "__main__":
    capture(Path(sys.argv[1]).resolve())
