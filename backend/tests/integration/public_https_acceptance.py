"""Run the real Windows launcher, browser, Docker, Cloudflare and app databases."""

import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4

import httpx
from app.services.local_docker import LocalDocker

from backend.tests.integration.deployment_acceptance import (
    deployment_id, exact_button, fixtures, screenshot, submit_folder, wait_deployment,
)
from backend.tests.integration.phase3_screenshots import current_build
from backend.tests.integration.windows_acceptance import ROOT, chromium, free_port, http_ok, poll, post


PYTHON_APP = '''
from hashlib import sha256
from os import environ
from pathlib import Path
from secrets import token_hex
import sqlite3
from fastapi import Cookie, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI()
db_file = Path(environ["STACKPILOT_APP_DATA_DIR"]) / "fixture.sqlite3"
sessions = set()
with sqlite3.connect(db_file) as db:
    db.executescript("CREATE TABLE IF NOT EXISTS users (password_hash TEXT); CREATE TABLE IF NOT EXISTS notes (value TEXT);")

class Entry(BaseModel):
    value: str

@app.get("/", response_class=HTMLResponse)
def index():
    return "<h1>Public FastAPI fixture</h1>"

@app.post("/register", status_code=201)
def register(entry: Entry):
    with sqlite3.connect(db_file) as db:
        if db.execute("SELECT 1 FROM users").fetchone():
            raise HTTPException(409)
        db.execute("INSERT INTO users VALUES (?)", (sha256(entry.value.encode()).hexdigest(),))

@app.post("/login")
def login(entry: Entry, response: Response):
    with sqlite3.connect(db_file) as db:
        if not db.execute("SELECT 1 FROM users WHERE password_hash = ?", (sha256(entry.value.encode()).hexdigest(),)).fetchone():
            raise HTTPException(401)
    session = token_hex(24)
    sessions.add(session)
    response.set_cookie("fixture_session", session, secure=True, httponly=True, samesite="strict")

@app.api_route("/note", methods=["GET", "POST", "PUT", "DELETE"])
def note(request: Request, entry: Entry | None = None, fixture_session: str | None = Cookie(None)):
    if fixture_session not in sessions:
        raise HTTPException(401)
    with sqlite3.connect(db_file) as db:
        if request.method != "GET":
            db.execute("DELETE FROM notes")
            if request.method != "DELETE":
                db.execute("INSERT INTO notes VALUES (?)", (entry.value,))
        row = db.execute("SELECT value FROM notes").fetchone()
        return {"value": row[0] if row else None}
'''

NODE_APP = '''
const express = require("express");
const { DatabaseSync } = require("node:sqlite");
const { createHash, randomBytes } = require("node:crypto");
const { join } = require("node:path");
const app = express();
const db = new DatabaseSync(join(process.env.STACKPILOT_APP_DATA_DIR, "fixture.sqlite3"));
db.exec("CREATE TABLE IF NOT EXISTS users (password_hash TEXT); CREATE TABLE IF NOT EXISTS notes (value TEXT);");
const sessions = new Set();
const hash = value => createHash("sha256").update(value).digest("hex");
app.use(express.json({ limit: "2kb" }));
app.get("/", (_, res) => res.send("<h1>Public Express fixture</h1>"));
app.post("/register", (req, res) => {
  if (db.prepare("SELECT 1 FROM users").get()) return res.sendStatus(409);
  db.prepare("INSERT INTO users VALUES (?)").run(hash(req.body.value));
  res.sendStatus(201);
});
app.post("/login", (req, res) => {
  if (!db.prepare("SELECT 1 FROM users WHERE password_hash = ?").get(hash(req.body.value))) return res.sendStatus(401);
  const session = randomBytes(24).toString("hex");
  sessions.add(session);
  res.cookie("fixture_session", session, { secure: true, httpOnly: true, sameSite: "strict" }).sendStatus(200);
});
app.all("/note", (req, res) => {
  const session = req.headers.cookie?.match(/(?:^|; )fixture_session=([a-f0-9]+)/)?.[1];
  if (!sessions.has(session)) return res.sendStatus(401);
  if (req.method !== "GET") {
    db.exec("DELETE FROM notes");
    if (req.method !== "DELETE") db.prepare("INSERT INTO notes VALUES (?)").run(req.body.value);
  }
  res.json({ value: db.prepare("SELECT value FROM notes").get()?.value ?? null });
});
app.listen(3000, "0.0.0.0");
'''


def wait_public(client, identifier, previous=None):
    def verified():
        row = client.get(f"/api/v1/deployments/{identifier}").json()
        if row["status"] in {"failed", "cancelled"}:
            raise AssertionError((row["status"], row["error_code"]))
        public = row["public_access"]
        if public and public["status"] == "verified" and public["url"] != previous:
            assert re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", public["url"])
            return public["url"]
    return poll(verified, 200)


DOCKER = ["docker", "--host", "npipe:////./pipe/dockerDesktopLinuxEngine"]


def docker_output(*args):
    return subprocess.check_output([*DOCKER, *args], text=True, timeout=15).strip()


