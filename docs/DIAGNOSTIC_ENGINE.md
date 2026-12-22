# Diagnostic engine

Diagnostics use rules over recorded Docker state, HTTP or TCP health checks, resource samples and sanitized build and runtime logs. The acceptance report lists which conditions have a real fixture result. Acceptance report (private test evidence).

- A Docker `OOMKilled` flag confirms an out-of-memory termination. A high memory sample only establishes elevated usage.
- A nonzero exit code establishes that a container exited with an error. It does not establish which application fault caused the exit. An explicit, sanitized startup error can strengthen the diagnosis.
- Repeated failures require consecutive checks or a measured increase in Docker's restart counter. A single failed probe or high CPU reading does not establish a sustained problem.
- A clean status from the Docker version command alone does not establish runtime availability. A confirmed timeout or unavailability from a real inventory or inspection call supports an Engine availability diagnosis.
- Dependency installation, an invalid startup command, a missing entry point and missing configuration require supporting evidence. A generic build or start failure remains generic when the evidence does not support a more specific cause.

Each diagnostic identifies the project and deployment, timestamp, severity, evidence, cause confidence, recommended action and resolution status. Recommendations are advisory. The backend never applies source changes or executes a recommendation automatically.
