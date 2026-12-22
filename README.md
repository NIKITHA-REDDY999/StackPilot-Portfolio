# StackPilot

**Run a local Python or Node.js project in Docker, then see what actually happened.** StackPilot brings project analysis, a human approval step, deployment and troubleshooting into one Windows workspace.

A project can score well during analysis and still fail to start. StackPilot keeps the source review, build output and live health checks separate so you can trace a failure to the right step.

![StackPilot overview with two analyzed projects and no deployments yet](docs/images/overview.png)

*Chromium capture from an isolated local session. StackPilot analyzed the included FastAPI and Express test projects. The scores describe their source files. Neither project had been deployed in this session.*

[Windows setup](#start-on-windows) · [First deployment](#deploy-your-first-app) · [Interview walkthrough](#interview-walkthrough) · [Limitations](#data-and-limitations)

## Architecture

```mermaid
flowchart TD
    UI["Browser · Next.js and React"] -->|Same-origin /api/v1| API["FastAPI · local session and permissions"]
    API -->|Authorized read| Source["Selected project folder"]
    API -->|Analysis, approvals and history| DB[("SQLite")]
    API -->|Approved plan| Engine["Deployment worker"]
    Engine -->|Build and start| App["Docker application on loopback"]
    App -->|Health and resource samples| Monitor["Monitoring and incident rules"]
    Monitor --> DB
    API --> Help["Local diagnostics"]
    Help -. Filtered context with consent .-> Groq["Optional Groq response"]
    Tunnel["Optional Cloudflare Quick Tunnel"] -. Explicit public approval .-> App
```

| Decision | Reason |
| --- | --- |
| Next.js, React and TypeScript | The browser uses one local origin for pages and API requests. The UI can show the stages of a deployment without handling Docker credentials. |
| FastAPI and Pydantic | Validate requests and enforce permissions in Python before reading a folder or acting on a container. |
| SQLAlchemy, SQLite and Alembic | Store project history and incidents on one machine without running a database server. Migrations update the schema between versions. |
| Docker Desktop | Build approved projects with generated instructions, apply resource limits and keep application processes separate from the launcher. |
| Local rules and optional Groq | Keep troubleshooting available offline. A cloud response can explain selected evidence but cannot approve or execute a deployment. |

## What you can do

- Authorize a project folder, import a project and inspect detected frameworks, dependencies, configuration risks and readiness scores.
- Review a generated deployment plan before approving or rejecting it. Follow the build, inspect logs and open the running app.
- Stop, start, restart, redeploy or remove managed containers. Review rollback to a retained, eligible image.
- Compare project readiness and deployment status in light or dark mode. Inspect measured CPU, memory and health, review incidents and troubleshoot failures.
- Ask about the selected deployment using offline diagnostics or optional Groq assistance. The conversation distinguishes local facts, cloud answers and combined guidance.

## Start on Windows

Already set up? Open Docker Desktop, wait for the Linux engine to be ready, then double-click **Start-StackPilot.bat**. Keep the launcher window open. Use **Stop-StackPilot.bat** for a controlled shutdown.

### First-time setup

Use Windows with Python 3.12 and the `py` launcher, Node.js 24 with npm, Git and Docker Desktop in Linux container mode. Use a trusted checkout. Keep runtime data outside synced folders.

Open PowerShell in the repository root. For a new checkout, run the following once.

```powershell
py -3.12 -m venv backend\.venv
.\backend\.venv\Scripts\python.exe -m pip install -e .\backend
Push-Location frontend
npm.cmd ci
Pop-Location
```

Double-click **Start-StackPilot.bat**. The launcher applies pending database migrations, checks the API and browser connection, then opens [the local dashboard](http://localhost:3000/dashboard). On a new database it creates a local owner during first sign-in. If multiple owners exist, select one in the launcher.

The Windows account is the trust boundary. The launcher opens a single-use sign-in page. If your session expires, run the launcher again. Do not share that page, forward the dashboard ports or publish the Docker daemon.

| Component | Default |
| --- | --- |
| Browser interface | `http://localhost:3000` |
| FastAPI | `http://127.0.0.1:8000` |
| Browser API requests | `/api/v1/` through Next.js |
| Local application data | `%LOCALAPPDATA%\StackPilot` |

If startup fails, check `%LOCALAPPDATA%\StackPilot\launcher-logs` locally. If a port is occupied, identify its owner before stopping anything. Check [the browser-to-API connection](http://localhost:3000/api/v1/health) for `api` and `database` values of `ok`.

## Deploy your first app

1. In **Projects**, authorize a folder you trust. Review the folder preview before confirming. New installations start with no authorized folders.
2. Import the project and run analysis. Review the detected runtime, dependencies, port and blockers. A readiness score is a static assessment. Runtime measurements appear only after collection.
3. Review the generated plan and approve it for local deployment. Choose **Build and deploy**. If the source changes, repeat analysis and review.
4. Follow progress in **Deployments**. Check the build log and health result before opening the app. Use the supplied link to preserve browser cookie separation.
5. Use **Monitoring** and **Incidents** to investigate problems. Missing measurements alone cannot establish a failure cause.

### Optional public access for an application

The local workflow does not require a tunnel. To opt in, first review the [Cloudflare Quick Tunnel limitations](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/). With Docker Desktop running, download the exact image expected by this checkout once.

```powershell
docker pull docker.io/cloudflare/cloudflared@sha256:cfe98613e211b393c5dd7dfd7adc4d302a16d87d7601b5f193edf343cc1e0254
```

Confirm public exposure when reviewing the plan and choose **Approve public deployment and build**. StackPilot checks the app locally, creates the tunnel and checks the HTTPS response before displaying a verified address. Use **Stop Public Access** to revoke sharing.

Anyone with the link can reach the exposed app. Protect private content with the app's own authentication. Temporary addresses can change after restart. Keep the computer awake, online and running Docker. After interruptions, verify container status and the current URL before sharing it again. No public hosting of the management dashboard is required or covered by this guide.

### Optional AI assistance

Select a project and deployment in **AI Assistant**. Offline help requires no API key. For cloud help, use **Settings** to save a Groq Free key locally, check your account has no paid billing enabled, then review **Allow Groq** in the selected conversation. Each **Ask Groq** submission permits relevant filtered context, including the interpreted topic, selected project facts, measurements or fixed diagnostic matches. The original question, raw source, logs and database records stay local.

Storage answers keep local evidence separate from Groq's suggested verification question. A database dependency or volume mapping cannot prove where an app writes its records. The assistant reports fallback reasons when cloud assistance is unavailable or unsafe. It cannot execute commands. Free-tier limits apply.

![AI Assistant project selector before a question is sent](docs/images/assistant.png)

*The same isolated workspace before selecting a project. No cloud request was needed for this capture.*

## Interview walkthrough

Allow about three minutes plus build time. Prepare a small trusted FastAPI or Express project without credentials. For a short live slot, build it once beforehand and keep the successful deployment available.

1. **Show the decision.** Open the project, run analysis and point out a detected dependency, the proposed start command and the port. Explain which detail you would check before approval.
2. **Prove the deployment.** Approve a local plan and start the build. Follow its log. Once healthy, open the app and perform a real request. If the build is still running, switch to the prepared deployment and say so.
3. **Trace the request.** Open runtime logs and the latest monitoring sample. Explain the difference between a readiness score and measured memory usage. Missing telemetry does not prove a crash.
4. **Explain recovery.** Show an existing incident or deployment history. If an earlier verified image is retained, explain how rollback uses it. Rolling back an image does not restore database contents.
5. **Finish offline.** Ask the assistant “Where is this project's data stored?” Show which details are supported by the project and which need confirmation. Keep cloud sharing and public access off during the interview.

## Data and limitations

- Treat logs as private. Redaction handles known patterns but cannot recognize every secret printed by application code. Review exports before sharing them.
- The dashboard is intended for a trusted local Windows account. Public app links do not turn it into a remote management service.

- StackPilot uses SQLite, SQLAlchemy and Alembic. Keep the data directory, keys, credentials, logs and workspaces private. Back up the stopped installation before upgrades. Some protected credentials are tied to the Windows user.
- Application data is separate from StackPilot's database. Only files written to the configured persistent location benefit from that volume. A replacement may pause an app to copy its volume. Back up important application data separately.
- The deployment engine supports specific generated Python 3.12 and Node.js 22 build patterns. Arbitrary Dockerfiles, private dependency registries and projects requiring unsupported secrets or external files may be blocked. Container limits do not make hostile code safe.
- This is local development software. Docker or host interruptions can leave containers exited. Check **Deployments** and start intended apps explicitly if necessary. Continuous hosting and automatic recovery of every workload are not guaranteed.
- No paid AI provider, domain or cloud host is required for the local workflow. Check Docker Desktop licensing for your use.

## Development checks

Run from the repository root with the development dependencies installed. Use a disposable data directory for integration tests. The default Windows launcher is the supported way to start the full application.

```powershell
.\backend\.venv\Scripts\python.exe -m pip install -e ".\backend[test]"
Push-Location backend
.\.venv\Scripts\python.exe -m pytest -q
Pop-Location
Push-Location frontend
node --test tests/*.test.mjs
npm.cmd run lint
npm.cmd run build
npx.cmd --no-install tsc --noEmit
Pop-Location
```

See [project import](docs/PHASE_2.md), [deployment engine](docs/DEPLOYMENT_ENGINE.md), [local sign-in](docs/LOCAL_SESSION_SECURITY.md), [monitoring](docs/MONITORING_ARCHITECTURE.md) and [log security](docs/LOG_SECURITY.md).