def owned_tunnel(identifier):
    sidecar = docker_output("ps", "-q", "--no-trunc", "--filter", f"label=io.stackpilot.quick-tunnel={identifier}",
                            "--filter", f"name=^/stackpilot-{identifier}-tunnel$")
    assert re.fullmatch(r"[a-f0-9]{64}", sidecar)
    return sidecar


def revoked(url, removed_sidecar):
    def gone():
        try:
            return httpx.get(url, timeout=4, headers={"Cache-Control": "no-cache"}).status_code >= 500
        except httpx.TransportError:
            return True
    poll(gone, 45)
    assert not docker_output("ps", "-aq", "--no-trunc", "--filter", f"id={removed_sidecar}")


def exercise(ui, client, base, path, kind, work, deployments):
    ui.go(base + "/dashboard/projects")
    exact_button(ui, "Import project")
    submit_folder(ui, path, "Project imported.")
    link = f"[...document.querySelectorAll('main a')].find(a => a.textContent === {json.dumps(path.name)})"
    poll(lambda: ui.js(f"!!({link})"))
    ui.js(f"({link}).click()")
    exact_button(ui, "Run analysis")
    poll(lambda: ui.contains("Analysis complete."))
    exact_button(ui, "Generate plan")
    poll(lambda: ui.contains("Plan generated."))
    assert ui.js("[...document.querySelectorAll('button')].find(b => b.textContent.includes('Approve public deployment')).disabled")
    ui.js("document.querySelector('fieldset input[type=checkbox]').click()")
    exact_button(ui, "Approve public deployment and build")
    try:
        identifier = deployment_id(ui)
    except AssertionError as exc:
        message = ui.js("document.querySelector('main [role=alert]')?.textContent")
        raise AssertionError(message or "Deployment page did not open") from exc
    deployments.append(identifier)
    row = wait_deployment(client, identifier, {"running"}, 690)
    url = wait_public(client, identifier)
    poll(lambda: ui.js("document.querySelector('a[href$=\".trycloudflare.com\"]')?.href") == url + "/", 20)
    screenshot(ui, work, f"{kind}-public")
    ui.call("Emulation.setDeviceMetricsOverride", width=390, height=850, deviceScaleFactor=1, mobile=True)
    assert ui.js("document.documentElement.scrollWidth <= innerWidth")
    screenshot(ui, work, f"{kind}-mobile")
    ui.call("Emulation.clearDeviceMetricsOverride")
    ui.go(url + "/")
    poll(lambda: ui.contains(f"Public {kind} fixture"))
    print(f"{kind}: browser reached the verified Cloudflare HTTPS address", flush=True)
    if kind == "FastAPI":
        (work / "active-fixture-url.txt").write_text(url, encoding="ascii")

    password = uuid4().hex
    with httpx.Client(base_url=url, timeout=15) as public:
        assert public.get("/api/v1/deployments").status_code == 404
        assert public.get("/note").status_code == 401
        assert public.post("/register", json={"value": password}).status_code == 201
        assert public.post("/login", json={"value": uuid4().hex}).status_code == 401
        assert public.post("/login", json={"value": password}).status_code == 200
        assert public.post("/note", json={"value": "first"}).json() == {"value": "first"}
        assert public.get("/note").json() == {"value": "first"}
        assert public.put("/note", json={"value": "updated"}).json() == {"value": "updated"}

    ui.go(f"{base}/dashboard/deployments/{identifier}")
    sidecar = owned_tunnel(identifier)
    if kind == "FastAPI":
        subprocess.run([*DOCKER, "kill", sidecar], check=True, capture_output=True, timeout=12)
        poll(lambda: ui.contains("The Cloudflare tunnel stopped."), 45)
        recovered_url = wait_public(client, identifier, url)
        revoked(url, sidecar)
        url = recovered_url
        sidecar = owned_tunnel(identifier)
        print("FastAPI: the tunnel recovered automatically after its disposable container was killed", flush=True)
    exact_button(ui, "Restart Tunnel")
    new_url = wait_public(client, identifier, url)
    revoked(url, sidecar)
    sidecar = owned_tunnel(identifier)
    exact_button(ui, "Restart")
    app_restarted_url = wait_public(client, identifier, new_url)
    revoked(new_url, sidecar)
    sidecar = owned_tunnel(identifier)
    if kind == "Express":
        project = client.get(f"/api/v1/projects/{row['project_id']}").json()
        replacement = post(client, f"/deployments/{identifier}/redeploy", {
            "plan_hash": project["latest_plan"]["plan_hash"], "public_consent": True,
        }, 202)
        identifier = replacement["id"]
        deployments.append(identifier)
        row = wait_deployment(client, identifier, {"running"}, 690)
        app_restarted_url, previous_url = wait_public(client, identifier, app_restarted_url), app_restarted_url
        revoked(previous_url, sidecar)
        ui.go(f"{base}/dashboard/deployments/{identifier}")
        print("Express: replacement built a new image and verified a new address", flush=True)
        sidecar = owned_tunnel(identifier)
        # The candidate changes its SQLite data, then exits before health succeeds.
        source = path / "app.js"
        source.write_text(NODE_APP.replace("const sessions = new Set();",
                                          'db.exec("DELETE FROM notes"); process.exit(37);'), encoding="utf-8")
        project_route = f"/projects/{row['project_id']}"
        post(client, project_route + "/analyze")
        plan = post(client, project_route + "/plans", status=201)
        post(client, f"/plans/{plan['id']}/approve", {"plan_hash": plan["plan_hash"]})
        failed = post(client, f"/deployments/{identifier}/redeploy", {"plan_hash": plan["plan_hash"], "public_consent": True}, 202)
        deployments.append(failed["id"])
        poll(lambda: client.get(f"/api/v1/deployments/{failed['id']}").json()["status"] == "failed", 690)
        restored = wait_public(client, identifier, app_restarted_url)
        revoked(app_restarted_url, sidecar)
        app_restarted_url = restored
        sidecar = owned_tunnel(identifier)
        print("Express: failed candidate changed its copy; the original data and app were restored", flush=True)
    with httpx.Client(base_url=app_restarted_url, timeout=15) as public:
        assert public.post("/login", json={"value": password}).status_code == 200
        assert public.get("/note").json() == {"value": "updated"}
        assert public.delete("/note").json() == {"value": None}
    print(f"{kind}: registration, login, protected CRUD, SQLite persistence and tunnel recovery passed", flush=True)

    exact_button(ui, "Stop Public Access")
    revoked(app_restarted_url, sidecar)
    state = client.get(f"/api/v1/deployments/{identifier}").json()
    assert state["public_access"] is None
    assert httpx.get(state["url"], timeout=5).status_code == 200
    print(f"{kind}: public access revoked while local application stayed running", flush=True)


