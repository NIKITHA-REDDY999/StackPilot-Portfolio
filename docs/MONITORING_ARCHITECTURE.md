# Monitoring architecture

Phase 4 adds deployment sampling, period-based charts, a historical API, health checks and incident collection. Acceptance evidence for each case is tracked in the test report (private test evidence).

## Collection

The launcher starts one worker per Windows data directory using an exclusive file lock. The default interval is 10 seconds per deployment. One pass takes up to six due deployments. More deployments or a slow Docker Engine can increase the time between samples. The worker verifies the owned container before reading it. Docker and HTTP calls run outside SQLite write transactions. Failed deployments are revisited for diagnostic evidence every five minutes.

Record CPU, memory and limit, network and disk counters where Docker reports them, lifecycle state, uptime, restart count, exit code, OOM status and Docker-native health. Record the sample time and preserve unavailable values as null. Host CPU, memory and disk data come from Windows and are labeled separately from Docker VM and container data.

## Application health

Reconcile the configured check against a verified container with an actual Docker-published `127.0.0.1` port. Accept an HTTP path or a TCP check for that binding. Do not accept arbitrary hosts or follow redirects. Bound check time and response bytes. Count consecutive success and failure results, track the latest times and apply a startup grace period. Suppress final health alerts for deliberate lifecycle stops.

## Persistence and API

Revision `0004` adds configuration, metric samples, incidents and timeline entries. Samples have indexed deployment and time columns. `STACKPILOT_METRIC_RETENTION_DAYS` accepts an integer from one to seven and defaults to seven. The worker also trims records above a 200,000-row working limit in small batches. SQLite calculates chart buckets, minimums, maximums and averages from measured values. Owner checks apply to all deployment history queries. The dashboard distinguishes unavailable values from zero and marks old samples as stale.

## Verification

The first real Python fixture reported CPU 3.62%, memory 34,382,807 bytes against a 536,870,912-byte limit, network counters of 2,960 received and 1,190 transmitted bytes, zero reported block I/O in that sample, and HTTP 200 in 15 ms. These are point measurements from Docker and the health probe. A timed soak is required to establish monitoring overhead. Disposable measurement (private test evidence).
