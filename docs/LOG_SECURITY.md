# Deployment log security

StackPilot reads build output from the managed Docker command and runtime logs from the container whose ownership it verifies. The adapter strips ANSI escape sequences and non-printable controls before sanitizing text. The API requires the deployment's owner session and applies the sanitizer again to stored logs, including logs captured by older versions. This read-time protection leaves the existing database records intact.

Known patterns include password and token assignments, quoted JSON credential fields, Basic and Bearer authorization, cookie headers, authenticated connection URLs and private-key blocks. Matching content is replaced with `[redacted]`. The live deployment view and its copy control use the sanitized API response.

The command adapter keeps a rolling output window of up to 64 KiB. New build output receives UTC timestamps at capture. The adapter omits oversized build lines instead of returning their fragments. Runtime reads request the last 150 lines. Runtime containers use Docker's `local` log driver with a 1 MiB maximum per file and two files. A removed deployment can retain its last sanitized runtime snapshot in SQLite. Build and runtime output are stored separately.

Pattern matching has limits. An application can log an unlabelled secret, an encoded value or a value split across multiple log records. Avoid logging secrets at the source. Docker retains its own local logs, and historical database rows may contain output collected before a pattern was added. The API sanitizer does not rewrite those underlying stores.

The deployment view offers search, UTC time filtering, explicit error and warning markers, a refresh toggle, copying and sanitized text export. Older build captures without timestamps remain visible when no time filter is applied. The backend suite checks synthetic credential formats and verifies that an authenticated API request cannot retrieve a synthetic secret persisted under an older format. See the acceptance report (private test evidence) for test coverage.