def clean_fixtures(client, deployments):
    failure = False
    volumes = {}
    for identifier in deployments:
        try:
            row = client.get(f"/api/v1/deployments/{identifier}").json()
            volumes.setdefault(row["project_id"], set()).add(identifier)
            def remove():
                response = client.post(f"/api/v1/deployments/{identifier}/actions/remove", headers={"X-StackPilot-Request": "1"})
                return response.status_code == 200
            poll(remove, 45)
            wait_deployment(client, identifier, {"removed"})
        except (AssertionError, httpx.HTTPError, KeyError):
            print(f"Disposable deployment cleanup could not be confirmed for {identifier}.", flush=True)
            failure = True
    for project, identifiers in volumes.items():
        try:
            owned = docker_output("volume", "ls", "--filter", f"label=io.stackpilot.project-data={project}",
                                  "--format", "{{.Name}}").splitlines()
            for revision in [None, *identifiers]:
                name = LocalDocker("0" * 32).volume_name(project, revision)
                if name in owned:
                    docker_output("volume", "rm", name)
        except (subprocess.SubprocessError, ValueError):
            print(f"Disposable volume cleanup could not be confirmed for {project}.", flush=True)
            failure = True
    return not failure


def main():
    work = Path(tempfile.mkdtemp(dir=ROOT, prefix=".stackpilot-qa-"))
    print("Disposable HTTPS evidence:", work, flush=True)
    sources, python, node = fixtures(work)
    (python / "main.py").write_text(PYTHON_APP, encoding="utf-8")
    (node / "app.js").write_text(NODE_APP, encoding="utf-8")
    api_port, ui_port = free_port(), free_port()
    while api_port == ui_port:
        ui_port = free_port()
    base = f"http://localhost:{ui_port}"
    env = dict(os.environ, STACKPILOT_DATA_DIR=str(work / "data"), STACKPILOT_API_PORT=str(api_port),
               STACKPILOT_UI_PORT=str(ui_port), STACKPILOT_NO_BROWSER="1", STACKPILOT_NO_PAUSE="1",
               STACKPILOT_LOCAL_SESSION="0")
    account = {"username": "public-https-fixture", "password": uuid4().hex}
    deployments = []
    with current_build(work, env), httpx.Client(base_url=base, timeout=55) as client:
        try:
            poll(lambda: http_ok(base + "/api/v1/health"), 120)
            with sqlite3.connect(work / "data/stackpilot.db") as db:
                assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("0007",)
            post(client, "/auth/setup", account, 201)
            authorization = post(client, "/import-roots/preview", {"path": str(sources)})
            post(client, "/import-roots/confirm", {"confirmation_token": authorization["confirmation_token"]}, 201)
            with chromium(work) as (ui, _):
                ui.go(base + "/login")
                ui.form_login(account["username"], account["password"])
                poll(lambda: ui.js("location.pathname") == "/dashboard", 60)
                for path, kind in ((python, "FastAPI"), (node, "Express")):
                    exercise(ui, client, base, path, kind, work, deployments)
        finally:
            failed = sys.exc_info()[0] is not None
            assert clean_fixtures(client, deployments) or failed


if __name__ == "__main__":
    main()
