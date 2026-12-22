"""Read-only deployment advice from recorded measurements and log signatures."""

from dataclasses import dataclass
import time

from sqlalchemy import select

from app.db.monitoring import MetricSample, MonitoringConfig
from app.services.local_docker import clean_log
from app.services.monitoring import MonitorSettings, findings, runtime_sample_cutoff
from app.services.public_tunnels import public_tunnels


@dataclass(frozen=True)
class Diagnosis:
    category: str
    title: str
    root_cause: str
    evidence: str
    severity: str
    recommendation: str
    next_action: str
    confidence: str
    marker: str | None = None


# Markers are fixed text. Report the marker, never the rest of an application log line.
LOG_RULES = (
    ("disk", "Storage ran out", ("no space left on device", "disk quota exceeded"),
     "Check free space on the Windows and Docker drives before trying the deployment again."),
    ("port", "A port may already be in use", ("address already in use", "port is already allocated"),
     "Check the app's configured port and look for another listener using it."),
    ("dependency", "A dependency could not be loaded or installed", (
        "modulenotfounderror:", "cannot find module", "err_module_not_found", "no matching distribution found", "npm error code eresolve",
    ), "Check that the dependency appears in the manifest and that the reviewed lockfile matches it."),
    ("entrypoint", "The startup command may point to a missing entry point", (
        "could not import module", "executable file not found in", "exec format error",
    ), "Compare the startup command with the actual file, module and selected runtime."),
    ("environment", "A required setting may be missing", (
        "missing environment variable", "required environment variable", "environment variable is not set", "is not set in the environment",
    ), "Check which environment variables the app requires. Add their values privately."),
    ("database", "The app may be unable to connect to its database", (
        "database connection refused", "could not connect to server", "can't connect to mysql server", "password authentication failed for user",
    ), "Check the database address, availability and app credentials in the deployment environment."),
    ("permission", "Access may have been denied", ("permission denied", "operation not permitted", "eacces"),
     "Check which path or operation the app was trying to use, and grant only the access it needs."),
    ("network", "The deployment may have lost network access", (
        "temporary failure in name resolution", "network is unreachable", "eai_again", "i/o timeout",
    ), "Check whether Docker can reach the dependency registry or service shown in the log."),
)

OBSERVED_CAUSES = {
    "build-timeout": "Docker did not finish the image build before its time limit.",
    "port": "Docker reported that a local port was already occupied.",
    "startup": "The app did not respond before the startup deadline. The reason is still unknown.",
    "oom": "Docker terminated the app after it ran out of memory.",
    "exit": "Docker recorded an unexpected exit. The exit code alone does not explain why.",
    "health": "Repeated health checks failed. The exact cause still needs checking.",
    "cpu": "CPU use stayed above the chosen threshold. The busiest part of the app is unknown.",
    "memory": "Memory use stayed above the chosen threshold. The source of the usage is unknown.",
    "slow": "Recent health checks took longer than the configured threshold.",
    "restarts": "Docker recorded multiple restarts. The reason is still unknown.",
}


def docker_readings_notice(deployment, samples):
    if deployment.status not in {"running", "exited", "failed"}:
        return None
    if not samples or samples[0].get("docker_available") is None:
        return "No recent Docker measurements are available. Missing readings alone cannot tell us whether the app failed or why."
    if samples[0].get("docker_available") is False:
        return "StackPilot could not read Docker measurements. Missing readings alone cannot tell us whether the app failed or why."
    return None


def public_access_finding(deployment, authorized=True):
    if not authorized or not getattr(deployment, "public_requested", None):
        return None, None
    state = public_tunnels.view(deployment)
    if state.status != "unavailable":
        return state.status, None
    return state.status, Diagnosis(
        "public", "Public HTTPS is unavailable",
        "The tunnel is unavailable. This does not establish a failure of the local app.",
        state.detail, "warning", "Check the local app, Docker and the tunnel status.",
        "Wait for the retry or use Restart Tunnel from the deployment page.", "confirmed",
    )


def recent_diagnostic_samples(db, deployment):
    stored = db.get(MonitoringConfig, deployment.id)
    config = MonitorSettings.model_validate(stored.values) if stored else MonitorSettings()
    cutoff = int(time.time()) - 4 * config.interval
    if deployment.status == "running":
        cutoff = max(cutoff, runtime_sample_cutoff(deployment))
    samples = db.scalars(select(MetricSample.data).where(
        MetricSample.deployment_id == deployment.id, MetricSample.sampled_at > cutoff
    ).order_by(MetricSample.sampled_at.desc(), MetricSample.id.desc()).limit(3)).all()
    return samples, config


def diagnose(deployment, samples, config, *, runtime_log=None) -> list[Diagnosis]:
    if deployment.status not in {"running", "exited", "failed"}:
        return []

    current, recent = (samples[0], samples[1:]) if samples else ({}, [])
    results = {}
    for category, (severity, issue) in findings(deployment, current, recent, config).items():
        # Keep missing readings separate from causes. For logs, use fixed markers below.
        if category in {"docker", "dependency", "entrypoint", "deployment"}:
            continue
        results[category] = Diagnosis(category, issue["title"], OBSERVED_CAUSES[category], issue["evidence"],
                                      severity, issue["recommendation"], "Check the deployment again after making the change.",
                                      issue["confidence"])

    if deployment.status == "failed" and deployment.error_code in {"DOCKER_UNAVAILABLE", "DOCKER_LINUX_REQUIRED"}:
        results["docker"] = Diagnosis("docker", "Docker is unavailable or in the wrong mode",
                                      "StackPilot could not use a local Linux Docker Engine.", deployment.error_code,
                                      "error", "Open Docker Desktop and check that its Linux engine is running.",
                                      "Wait for Docker to be ready, then retry the deployment.", "confirmed",
                                      deployment.error_code)

    if deployment.status == "failed" and deployment.error_code in {"APP_START_TIMEOUT", "CONTAINER_EXITED"}:
        exited = deployment.error_code == "CONTAINER_EXITED"
        title = "The container exited during startup" if exited else "The application did not answer before the startup deadline"
        results["startup"] = Diagnosis("startup", title, "StackPilot recorded the startup outcome. The underlying cause is unknown.",
                                        deployment.error_code, "error", "Check runtime logs, the startup command and the app port.",
                                        "Check that the app starts and responds on the configured port.", "confirmed", deployment.error_code)

    if deployment.status in {"failed", "exited"} or runtime_log:
        logs_by_source = [("runtime", runtime_log or deployment.runtime_log)]
        if deployment.status == "failed" and deployment.error_code not in {"APP_START_TIMEOUT", "CONTAINER_EXITED"}:
            logs_by_source.append(("build", deployment.build_log))
        for source, logs in logs_by_source:
            tail = clean_log((logs or "")[-12000:]).casefold()
            for category, title, markers, action in LOG_RULES:
                marker = next((value for value in markers if value in tail), None)
                if marker and category not in results:
                    results[category] = Diagnosis(category, title, title, f'{source.capitalize()} log contains "{marker}".',
                                                  "error", action, "Review the matching line in the local logs.", "suspected", marker)
        if not results and deployment.status == "failed":
            results["deployment"] = Diagnosis("deployment", "Deployment failed", "The recorded evidence does not identify the cause.",
                                              "StackPilot recorded the deployment as failed.", "error",
                                              "Open the build and runtime logs for more detail.",
                                              "Find the first error before retrying.", "unknown")
    return list(results.values())
