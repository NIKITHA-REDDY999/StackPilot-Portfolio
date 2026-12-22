# Local deployment engine

## Use it

Run Start-StackPilot.bat with Docker Desktop's Linux Engine running. Import and analyze a project, generate a new plan, preview the generated Dockerfile and approve the plan. Select **Build and deploy**. The Deployments page reports the durable phase, assigned local port, image, container, logs and an on-demand Docker usage sample. Open the application from that page. Stop, start, restart or remove a managed container there. Redeploy builds the latest approved plan and waits for the replacement to answer on its own port before attempting to stop the previous container. The previous container stays available if its replacement fails.

Plans generated before this revision must be generated and approved again. The reviewed hash covers both generated build instructions and the exact bounded source snapshot. StackPilot denies execution without the matching approval and recomputes the snapshot before sending any data to Docker. It uses its generated Dockerfile and does not execute a repository Dockerfile. Current support is the generated Python 3.12 or Node.js 22 patterns. Projects that require secret injection, local packages outside the snapshot, private registry credentials or assets outside the snapshot allowlist need a different workflow.

## Limits and lifecycle

Revision 0003 adds the deployments table and a partial unique index for one active build. The Windows launcher migrates the existing file at startup. Existing users, project records and approved plans are preserved. Each deployment is linked to its project and plan. Build logs, phase, ports, image and container identifiers and cleanup intent live in SQLite. Runtime logs use Docker's bounded local log driver. StackPilot preserves a bounded tail when it can read the managed container before cleanup. Progress shows the current phase rather than a measured build completion percentage.

The local Windows named-pipe adapter sends a capped tar archive. The generated build begins with a Linux cgroup preflight before any project or dependency instruction. Builds have a 1 GiB cap with swap disabled, a quota of one CPU, and a ten-minute deadline. Each build has its own bridge network and can reach public dependencies. Apps run as non-root with all capabilities dropped, no host mounts or Docker socket, 512 MiB RAM, one CPU and 256 processes. Apps publish on 127.0.0.1 through a Docker-assigned port. Ready means the container answered an HTTP request at its root route. This is a reachability probe and does not follow redirects.

Build cancellation stops the owned CLI operation. The reconciler removes only containers with the runtime-specific label and expected name, or build containers bearing the build label on the dedicated build network. It also removes the exact owned image tags and untagged intermediate images. It refuses to remove a deployment image that has acquired an unrelated tag. If the Engine is unavailable, SQLite keeps cleanup intent. Opening Deployments or the dashboard after restart reconciles interrupted rows, resumes cleanup and inspects surviving containers. Stopping StackPilot intentionally leaves running applications available.

Build output and fetched runtime output are bounded and apply supported redaction patterns. Arbitrary application output can still contain secrets known to the application. Keep credentials out of source and application output. Do not manually expose a running app over a nonlocal interface. Dashboard app links use the alternate loopback hostname to avoid sending the dashboard's host-only cookie to the app.

## API

Authenticated endpoints remain behind the Next.js proxy. Mutations retain the CSRF header.

- POST /api/v1/plans/{id}/deploy requires the current plan hash and its approval.
- GET /api/v1/deployments and GET /api/v1/deployments/summary report authorized history and counts.
- GET /api/v1/deployments/{id}, /logs and /usage report status, logs and one-shot measurements.
- POST /api/v1/deployments/{id}/redeploy uses the current approved plan.
- POST /api/v1/deployments/{id}/actions/{action} handles start, stop, restart, cancel and remove.

The launcher runs a single backend process. The legacy Linux Docker builder must be available and honor its limits. The CLI uses an empty configuration directory so credentials and proxy defaults from the user's Docker CLI profile do not get forwarded to build or runtime operations. The platform has no fallback to an unverified or unconstrained builder.
