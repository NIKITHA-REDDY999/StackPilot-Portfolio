"""Real Windows Docker/browser acceptance. No production database or Docker prune."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import httpx

from backend.tests.integration.phase3_screenshots import current_build
from backend.tests.integration.production_ui_matrix import responsive
from backend.tests.integration.windows_acceptance import CSRF, ROOT, chromium, fixture_projects, free_port, http_ok, poll, post


def fixtures(work):
    sources = work / "sources"
    sources.mkdir()
    python, node = fixture_projects(sources)
    (python / "requirements.txt").write_text("fastapi==0.115.12\nuvicorn==0.34.3\n")
    (python / "main.py").write_text("""from fastapi import FastAPI
from fastapi.responses import JSONResponse
app = FastAPI()
degraded = False

@app.get('/')
def root():
    print('stackpilot-python-response', flush=True)
    return {'fixture': 'python'}

@app.get('/health')
def health():
    return JSONResponse({'status': 'degraded' if degraded else 'ok'}, status_code=503 if degraded else 200)

@app.post('/fixture-health/{value}')
def set_fixture_health(value: bool):
    global degraded
    degraded = value
    return {'degraded': degraded}

@app.get('/fixture-ping')
def ping():
    print('stackpilot-live-refresh-marker', flush=True)
    return {'pong': True}
""")
    (node / "app.js").write_text("""const express = require('express');
