# StackPilot Phase 2

Phase 2 adds local folder authorization, project import, static readiness reports, and versioned plan review. Every operation uses the existing same-origin Next.js rewrite and session cookie. This phase has no deploy endpoint, Docker integration, or imported-code execution.

## Start StackPilot on Windows

From the repository root, open two PowerShell terminals. If you already have a StackPilot account, use it after running the migration. Revision 0002 adds tables to revision 0001 and preserves the existing authentication records.

Backend terminal

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Frontend terminal

```powershell
Set-Location frontend
npm.cmd run dev
```

Open [StackPilot](http://localhost:3000), sign in, and select **Import project**. The first import prompts you to authorize a folder. Paste the absolute path to a dedicated local source folder such as `C:\Users\you\projects`, preview it, and confirm. Select **Import project** again, enter the project path, preview it, and confirm. Open the project card and select **Run analysis**. Generate a plan and review the proposed commands, limits, and blockers. Approve an eligible plan or reject it. **Remove project** archives the StackPilot record and preserves the source folder. Revoking a grant disables new analysis and approval for its projects.

A small FastAPI project can use `main.py` with a top-level `app = FastAPI()`, a `requirements.txt` declaring FastAPI and Uvicorn, and `[project].requires-python` in `pyproject.toml`. A small Express project can use `package.json` with a Node version range, Express dependency and start script, an npm lockfile, and an explicit app listening port. Existing files are sufficient for scanning. Dependency installation is unnecessary for this check.

## Implemented API

All paths below are relative to `/api/v1`. All require a session. POST and DELETE requests also carry the existing CSRF header.

- `GET /import-roots`, `POST /import-roots/preview`, `POST /import-roots/confirm`, and `DELETE /import-roots/{id}` manage the initially empty, per-user folder grants.
- `POST /projects/preview` accepts an absolute `path`. `POST /projects/import` accepts the single-use `confirmation_token` returned by preview. Folder grants and project imports use different token purposes.
- `GET /projects`, `GET /projects/{id}`, and `POST /projects/{id}/archive` list, view, and archive project records.
- `POST /projects/{id}/analyze`, `GET /projects/{id}/analyses/latest`, and `GET /analyses/{id}` create or read static reports.
- `POST /projects/{id}/plans`, `GET /plans/{id}`, and `POST /plans/{id}/approve` or `/reject` support review. Decisions use the displayed `plan_hash`. Approval accepts only the hash. Environment values belong to a later phase.

## Storage and behavior

Revision `0002_project_intelligence` adds allowed roots, confirmation previews, projects, analyses, deployment plans, and approvals. Each report stores the weighted checks and evidence together in a JSON column. This differs from the proposed separate check and finding rows. Plan versions are per project. Approval is a separate record. Reanalysis of changed inputs or generation of a replacement plan supersedes the prior plan while retaining historical decisions.

A preview token is owner-bound, expires after ten minutes, and is stored only as a hash. The import and scan boundary rejects sensitive folders, UNC and device paths, traversal, alternate data streams, and reparse points. File reads check the opened handle's resolved path and file identity. Source access is read-only. The scanner limits traversal to 2,000 entries, eight nested levels, 200 KB per file, and 8 MB of content. A cooperative three-second deadline is checked between filesystem operations. Excluded paths include dependency caches, build outputs, and secret files. Template values, manifest bodies, and raw scripts stay out of reports.

The score uses the existing PRD weights and reports assessed coverage. Missing evidence can produce an unknown check and can block approval. Runtime limits are proposed policy. No runtime measurements are available in Phase 2. The analysis uses manifest signals, conventional entry points, and bounded static scans. Dynamic framework configuration, arbitrary application layouts, and secret discovery cannot be established by this scan. Django and React can be recognized. Approval is narrower and requires a supported server pattern, a known port and runtime, and a supported dependency installation plan. Existing Dockerfiles are identified for manual review. No buildable Dockerfile is emitted in this phase.

Approval rescans the same bounded inputs and verifies the stored plan hash. The fingerprint covers scanned content, not a future Docker build context. Reports reflect the last scan. Scan again after changing source files.

## Verification commands

```powershell
Push-Location backend
$env:STACKPILOT_DATA_DIR = Join-Path $env:TEMP ('stackpilot-tests-' + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m pytest -q
Remove-Item Env:STACKPILOT_DATA_DIR
Pop-Location

Push-Location frontend
node --test tests/*.test.mjs
.\node_modules\.bin\tsc.cmd --noEmit
npm.cmd run build
Pop-Location
```

The HTTP smoke test requires a freshly migrated disposable backend and a running frontend configured to proxy to it. Pass a writable local fixture parent outside sensitive directories. From `backend`, run `python -m tests.integration.proxy_smoke http://127.0.0.1:3000 C:\path\to\test-projects`. It exercises setup, login, import, report generation, approval, archival, and logout through the frontend port.

## Implementation record

- Added backend files `backend/alembic/versions/0002_project_intelligence.py`, `backend/app/db/projects.py`, `backend/app/api/projects.py`, `backend/app/services/project_files.py`, and `backend/app/services/project_intelligence.py`.
- Updated `backend/alembic/env.py` and `backend/app/main.py` to register the new models and routes.
- Added `frontend/lib/projects.ts`, `frontend/app/dashboard/projects.tsx`, and `frontend/app/dashboard/projects/[projectId]/page.tsx`. Updated `frontend/lib/api.ts`, `frontend/app/dashboard/page.tsx`, and `frontend/app/globals.css`.
- Added `backend/tests/unit/test_projects.py`, `backend/tests/integration/proxy_smoke.py`, and `frontend/tests/projects.test.mjs`.
- Added `docs/PHASE_2.md`. Updated `README.md`, `docs/API_DESIGN.md`, `docs/DATABASE_DESIGN.md`, `docs/SECURITY_DESIGN.md`, and `docs/IMPLEMENTATION_ROADMAP.md`.

The migration upgraded a temporary SQLite database from 0001 to 0002 and passed `alembic check`. The backend suite passed 40 tests. The sandbox prevented creation of a real Windows junction, so that test was skipped. The test for reparse-point rejection in a parent path passed. Four frontend tests and the TypeScript check passed. Next.js built into a fresh output directory to preserve the existing Windows build cache. The production proxy smoke test passed against a disposable migrated database. The installed application database still needs the migration command above.
