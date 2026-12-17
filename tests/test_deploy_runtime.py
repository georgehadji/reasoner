"""Deploy and runtime contracts (audit 8 Phase 7a).

Compose, the entrypoint, the alert rules and DEPLOY.md each state part of one
deployment. These tests pin the numbers that have to agree across them, plus
the runtime pieces Phase 7a added: /api/ready, multiprocess metrics, one
production settings check, LOG_LEVEL, and Alembic's production guard.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.utils.subprocess_env import subprocess_env

ROOT = Path(__file__).resolve().parents[1]
GRACEFUL_TIMEOUT_S = 660  # docker-entrypoint.sh GUNICORN_GRACEFUL_TIMEOUT default
RUNTIME_OVERHEAD_MIB = 160  # arbiter + runtime, same constant as the entrypoint check


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _compose(name: str) -> dict:
    return yaml.safe_load(_read(name))


def _env_defaults(service: dict) -> dict[str, str]:
    """``KEY=${KEY:-default}`` entries resolved to their defaults (no .env)."""
    out = {}
    for entry in service.get("environment", []):
        key, _, value = entry.partition("=")
        match = re.fullmatch(r"\$\{\w+:-([^}]*)\}", value)
        out[key] = match.group(1) if match else value
    return out


def _mib(size: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([MG])", size).groups()
    return int(number) * (1024 if unit == "G" else 1)


def _seconds(duration: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([sm])", duration).groups()
    return int(number) * (60 if unit == "m" else 1)


def _backend_budget(*files: str) -> tuple[int, int, int]:
    env: dict[str, str] = {}
    limit = None
    for name in files:
        backend = _compose(name)["services"]["backend"]
        env.update(_env_defaults(backend))
        limit = backend.get("deploy", {}).get("resources", {}).get("limits", {}).get("memory", limit)
    return int(env["UVICORN_WORKERS"]), int(env["MEMORY_LIMIT_MB"]), _mib(limit)


# ── WS5-1: one memory budget ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "files", [("docker-compose.yml",), ("docker-compose.yml", "docker-compose.oracle.yml")]
)
def test_workers_times_per_worker_budget_fits_the_container(files):
    workers, per_worker, limit = _backend_budget(*files)
    assert workers * per_worker + RUNTIME_OVERHEAD_MIB <= limit, (files, workers, per_worker, limit)


def test_entrypoint_checks_the_same_budget():
    entrypoint = _read("docker-entrypoint.sh")
    assert 'PER_WORKER_MB="${MEMORY_LIMIT_MB:-' in entrypoint
    assert f"WORKERS * PER_WORKER_MB + {RUNTIME_OVERHEAD_MIB}" in entrypoint
    assert "/sys/fs/cgroup/memory.max" in entrypoint
    assert 'WORKERS="${UVICORN_WORKERS:-3}"' in entrypoint


def test_env_example_leaves_the_budget_to_each_compose_file():
    # A value set in .env wins over every compose default, so a copied
    # .env.example once held the Oracle deploy at the base 288 MB per worker.
    lines = _read(".env.example").splitlines()
    keys = r"(UVICORN_WORKERS|MEMORY_LIMIT_MB|MEMORY_WARNING_MB)="
    assert not [line for line in lines if re.match(keys, line)]
    documented = dict(
        line[2:].split("=", 1) for line in lines if re.match(r"# " + keys, line)
    )
    compose = _env_defaults(_compose("docker-compose.yml")["services"]["backend"])
    for key in ("UVICORN_WORKERS", "MEMORY_LIMIT_MB", "MEMORY_WARNING_MB"):
        assert documented[key] == compose[key], key


def test_memory_alerts_use_the_per_worker_budget():
    alerts = _read("docs/monitoring/alerts.yml")
    compose = _env_defaults(_compose("docker-compose.yml")["services"]["backend"])
    assert f"(reasoner_memory_usage_mb * 0) + {compose['MEMORY_WARNING_MB']}" in alerts
    assert f"(reasoner_memory_usage_mb * 0) + {compose['MEMORY_LIMIT_MB']}" in alerts


def test_compose_does_not_pin_worker_count_over_env():
    entry = next(
        e for e in _compose("docker-compose.yml")["services"]["backend"]["environment"]
        if e.startswith("UVICORN_WORKERS=")
    )
    assert entry.startswith("UVICORN_WORKERS=${UVICORN_WORKERS:-")


# ── WS5-4 / WS8-6: drain ────────────────────────────────────────────────────


def test_backend_stop_grace_covers_gunicorn_graceful_timeout():
    assert f"GUNICORN_GRACEFUL_TIMEOUT:-{GRACEFUL_TIMEOUT_S}" in _read("docker-entrypoint.sh")
    grace = _compose("docker-compose.yml")["services"]["backend"]["stop_grace_period"]
    assert _seconds(grace) >= GRACEFUL_TIMEOUT_S


# ── WS6-6 / WS5-7: Valkey durability, Postgres connections ──────────────────


def test_valkey_persists_and_never_evicts():
    command = _compose("docker-compose.yml")["services"]["valkey"]["command"]
    command = command if isinstance(command, str) else " ".join(command)
    for flag in (
        "--appendonly yes",
        "--appendfsync everysec",
        "--maxmemory-policy noeviction",
    ):
        assert flag in command, flag
    maxmemory = _mib(re.search(r"--maxmemory (\d+)mb", command).group(1) + "M")
    limit = _mib(_compose("docker-compose.yml")["services"]["valkey"]["deploy"]["resources"]["limits"]["memory"])
    assert maxmemory < limit  # room for the AOF rewrite fork


def test_postgres_max_connections_fits_workers_times_pool():
    from reasoner.core.settings import Settings
    from reasoner.infrastructure.persistence.pg_pool import connection_budget_problem

    command = _compose("docker-compose.yml")["services"]["postgres"]["command"]
    command = command if isinstance(command, str) else " ".join(command)
    max_connections = int(re.search(r"max_connections=\$\{POSTGRES_MAX_CONNECTIONS:-(\d+)\}", command).group(1))
    workers, _, _ = _backend_budget("docker-compose.yml")
    pool = int(os.environ.get("DB_POOL_SIZE", "0")) or Settings().DB_POOL_SIZE
    assert connection_budget_problem(workers, pool, max_connections) is None


# ── WS8-11: observability stays on loopback ─────────────────────────────────


def test_prometheus_and_alertmanager_bind_loopback_only():
    services = _compose("docker-compose.observability.yml")["services"]
    for name in ("prometheus", "alertmanager"):
        for port in services[name].get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)


# ── Found by the Phase 7a compose drill: the stack did not boot ─────────────


def test_compose_wiring_found_by_the_drill():
    services = _compose("docker-compose.yml")["services"]
    backend_env = "\n".join(services["backend"]["environment"])
    frontend_env = "\n".join(services["frontend"]["environment"])
    certs = "\n".join(services["cert-generator"]["command"])
    # A restart remounts a tmpfs without uid/gid as root 0755; appuser is 10001.
    assert any("uid=10001" in t for t in services["backend"]["tmpfs"])
    # The internal CA and client cert, or Valkey's TLS handshake fails.
    for var in ("VALKEY_URL", "REDIS_URL"):
        line = next(e for e in backend_env.splitlines() if e.startswith(var + "="))
        assert "ssl_ca_certs=/certs/ca.crt" in line and "ssl_certfile=" in line, var
    # Next signs CSRF tokens with the backend's secret; without it every page is 500.
    for var in ("CSRF_SECRET", "NEURO_INTERNAL_KEY"):
        assert f"{var}=${{{var}}}" in frontend_env, var
    # https-server.js reads frontend.key as the image's node user (uid 1000).
    assert "chown 1000:1000 /certs/frontend.key" in certs
    # Docker sets HOSTNAME to the container id; Next must bind where the proxy looks.
    assert "process.env.HOSTNAME = '127.0.0.1'" in _read("ui-next/https-server.js")


# ── Code execution: the container sandbox is switched on from .env ──────────


def test_deployments_run_the_container_sandbox():
    services = _compose("docker-compose.yml")["services"]
    env = _env_defaults(services["backend"])
    # Off unless .env says true: an older .env without the line must keep
    # booting rather than fail the SANDBOX_WORKER_TOKEN check after an upgrade.
    assert env["EXEC_SANDBOX_ENABLED"] == "false"
    assert env["EXEC_SANDBOX_MODE"] == "container"
    # The worker starts with the stack on x86 deployments.
    for svc in ("sandbox-worker", "docker-socket-proxy"):
        assert "profiles" not in services[svc], svc
    assert env["SANDBOX_WORKER_URL"] == "http://sandbox-worker:8901"
    # Both ends read the token from .env, never a literal.
    base = _compose("docker-compose.yml")["services"]
    for svc in ("backend", "sandbox-worker"):
        token = next(e for e in base[svc]["environment"] if e.startswith("SANDBOX_WORKER_TOKEN="))
        assert token.startswith("SANDBOX_WORKER_TOKEN=${SANDBOX_WORKER_TOKEN"), (svc, token)


def test_env_example_turns_the_sandbox_on():
    lines = _read(".env.example").splitlines()
    assert [line for line in lines if line.startswith("EXEC_SANDBOX_ENABLED=")] == [
        "EXEC_SANDBOX_ENABLED=true"
    ]


def test_oracle_starts_the_sandbox_only_with_its_profile():
    # arm64 images for the proxy and the worker are unchecked.
    services = _compose("docker-compose.oracle.yml")["services"]
    for svc in ("sandbox-worker", "docker-socket-proxy"):
        assert services[svc]["profiles"] == ["sandbox"], svc


# ── WS8-9: DEPLOY.md names every service ────────────────────────────────────


def test_deploy_md_names_every_compose_service():
    deploy = _read("DEPLOY.md")
    names = [
        *_compose("docker-compose.yml")["services"],
        *_compose("docker-compose.observability.yml")["services"],
    ]
    missing = [n for n in names if not re.search(rf"`{re.escape(n)}`", deploy)]
    assert not missing, missing


# ── WS5-3: multiprocess metrics ─────────────────────────────────────────────


def test_every_gauge_declares_a_multiprocess_mode():
    tree = ast.parse(_read("src/reasoner/infrastructure/metrics.py"))
    gauges = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Gauge"
    ]
    assert gauges
    for call in gauges:
        assert any(k.arg == "multiprocess_mode" for k in call.keywords), ast.unparse(call)[:60]


def _inc_in_child(directory: Path, amount: int) -> int:
    code = (
        "import os\n"
        "from prometheus_client import Counter, Gauge\n"
        f"Counter('deploy_runtime_demo', 'demo').inc({amount})\n"
        "Gauge('deploy_runtime_live', 'demo', multiprocess_mode='livesum').set(1)\n"
        "print(os.getpid())\n"
    )
    env = subprocess_env(PROMETHEUS_MULTIPROC_DIR=str(directory))
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def test_one_scrape_sums_counters_from_two_processes(tmp_path, monkeypatch):
    from reasoner.api.metrics import _scrape

    _inc_in_child(tmp_path, 2)
    dead_pid = _inc_in_child(tmp_path, 3)
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))

    body = _scrape().decode()
    assert re.search(r"^deploy_runtime_demo_total 5\.0$", body, re.M), body
    assert re.search(r"^deploy_runtime_live 2\.0$", body, re.M), body

    # gunicorn.conf.py's hook drops a dead worker's live gauges; counters stay.
    namespace: dict = {}
    exec(compile(_read("gunicorn.conf.py"), "gunicorn.conf.py", "exec"), namespace)
    namespace["child_exit"](None, SimpleNamespace(pid=dead_pid))

    body = _scrape().decode()
    assert re.search(r"^deploy_runtime_live 1\.0$", body, re.M), body
    assert re.search(r"^deploy_runtime_demo_total 5\.0$", body, re.M), body


# ── WS8-4: readiness ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "code"), [("unhealthy", 503), ("degraded", 200), ("healthy", 200)]
)
def test_ready_fails_only_when_a_probe_reports_an_error(monkeypatch, status, code):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from reasoner.api.routes import health

    async def fake_check_health(is_admin=False, **_):
        assert is_admin is False
        return {"status": status, "checks": {"postgres": {"status": "error" if code == 503 else "ok"}}}

    monkeypatch.setattr(health, "check_health", fake_check_health)
    app = FastAPI()
    app.include_router(health.router)
    response = TestClient(app).get("/api/ready")
    assert response.status_code == code
    assert response.json()["status"] == status


def test_dockerfile_healthcheck_probes_readiness():
    healthcheck = _read("Dockerfile").split("HEALTHCHECK", 1)[1].split("ENTRYPOINT", 1)[0]
    assert "/api/ready" in healthcheck and "/api/health" not in healthcheck


# ── WS8-5: one production check ─────────────────────────────────────────────


# Read from the process environment, not from Settings.
_PROD_ENV = {"ENCRYPTION_KEY": "e" * 44, "BLIND_INDEX_KEY": "b" * 44}


def _valid_production(monkeypatch):
    from reasoner.core.settings import Settings

    s = Settings()
    values = {
        "ENVIRONMENT": "production",
        "EXEC_SANDBOX_ENABLED": False,
        "ANONYMOUS_TIER": "free",
        "CSRF_SECRET": "c" * 40,
        "ADMIN_API_KEY": "a" * 40,
        "JWT_SECRET_KEY": None,
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "s" * 40,
        "TRUSTED_PROXIES": ["10.0.0.1"],
        "UVICORN_WORKERS": 3,
        "RATE_LIMITER_MODE": "redis",
        "CIRCUIT_BREAKER_MODE": "redis",
        "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
        "LANGFUSE_SECRET_KEY": "sk-lf-test",
    }
    for key, value in values.items():
        monkeypatch.setattr(s, key, value, raising=False)
    monkeypatch.setenv("NEURO_INTERNAL_KEY", "n" * 40)
    return s


def test_valid_production_settings_pass(monkeypatch):
    from reasoner.core.settings import validate_production_settings

    validate_production_settings(_valid_production(monkeypatch), env=_PROD_ENV)


def test_production_names_every_missing_variable_in_one_error(monkeypatch):
    from reasoner.core.settings import validate_production_settings

    s = _valid_production(monkeypatch)
    monkeypatch.setattr(s, "CSRF_SECRET", "")
    monkeypatch.setattr(s, "SUPABASE_URL", None)
    monkeypatch.setattr(s, "TRUSTED_PROXIES", [])
    with pytest.raises(RuntimeError) as exc:
        validate_production_settings(s, env=_PROD_ENV)
    message = str(exc.value)
    assert "3 problem(s)" in message
    for name in ("CSRF_SECRET", "SUPABASE_URL", "TRUSTED_PROXIES"):
        assert name in message


def test_production_refuses_per_process_state_with_several_workers(monkeypatch):
    from reasoner.core.settings import production_settings_problems

    s = _valid_production(monkeypatch)
    monkeypatch.setattr(s, "RATE_LIMITER_MODE", "memory")
    assert any("RATE_LIMITER_MODE=memory" in p for p in production_settings_problems(s, _PROD_ENV))


def test_production_refuses_a_valkey_connect_timeout_of_zero(monkeypatch):
    """At 0 every Valkey connection fails at once; refuse it at boot, not per request."""
    from reasoner.core.settings import production_settings_problems

    s = _valid_production(monkeypatch)
    assert "VALKEY_CONNECT" not in " ".join(production_settings_problems(s, _PROD_ENV))
    monkeypatch.setattr(s, "VALKEY_CONNECT_TIMEOUT_SECONDS", 0.0)
    assert "VALKEY_CONNECT_TIMEOUT_SECONDS" in " ".join(production_settings_problems(s, _PROD_ENV))


def test_production_requires_langfuse_and_encryption_keys(monkeypatch):
    from reasoner.core.settings import production_settings_problems

    s = _valid_production(monkeypatch)
    monkeypatch.setattr(s, "LANGFUSE_SECRET_KEY", None)
    problems = " ".join(production_settings_problems(s, {}))
    for name in ("LANGFUSE_SECRET_KEY", "ENCRYPTION_KEY", "BLIND_INDEX_KEY"):
        assert name in problems


def _sandboxed_production(monkeypatch, **overrides):
    s = _valid_production(monkeypatch)
    values = {
        "EXEC_SANDBOX_ENABLED": True,
        "EXEC_SANDBOX_MODE": "container",
        "SANDBOX_WORKER_URL": "http://sandbox-worker:8901",
        "SANDBOX_WORKER_TOKEN": "t" * 64,
        **overrides,
    }
    for key, value in values.items():
        monkeypatch.setattr(s, key, value)
    return s


def test_production_with_the_container_sandbox_passes(monkeypatch):
    from reasoner.core.settings import validate_production_settings

    validate_production_settings(_sandboxed_production(monkeypatch), env=_PROD_ENV)


@pytest.mark.parametrize(
    ("overrides", "named"),
    [
        ({"SANDBOX_WORKER_TOKEN": ""}, "SANDBOX_WORKER_TOKEN"),
        ({"SANDBOX_WORKER_URL": ""}, "SANDBOX_WORKER_URL"),
        ({"EXEC_SANDBOX_MODE": "subprocess"}, "EXEC_SANDBOX_MODE"),
    ],
)
def test_production_sandbox_refuses_to_boot_half_configured(monkeypatch, overrides, named):
    from reasoner.core.settings import validate_production_settings

    with pytest.raises(RuntimeError) as exc:
        validate_production_settings(_sandboxed_production(monkeypatch, **overrides), env=_PROD_ENV)
    assert named in str(exc.value)


def test_development_skips_the_production_check(monkeypatch):
    from reasoner.core.settings import validate_production_settings

    s = _valid_production(monkeypatch)
    monkeypatch.setattr(s, "ENVIRONMENT", "development")
    monkeypatch.setattr(s, "CSRF_SECRET", "")
    validate_production_settings(s, env=_PROD_ENV)


def test_alembic_refuses_localhost_default_in_production():
    env = subprocess_env(ENVIRONMENT="production", DATABASE_URL="")
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert proc.returncode != 0
    assert "DATABASE_URL must be set in production" in proc.stderr


# ── WS8-12: LOG_LEVEL reaches the root logger ───────────────────────────────


@pytest.mark.parametrize(("level", "shown"), [("INFO", True), ("WARNING", False)])
def test_log_level_controls_app_info_lines(level, shown):
    code = (
        "import logging, reasoner.api\n"
        "logging.getLogger('reasoner.deploy_runtime').info('INFO-LINE-MARKER')\n"
        "logging.getLogger('reasoner.deploy_runtime').warning('WARNING-LINE-MARKER')\n"
    )
    env = subprocess_env(
        LOG_LEVEL=level,
        ENVIRONMENT="development",
        CSRF_ENFORCE_BACKEND="false",
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    output = proc.stdout + proc.stderr
    assert "WARNING-LINE-MARKER" in output
    assert ("INFO-LINE-MARKER" in output) is shown