const fs = require('node:fs');
const { Worker } = require('node:worker_threads');
const failureMarker = '/tmp/stackpilot-qa-fail-once';
if (fs.existsSync(failureMarker)) {
  fs.unlinkSync(failureMarker);
  process.exit(1);
}
const app = express();
let fixtureMemory = null;
app.post('/fixture-load', (_req, res) => {
  if (fixtureMemory) return res.status(409).json({ running: true });
  fixtureMemory = Buffer.alloc(96 * 1024 * 1024, 1);
  const worker = new Worker('const stop = Date.now() + 45000; while (Date.now() < stop) Math.random()', { eval: true });
  worker.on('exit', () => { fixtureMemory = null; });
  res.json({ running: true });
});
app.get('/fixture-health', (_req, res) => {
  setTimeout(() => res.json({ ok: true }), fixtureMemory ? 650 : 0);
});
app.post('/fixture-crash', (_req, res) => {
  res.status(202).json({ fixture: 'crash' });
  setTimeout(() => process.exit(23), 100);
});
app.post('/fixture-oom', (_req, res) => {
  res.status(202).json({ fixture: 'oom' });
  setTimeout(() => { fixtureMemory = Buffer.alloc(190 * 1024 * 1024, 1); }, 100);
});
app.post('/fixture-fail-next-start', (_req, res) => {
  fs.writeFileSync(failureMarker, 'fixture only');
  res.json({ armed: true });
});
app.get('/', (_req, res) => {
  console.log('stackpilot-node-response');
  console.log('Cookie: stackpilot_session=disposable-runtime-redaction-marker');
  res.json({ fixture: 'node' });
});
app.get('/fixture-ping', (_req, res) => {
  console.log('stackpilot-live-refresh-marker');
  res.json({ pong: true });
});
app.listen(3000, '0.0.0.0');
""")
    package = json.loads((node / "package.json").read_text())
    package.update({"name": "stackpilot-fixture", "version": "1.0.0", "dependencies": {"express": "5.1.0"}})
    (node / "package.json").write_text(json.dumps(package))
    run = subprocess.run([shutil.which("npm.cmd"), "install", "--package-lock-only",
                          "--ignore-scripts", "--no-audit", "--no-fund"],
                         cwd=node, capture_output=True, timeout=120)
    assert run.returncode == 0, "Could not prepare disposable Node lockfile"
    return sources, python, node


def wait_deployment(client, identifier, expected, timeout=240):
    def check():
        response = client.get(f"/api/v1/deployments/{identifier}")
        assert response.status_code == 200
        item = response.json()
        if item["status"] in expected:
            return item
        if item["status"] in {"failed", "cancelled"}:
            logs = client.get(f"/api/v1/deployments/{identifier}/logs").json()
            print(f"Build diagnostic: {logs['build'][-2000:]}", flush=True)
            raise AssertionError((identifier, item["status"], item["error_code"]))
    return poll(check, timeout)


def exact_button(ui, name):
    script = f"[...document.querySelectorAll('button')].find(b => !b.disabled && b.textContent.trim() === {json.dumps(name)})"
    poll(lambda: ui.js(f"!!({script})"))
    ui.js(f"({script}).click()")


def submit_folder(ui, path, expected):
    poll(lambda: ui.js("!!document.querySelector('#project-path')"))
    ui.js("document.querySelector('#project-path').focus()")
    ui.call("Input.insertText", text=str(path))
    exact_button(ui, "Preview folder")
    exact_button(ui, "Confirm")
    poll(lambda: ui.contains(expected))


def deployment_id(ui):
    return poll(lambda: ui.js("location.pathname.match(/^\\/dashboard\\/deployments\\/([a-f0-9]{32})$/)?.[1]"))


def screenshot(ui, work, name):
    image = ui.call("Page.captureScreenshot", format="png", captureBeyondViewport=False)
    (work / f"{name}.png").write_bytes(base64.b64decode(image["data"]))


def monitoring_soak(ui, base, work, identifier):
    ui.go("about:blank")
    data = work / "data"
    logs = (data / "launcher-logs/backend.log").read_text(encoding="utf-8")
    pid = int(re.search(r"Started server process \[(\d+)\]", logs)[1])
    command = (f"$p=Get-Process -Id {pid}; "
               "[pscustomobject]@{ cpu_seconds=$p.CPU; working_bytes=$p.WorkingSet64 } | ConvertTo-Json -Compress")
    readings = []
    started = time.monotonic()
    with sqlite3.connect((data / "stackpilot.db").resolve().as_uri() + "?mode=ro", uri=True) as db:
        for index in range(21):
            observation = json.loads(subprocess.check_output(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], text=True, timeout=20))
            count = db.execute("SELECT count(*) FROM metric_samples WHERE deployment_id=?", (identifier,)).fetchone()[0]
            observation.update(elapsed=round(time.monotonic() - started, 2), samples=count,
                               db_bytes=db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0])
            readings.append(observation)
            if index < 20:
                time.sleep(max(0, started + len(readings) * 15 - time.monotonic()))
    (work / "monitoring-soak.json").write_text(json.dumps(readings, indent=2))
    assert readings[-1]["elapsed"] - readings[0]["elapsed"] >= 290
    assert readings[-1]["samples"] - readings[0]["samples"] >= 20
    ui.go(base + f"/dashboard/deployments/{identifier}")
    print("PASS five-minute monitoring soak recorded actual CPU, memory, SQLite and sample counts", flush=True)


def monitoring_cycles(client, work, identifier):
    route = f"/deployments/{identifier}"
    url = "/api/v1" + route + "/monitoring"
    observations = []
    for cycle in range(5):
        previous = client.get(url).json()["sampled_at"] or 0
        post(client, route + "/actions/stop")
        assert client.get(url).json()["sample"]["health"] == "stopped"
        post(client, route + "/actions/start")

        def next_sample():
            reading = client.get(url).json()
            sample = reading["sample"] or {}
            if (reading["sampled_at"] or 0) > previous and sample.get("health") == "healthy" and sample.get("cpu_percent") is not None:
                return reading

        observations.append(poll(next_sample, 80))
        print(f"PASS monitoring stop, start and fresh measurements, cycle {cycle + 1}/5", flush=True)
    (work / "monitoring-cycles.json").write_text(json.dumps(observations, indent=2))


def browser_project(ui, client, base, path, kind, work, ids, occupied_port):
    ui.go(base + "/dashboard/projects")
    exact_button(ui, "Import project")
    submit_folder(ui, path, "Project imported.")
    title = path.name
    project_link = f"[...document.querySelectorAll('main a')].find(a => a.textContent === {json.dumps(title)})"
    poll(lambda: ui.js(f"!!({project_link})"))
    ui.js(f"({project_link}).click()")
    exact_button(ui, "Run analysis")
    poll(lambda: ui.contains("Analysis complete."))
    exact_button(ui, "Generate plan")
    poll(lambda: ui.contains("Plan generated."))
    exact_button(ui, "Preview Dockerfile")
    poll(lambda: ui.contains("STACKPILOT_LIMITS_VERIFIED"))
    exact_button(ui, "Approve plan")
    poll(lambda: ui.contains("Plan approved for review."))
    if "--passwordless" in sys.argv:
        project = client.get("/api/v1" + ui.js("location.pathname").replace("/dashboard", "", 1)).json()
        approved = project["latest_plan"]
        denied = client.post(f"/api/v1/plans/{approved['id']}/deploy", json={"plan_hash": approved["plan_hash"]},
                             headers={**CSRF, "Origin": "https://example.invalid"})
        assert denied.status_code == 403 and denied.json()["error"]["code"] == "INVALID_ORIGIN"
    exact_button(ui, "Build and deploy")
    identifier = deployment_id(ui)
    ids.append(identifier)
    row = wait_deployment(client, identifier, {"running"}, 690)
    assert row["host_port"] != occupied_port and row["container_id"] and row["image_id"]
    poll(lambda: ui.contains("Open application"))
    app = ui.js("[...document.querySelectorAll('a')].find(a => a.textContent === 'Open application').href")
    assert httpx.get(app).json() == {"fixture": kind}
    # Open the actual dashboard link destination in a Chromium tab and inspect its response body.
    target = ui.call("Target.createTarget", url=app)["targetId"]
    poll(lambda: "stackpilot-" + kind + "-response" in (client.get(
        f"/api/v1/deployments/{identifier}/logs").json()["runtime"] or ""))
    ui.call("Target.closeTarget", targetId=target)
    exact_button(ui, "Runtime logs")
    poll(lambda: ui.contains("stackpilot-" + kind + "-response"))
    exact_button(ui, "Sample resource usage")
    poll(lambda: ui.contains("Last sample"))
    screenshot(ui, work, f"{kind}-deployment")
    for width in (1920, 1440, 1280, 768, 390):
        ui.call("Emulation.setDeviceMetricsOverride", width=width, height=850, deviceScaleFactor=1, mobile=False)
        assert ui.js("document.documentElement.scrollWidth <= innerWidth")
    screenshot(ui, work, f"{kind}-mobile")
    ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
    if "--passwordless" in sys.argv:
        poll(lambda: ui.js("!!document.querySelector('.observability-tile svg')"), 90)
        if "--soak" in sys.argv:
            monitoring_soak(ui, base, work, identifier)
            poll(lambda: ui.js("!!document.querySelector('.observability-grid')"), 90)
        if "--monitor-cycles" in sys.argv:
            monitoring_cycles(client, work, identifier)
            app = client.get(f"/api/v1/deployments/{identifier}").json()["url"]
        ui.js("document.querySelector('.observability-grid').scrollIntoView({block: 'start'})")
        screenshot(ui, work, f"{kind}-passwordless-metrics")
        ui.js("[...document.querySelectorAll('summary')].find(node => node.textContent === 'Filter and export logs').click()")
        exact_button(ui, "Apply filters")
        poll(lambda: ui.js(f"document.querySelector('[aria-label=\"Filtered logs\"]')?.textContent.includes('stackpilot-{kind}-response')"))
        logs_url = f"/api/v1/deployments/{identifier}/log-entries"
        filtered = client.get(logs_url, params={"search": f"stackpilot-{kind}-response"}).json()
        assert filtered["entries"] and all(line["timestamp"] for line in filtered["entries"])
        export = client.get(logs_url, params={"export": "true"})
        assert export.status_code == 200 and "disposable-runtime-redaction-marker" not in export.text
        if kind == "node":
            assert "[redacted]" in export.text
        screenshot(ui, work, f"{kind}-sanitized-logs")
        exact_button(ui, "Resume refresh")
        httpx.get(app + "fixture-ping").raise_for_status()
        poll(lambda: ui.js("document.querySelector('[aria-label=\"Filtered logs\"]')?.textContent.includes('stackpilot-live-refresh-marker')"), 30)
        exact_button(ui, "Pause refresh")
        print(f"PASS {kind}: passwordless browser chart, live log refresh and sanitized live log export", flush=True)
        available = client.get("/api/v1/monitoring").json()["host"].get("memory_available_bytes")
        if kind == "python":
            exact_button(ui, "Health check settings")
            poll(lambda: ui.js("!!document.querySelector('input[name=\"path\"]')"))
            ui.js("""(() => {
              const setVal = (sel, val) => {
                const el = document.querySelector(sel);
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, String(val));
                el.dispatchEvent(new Event('input', { bubbles: true }));
              };
              setVal('input[name="path"]', '/health');
              setVal('input[name="failures"]', '2');
              setVal('input[name="startup_grace"]', '0');
            })()""")
            exact_button(ui, "Save health check")
            poll(lambda: ui.contains("Settings saved."))

            # Capture populated Monitoring and Containers pages (wait for Windows CPU second sample too).
            responsive(ui, base + "/dashboard/containers", "python-app")
            screenshot(ui, work, "populated-containers-390")
            ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
            poll(lambda: ui.contains("python-app") and not ui.contains("Loading deployments"), 30)
            screenshot(ui, work, "populated-containers-1280")

            ui.go(base + "/dashboard/monitoring")
            poll(lambda: ui.contains("python-app") and ui.js("!!document.querySelector('.observability-tile svg')") and ui.js(
                "[...document.querySelectorAll('dt')].find(d => d.textContent.trim() === 'Windows CPU')?.nextElementSibling?.textContent?.trim() !== 'Unavailable'"
            ), 40)
            responsive(ui, base + "/dashboard/monitoring", "Workspace status")
            poll(lambda: ui.contains("python-app") and ui.js("!!document.querySelector('.observability-tile svg')"), 30)
            screenshot(ui, work, "populated-monitoring-390")
            ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
            screenshot(ui, work, "populated-monitoring-1280")

            # Trigger controlled failure -> detect incident -> display notification -> acknowledge -> recover -> resolve.
            httpx.post(app + "fixture-health/true").raise_for_status()
            detected = poll(lambda: next(iter(client.get("/api/v1/incidents", params={"deployment_id": identifier, "category": "health", "state": "open"}).json()), None), 90)
            poll(lambda: any(item["incident_id"] == detected["id"] for item in client.get("/api/v1/notifications").json()["items"]), 30)

            responsive(ui, base + "/dashboard/notifications", detected["title"])
            screenshot(ui, work, "populated-notifications-390")
            ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
            poll(lambda: ui.contains(detected["title"]) and not ui.contains("Checking notifications"), 30)
            screenshot(ui, work, "populated-notifications-1280")

            responsive(ui, base + "/dashboard/incidents", detected["title"])
            exact_button(ui, detected["title"])
            poll(lambda: ui.contains("Evidence strength"))
            screenshot(ui, work, "populated-incidents-390")
            ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
            screenshot(ui, work, "populated-incidents-1280")
            exact_button(ui, "Acknowledge")
            poll(lambda: ui.contains("acknowledged"))

            responsive(ui, base + "/dashboard/troubleshooting", detected["title"])
            exact_button(ui, detected["title"])
            poll(lambda: ui.contains("Evidence strength"))
            screenshot(ui, work, "populated-troubleshooting-390")
            ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
            screenshot(ui, work, "populated-troubleshooting-1280")

            httpx.post(app + "fixture-health/false").raise_for_status()
            poll(lambda: client.get(f"/api/v1/incidents/{detected['id']}").json()["state"] == "resolved", 90)
            monitor = f"/deployments/{identifier}/monitoring"
            current = client.get("/api/v1" + monitor).json()
            post(client, monitor + "/config", {**current["settings"], "mode": "tcp"})

            def observe_tcp_probe():
                reading = client.get("/api/v1" + monitor).json()
                sample = reading["sample"] or {}
                if ((reading["sampled_at"] or 0) > current["sampled_at"] and sample.get("health") == "healthy"
                        and "http_status" in sample and sample["http_status"] is None and sample.get("response_ms") is not None):
                    return reading

            tcp = poll(observe_tcp_probe, 90)
            (work / "tcp-probe.json").write_text(json.dumps(tcp, indent=2))
            post(client, monitor + "/config", current["settings"])
            print("PASS TCP health probe reached the real managed container", flush=True)
            ui.go(base + "/dashboard/notifications")
            poll(lambda: ui.contains(detected["title"]))
            exact_button(ui, "Mark all read")
            poll(lambda: ui.contains("0 unread"))
            ui.go(base + f"/dashboard/deployments/{identifier}")
            poll(lambda: ui.js("!!document.querySelector('.observability-tile svg')"), 60)
            print("PASS python: combined browser workflow (monitor, fail, incident, notification, acknowledge, recover, resolve, mark read)", flush=True)
        if kind == "node" and (available is None or available < 384 * 1024 ** 2):
            print(f"BLOCKED pressure/crash/OOM fixture: Windows available memory {available} bytes", flush=True)
        elif kind == "node":
            monitor = f"/deployments/{identifier}/monitoring"
            cfg = client.get("/api/v1" + monitor).json()["settings"]
            post(client, monitor + "/config", {**cfg, "path": "/fixture-health", "cpu_percent": 30,
                                              "memory_percent": 15, "slow_ms": 500})
            httpx.post(app + "fixture-load").raise_for_status()

            def pressure_incidents():
                incidents = client.get("/api/v1/incidents", params={"deployment_id": identifier}).json()
                active = {record["category"] for record in incidents}
                return incidents if {"cpu", "memory", "slow"} <= active else None

            pressure = poll(pressure_incidents, 90)
            (work / "pressure-incidents.json").write_text(json.dumps(pressure, indent=2))
            print("PASS real sustained CPU, memory, and slow probe incidents under container limits", flush=True)

            def fault_incident(category, signal):
                notes = client.get("/api/v1/incidents", params={"deployment_id": identifier, "category": category}).json()
                return next((note for note in notes if signal in note["evidence"]), None)

            httpx.post(app + "fixture-crash").raise_for_status()
            wait_deployment(client, identifier, {"exited"}, 60)
            crash = poll(lambda: fault_incident("exit", "23"), 75)
            live = post(client, f"/deployments/{identifier}/actions/start")
            assert httpx.get(live["url"]).json() == {"fixture": kind}
            print("PASS actual Node crash produced exit-code evidence and the app recovered", flush=True)

            # Lower the disposable fixture's bound so OOM verification stays light on Windows.
            docker = ["docker", "--host", "npipe:////./pipe/docker_engine"]
            cid = live["container_id"]
            owned = subprocess.check_output([*docker, "inspect", "--format",
                                             '{{index .Config.Labels "io.stackpilot.container"}}', cid], text=True)
            assert owned.strip() == identifier
            subprocess.run([*docker, "update", "--memory", "160m", "--memory-swap", "160m", cid],
                           capture_output=True, check=True, timeout=30)
            try:
                httpx.post(live["url"] + "fixture-oom").raise_for_status()
                wait_deployment(client, identifier, {"exited"}, 60)
                oom = poll(lambda: fault_incident("oom", "OOMKilled=true"), 75)
            finally:
                subprocess.run([*docker, "update", "--memory", "512m", "--memory-swap", "512m", cid],
                               capture_output=True, check=True, timeout=30)
            (work / "fault-incidents.json").write_text(json.dumps([crash, oom], indent=2))
            post(client, f"/deployments/{identifier}/actions/start")
            print("PASS actual Docker OOM termination was recorded and the fixture limit was restored", flush=True)

            # Real Docker restart-policy failure loop (TC94).
            live_restart = client.get(f"/api/v1/deployments/{identifier}").json()
            rcid = live_restart["container_id"]
            subprocess.run([*docker, "update", "--restart=on-failure:3", rcid], capture_output=True, check=True, timeout=30)
            try:
                assert httpx.post(live_restart["url"] + "fixture-fail-next-start").json() == {"armed": True}
                httpx.post(live_restart["url"] + "fixture-crash").raise_for_status()
                restarts_inc = poll(lambda: fault_incident("restarts", "Restart counts"), 90)
                (work / "restarts-incident.json").write_text(json.dumps(restarts_inc, indent=2))
                recovered = wait_deployment(client, identifier, {"running"}, 90)
                assert httpx.get(recovered["url"]).json() == {"fixture": kind}
            finally:
                subprocess.run([*docker, "update", "--restart=no", rcid], capture_output=True, check=True, timeout=30)
            print("PASS actual Docker restart-count escalation was recorded", flush=True)
    before_stop_incidents = len(client.get("/api/v1/incidents", params={"deployment_id": identifier}).json())
    exact_button(ui, "Stop")
    wait_deployment(client, identifier, {"stopped"})
    if "--passwordless" in sys.argv:
        time.sleep(12)
        after_stop_incidents = len(client.get("/api/v1/incidents", params={"deployment_id": identifier}).json())
        assert after_stop_incidents == before_stop_incidents
        print("PASS intentional shutdown created zero false incidents", flush=True)
    exact_button(ui, "Start")
    wait_deployment(client, identifier, {"running"})
    exact_button(ui, "Restart")
    poll(lambda: ui.js("[...document.querySelectorAll('button')].some(b => b.textContent === 'Restart' && !b.disabled)"))
    live_url = client.get(f"/api/v1/deployments/{identifier}").json()["url"]
    assert httpx.get(live_url).json() == {"fixture": kind}
    if "--passwordless" in sys.argv and kind == "node":
        assert httpx.post(live_url + "fixture-fail-next-start").json() == {"armed": True}
    exact_button(ui, "Redeploy")
    replacement = poll(lambda: ui.js(
        f"location.pathname.includes({json.dumps(identifier)}) ? null : location.pathname.match(/^\\/dashboard\\/deployments\\/([a-f0-9]{{32}})$/)?.[1]"))
    ids.append(replacement)
    active = wait_deployment(client, replacement, {"running"}, 690)
    wait_deployment(client, identifier, {"stopped"})
    remove_in_browser, remove_in_api = replacement, identifier
    if "--rollback" in sys.argv:
        if "--passwordless" in sys.argv and kind == "node":
            failure = post(client, f"/deployments/{replacement}/rollback", {"target": identifier, "confirmed": True}, 503)
            assert failure["error"]["code"] == "CONTAINER_EXITED"
            assert httpx.get(active["url"]).json() == {"fixture": kind}
            print("PASS failed rollback kept the current container reachable", flush=True)
        ui.js("[...document.querySelectorAll('summary')].find(node => node.textContent === 'Deployment history and rollback').click()")
        exact_button(ui, "Load history")
        exact_button(ui, "Review rollback")
        exact_button(ui, "Confirm rollback")
        assert poll(lambda: deployment_id(ui) == identifier)
        restored = wait_deployment(client, identifier, {"running"})
        assert restored["image_id"] == row["image_id"]
        assert httpx.get(restored["url"]).json() == {"fixture": kind}
        wait_deployment(client, replacement, {"stopped"})
        remove_in_browser, remove_in_api = identifier, replacement
        print(f"PASS {kind}: browser rollback started its exact previous image", flush=True)
    exact_button(ui, "Remove container")
    exact_button(ui, "Confirm removal")
    wait_deployment(client, remove_in_browser, {"removed"}, 300)
    if "--passwordless" in sys.argv and "--rollback" in sys.argv:
        running = post(client, f"/deployments/{replacement}/actions/start")
        denied = post(client, f"/deployments/{replacement}/rollback", {"target": identifier, "confirmed": True}, 409)
        assert denied["error"]["code"] == "ROLLBACK_UNAVAILABLE"
        assert httpx.get(running["url"]).json() == {"fixture": kind}
        print("PASS rollback refused a removed artifact and left the current application up", flush=True)
    post(client, f"/deployments/{remove_in_api}/actions/remove")
    wait_deployment(client, remove_in_api, {"removed"}, 300)
    print(f"PASS {kind}: browser import, analysis, preview, approval, deploy, app/logs, stop/start/restart, redeploy, remove", flush=True)


def plan_for(client, path):
    preview = post(client, "/projects/preview", {"path": str(path)})
    project = post(client, "/projects/import", {"confirmation_token": preview["confirmation_token"]}, 201)
    post(client, f"/projects/{project['id']}/analyze")
    plan = post(client, f"/projects/{project['id']}/plans", status=201)
    assert plan.get("deployment_context_hash"), plan.get("deployment_blocker")
    return plan


def preserve_fixture(path):
    return {str(file.relative_to(path)): file.read_bytes() for file in path.rglob("*") if file.is_file()}


def main():
    work = Path(tempfile.mkdtemp(dir=ROOT, prefix=".stackpilot-qa-"))
    print(f"Deployment evidence: {work}", flush=True)
    sources, python, node = fixtures(work)
    baseline = preserve_fixture(sources)
    api_port, ui_port = free_port(), free_port()
    while api_port == ui_port:
        ui_port = free_port()
    env = dict(os.environ, STACKPILOT_DATA_DIR=str(work / "data"),
               STACKPILOT_API_PORT=str(api_port), STACKPILOT_UI_PORT=str(ui_port),
               STACKPILOT_NO_BROWSER="1", STACKPILOT_NO_PAUSE="1")
    passwordless = "--passwordless" in sys.argv
    if passwordless:
        env["STACKPILOT_LOCAL_SESSION"] = "1"
    base = f"http://localhost:{ui_port}"
    account = {"username": "fixture-browser", "password": uuid4().hex}
    ids = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        occupied_port = listener.getsockname()[1]
        with current_build(work, env), httpx.Client(base_url=base, timeout=55) as client:
            try:
                poll(lambda: http_ok(base + "/api/v1/health"), 120)
                if not passwordless:
                    post(client, "/auth/setup", account, 201)
                with sqlite3.connect(work / "data/stackpilot.db") as db:
                    assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007",)
                assert httpx.get(base + "/api/v1/deployments").status_code == 401
                if not passwordless:
                    assert client.get("/login", timeout=90).status_code == 200
                assert client.get("/dashboard/projects", timeout=90).status_code == 200
                bootstrap_grant = None
                with chromium(work) as (ui, _):
                    ui.call("Page.enable")
                    ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
                    if passwordless:
                        page = poll(lambda: next(iter((work / "data").glob(".bootstrap-*.html")), None))
                        bootstrap_grant = re.search(r'name="grant" value="([A-Za-z0-9_-]+)"', page.read_text())[1]
                        ui.call("Page.navigate", url=page.as_uri(), _timeout=60)
                        poll(lambda: ui.js("location.pathname") == "/dashboard"
                             and ui.js("document.querySelector('main h1')?.textContent?.trim()") == "Overview", 90)
                        responsive(ui, base + "/dashboard", "Overview")
                        ui.call("Emulation.setDeviceMetricsOverride", width=1280, height=850, deviceScaleFactor=1, mobile=False)
                        cookies = ui.call("Network.getCookies", urls=[base])["cookies"]
                        session = next(cookie for cookie in cookies if cookie["name"] == "stackpilot_session")
                        assert session["secure"] and session["httpOnly"]
                        client.headers["Cookie"] = f'{session["name"]}={session["value"]}'
                    else:
                        ui.go(base + "/login")
                        ui.form_login(account["username"], account["password"])
                        poll(lambda: ui.contains("fixture-browser") and ui.js("location.pathname") == "/dashboard")
                    ui.go(base + "/dashboard/projects")
                    exact_button(ui, "Authorize folder")
                    submit_folder(ui, sources, "Folder authorized.")
                    applications = ((node, "node"),) if "--node-only" in sys.argv else ((node, "node"), (python, "python"))
                    for path, kind in applications:
                        browser_project(ui, client, base, path, kind, work, ids, occupied_port)
                if bootstrap_grant:
                    credentials = (bootstrap_grant, session["value"])
                    for log_name in ("backend.log", "frontend.log"):
                        log_file = work / "data/launcher-logs" / log_name
                        if log_file.exists():
                            logs = log_file.read_text(encoding="utf-8", errors="replace")
                            assert not any(value in logs for value in credentials), log_name
                    history_db = work / "browser-profile/Default/History"
                    assert history_db.is_file(), "Chromium did not write a history database"
                    with sqlite3.connect(history_db.resolve().as_uri() + "?mode=ro", uri=True) as hdb:
                        urls = [row[0] for row in hdb.execute("SELECT url FROM urls")]
                    assert any(url.startswith(base + "/dashboard") for url in urls), "Chromium did not persist a dashboard visit"
                    assert not any(value in url for url in urls for value in credentials)
                    print("PASS bootstrap and session credentials absent from launcher logs and persistent Chromium URL history", flush=True)
                assert preserve_fixture(sources) == baseline
                with socket.create_connection(("127.0.0.1", occupied_port), timeout=2):
                    pass
                if "--failures" in sys.argv:
                    cancel_fixture = sources / "cancel-fixture"
                    shutil.copytree(node, cancel_fixture)
                    package = json.loads((cancel_fixture / "package.json").read_text())
                    package["scripts"]["postinstall"] = 'node -e "setTimeout(() => {}, 45000)"'
                    (cancel_fixture / "package.json").write_text(json.dumps(package))
                    plan = plan_for(client, cancel_fixture)
                    route = f"/plans/{plan['id']}"
                    decision = {"plan_hash": plan["plan_hash"]}
                    post(client, route + "/deploy", decision, 409)
                    post(client, route + "/approve", decision)
                    (cancel_fixture / "extra.js").write_text("// change after approval")
                    response = post(client, route + "/deploy", decision, 409)
                    assert response["error"]["code"] == "STALE_PLAN"
                    (cancel_fixture / "extra.js").unlink()
                    cancelled = post(client, route + "/deploy", decision, 202)
                    cid = cancelled["id"]
                    ids.append(cid)
                    post(client, route + "/deploy", decision, 409)
                    poll(lambda: "STACKPILOT_LIMITS_VERIFIED" in client.get(f"/api/v1/deployments/{cid}/logs").json()["build"], 120)
                    post(client, f"/deployments/{cid}/actions/cancel")
                    row = wait_deployment(client, cid, {"cancelled"})
                    poll(lambda: not client.get(f"/api/v1/deployments/{cid}").json()["cleanup_pending"], 120)
                    assert not row["url"]
                    for resource, label in (("container", "container"), ("container", "build"),
                                            ("image", "deployment"), ("image", "build"), ("network", "deployment")):
                        flags = ["--all"] if resource in {"image", "container"} else []
                        owned = subprocess.check_output(["docker", "--host", "npipe:////./pipe/docker_engine",
                                                         resource, "ls", *flags, "--filter", f"label=io.stackpilot.{label}={cid}",
                                                         "--format", "{{.ID}}"], text=True)
                        assert not owned.strip(), resource
                    print("PASS pre-approval rejection, stale source, duplicate jobs, cancellation, exact-label cleanup", flush=True)
            finally:
                for identifier in reversed(ids):
                    endpoint = f"/api/v1/deployments/{identifier}"
                    row = client.get(endpoint).json()
                    if row.get("status") in {"queued", "building", "starting", "cancelling"}:
                        client.post(endpoint + "/actions/cancel", headers=CSRF)
                        wait_deployment(client, identifier, {"cancelled", "failed", "running"}, 90)
                    def request_removal():
                        current = client.get(endpoint).json()
                        if current["status"] in {"removed", "removing"}:
                            return True
                        response = client.post(endpoint + "/actions/remove", headers=CSRF)
                        if (response.status_code == 409
                                and response.json()["error"]["code"] == "DEPLOYMENT_BUSY"):
                            return False
                        response.raise_for_status()
                        return True

                    poll(request_removal, 120)
                    wait_deployment(client, identifier, {"removed"}, 300)
    print("PASS disposable migration, anonymous rejection, unrelated occupied listener and original source preservation", flush=True)


if __name__ == "__main__":
    main()
