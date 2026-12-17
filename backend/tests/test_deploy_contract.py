"""Deployment files, checked against the code they claim to run.

There is no docker daemon in CI, so `docker build` cannot be the guard. These
checks cover what a build would actually notice: files that are copied but do
not exist, a command that names a module nobody renamed, ports that disagree
between the image, the compose file and the healthcheck URL — plus the two
settings that decide whose IP the rate limiter believes.
"""
from __future__ import annotations

import shlex
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"

DOCKERFILE = REPO / "Dockerfile"
COMPOSE = REPO / "docker-compose.yml"
DOCKERIGNORE = REPO / ".dockerignore"

#: What the container cannot start without. Kept explicit rather than derived,
#: so adding a runtime directory to the app forces a decision about the image.
RUNTIME_PATHS = [
    "backend/main.py",
    "backend/worker.py",
    "backend/bot.py",
    "backend/healthcheck_worker.py",
    "backend/healthcheck_bot.py",
    "backend/alembic.ini",
    "backend/requirements.lock",
    "backend/templates/index.html",
    "backend/static/index.js",
    "backend/alembic/versions",
]


def dockerfile_instructions() -> list[str]:
    """Dockerfile statements with line continuations joined."""
    out: list[str] = []
    buffer = ""
    for raw in DOCKERFILE.read_text().splitlines():
        line = raw.rstrip()
        if not buffer and line.lstrip().startswith("#"):
            continue
        if line.endswith("\\"):
            buffer += line[:-1].rstrip() + " "
            continue
        buffer += line
        if buffer.strip():
            out.append(buffer.strip())
        buffer = ""
    if buffer.strip():
        out.append(buffer.strip())
    return out


def instruction(name: str) -> str:
    for line in dockerfile_instructions():
        if line.upper().startswith(name.upper() + " "):
            return line
    raise AssertionError(f"no {name} instruction in the Dockerfile")


def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def ignored_by_dockerignore(relative_path: str) -> bool:
    """Approximate .dockerignore: literal paths and directory prefixes."""
    import fnmatch

    patterns = [
        line.strip() for line in DOCKERIGNORE.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    parts = relative_path.split("/")
    candidates = {relative_path}
    for i in range(1, len(parts) + 1):
        candidates.add("/".join(parts[:i]))
    for pattern in patterns:
        if pattern.startswith("!"):
            continue
        bare = pattern.rstrip("/")
        for candidate in candidates:
            if fnmatch.fnmatch(candidate, bare) or fnmatch.fnmatch(candidate, bare + "/*"):
                return True
            if fnmatch.fnmatch(candidate.split("/")[-1], bare):
                return True
    return False


# ─────────────────────────────── image contents ───────────────────────────────

def test_every_copied_path_exists():
    """A COPY of a missing file fails the build — catch it without a daemon."""
    for line in dockerfile_instructions():
        if not line.upper().startswith("COPY "):
            continue
        parts = shlex.split(line)[1:]
        sources = parts[:-1]
        for source in sources:
            assert (REPO / source).exists(), f"Dockerfile copies a missing path: {source}"


def test_runtime_files_are_copied_and_not_ignored():
    for relative in RUNTIME_PATHS:
        assert (REPO / relative).exists(), f"runtime file is gone: {relative}"
        assert not ignored_by_dockerignore(relative), f".dockerignore excludes {relative}"


def test_the_command_runs_a_module_that_exists():
    cmd = instruction("CMD")
    assert "main:app" in cmd
    assert (BACKEND / "main.py").exists()


def test_the_base_image_matches_the_supported_python():
    base = instruction("FROM")
    assert "python:3.12" in base


# ──────────────────────────────── ports agree ────────────────────────────────

def test_exposed_port_matches_compose_and_healthcheck():
    exposed = int(instruction("EXPOSE").split()[1])

    backend_service = compose()["services"]["aml-backend"]
    parts = str(backend_service["ports"][0]).rsplit(":", 2)
    host, container = (parts[0], parts[1]) if len(parts) == 3 else ("0.0.0.0", parts[0])
    assert int(container) == exposed, f"compose publishes {container}, image exposes {exposed}"
    assert host.startswith("127.0.0.1"), "the API must not be published on all interfaces"

    healthcheck = " ".join(backend_service["healthcheck"]["test"])
    assert f"localhost:{exposed}/health" in healthcheck


def test_the_container_healthcheck_uses_the_same_port():
    healthcheck = instruction("HEALTHCHECK")
    exposed = instruction("EXPOSE").split()[1]
    assert f"localhost:{exposed}/health" in healthcheck


# ───────────────────────────── compose wiring is real ─────────────────────────────

def test_compose_commands_name_files_that_exist():
    for name, service in compose()["services"].items():
        command = service.get("command")
        if not command:
            continue
        text = command if isinstance(command, str) else " ".join(command)
        for token in text.split():
            if token.endswith(".py"):
                assert (BACKEND / token).exists(), f"{name} runs a missing file: {token}"


def test_compose_healthchecks_call_files_and_endpoints_that_exist():
    for name, service in compose()["services"].items():
        check = service.get("healthcheck")
        if not check:
            continue
        text = " ".join(check["test"])
        for token in text.split():
            if token.endswith(".py"):
                assert (BACKEND / token).exists(), f"{name} healthcheck calls a missing file: {token}"
        if "/health" in text:
            from main import app

            paths = {getattr(route, "path", None) for route in app.routes}
            assert "/health" in paths


def test_compose_dependencies_reference_known_services_and_volumes():
    document = compose()
    services = document["services"]
    for name, service in services.items():
        for dependency in service.get("depends_on", {}) or {}:
            assert dependency in services, f"{name} depends on unknown service {dependency}"
        for volume in service.get("volumes", []) or []:
            if not volume.startswith(".") and ":" in volume:
                named = volume.split(":")[0]
                assert named in document.get("volumes", {}), f"{name} uses undeclared volume {named}"


def test_services_that_need_secrets_take_them_from_the_env_file():
    services = compose()["services"]
    for name in ("aml-backend", "aml-worker", "aml-bot"):
        assert services[name]["env_file"] == [".env"], f"{name} does not read .env"
    assert (REPO / ".env.example").exists()


# ───────────────────── whose IP does the rate limiter believe ─────────────────────

def test_the_image_never_trusts_forwarded_headers_from_anyone():
    """`--forwarded-allow-ips=*` lets any client rewrite its own peer address.

    That makes `request.client.host` attacker-controlled, and because the
    limiter treats a loopback peer as a trusted proxy, a spoofed `127.0.0.1`
    turns X-Forwarded-For into a free pass: a new bucket per request.
    """
    cmd = instruction("CMD")
    assert "--forwarded-allow-ips=*" not in cmd.replace(" ", "")
    assert "'*'" not in cmd


def test_compose_keeps_a_bounded_proxy_list():
    command = compose()["services"]["aml-backend"]["command"]
    assert "forwarded-allow-ips" in command
    assert "*" not in command.split("forwarded-allow-ips")[1][:40]


def test_trusted_proxies_covers_the_docker_bridge():
    """nginx on the host reaches the container from the bridge gateway.

    With docker's userland proxy the peer is 172.17.0.1, not 127.0.0.1. If that
    address is not trusted, every request looks like it came from the proxy and
    all users share one rate-limit bucket — the documented nginx setup would
    turn "10 checks/minute per IP" into 10/minute worldwide.
    """
    environment = compose()["services"]["aml-backend"]["environment"]
    if isinstance(environment, dict):
        value = environment["TRUSTED_PROXIES"]
    else:
        value = next(e for e in environment if e.startswith("TRUSTED_PROXIES")).split("=", 1)[1]

    assert "172.16.0.0/12" in value
    assert "0.0.0.0/0" not in value


def test_env_example_does_not_undo_the_trusted_proxy_default():
    """`cp .env.example .env` is a documented step, and compose interpolates it.

    Anything the example sets wins over the `${TRUSTED_PROXIES:-...}` default in
    docker-compose.yml, so the example carries the same bridge range — otherwise
    the documented install reinstates the single-bucket rate limit.
    """
    from config import get_settings

    values = {}
    for line in (REPO / ".env.example").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()

    trusted = values["TRUSTED_PROXIES"]
    assert "172.16.0.0/12" in trusted
    assert "0.0.0.0/0" not in trusted

    # And the app must actually parse it into networks the limiter can match.
    import ipaddress

    networks = [ipaddress.ip_network(part, strict=False)
                for part in trusted.split(",") if part.strip()]
    assert any(ipaddress.ip_address("172.17.0.1") in net for net in networks)
    assert any(ipaddress.ip_address("127.0.0.1") in net for net in networks)
    assert get_settings().get_trusted_proxies()  # never empty, or nothing is trusted


def test_rate_limiter_trusts_the_bridge_but_not_a_random_peer(monkeypatch):
    """The security half of the setting: trusting the bridge is not trusting all."""
    import rate_limit

    # Code default: loopback only. The bridge has to be configured, and that is
    # exactly what docker-compose.yml and .env.example now do.
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    assert rate_limit.is_peer_trusted("127.0.0.1") is True
    assert rate_limit.is_peer_trusted("172.17.0.1") is False

    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1,::1,172.16.0.0/12")
    assert rate_limit.is_peer_trusted("172.17.0.1") is True
    assert rate_limit.is_peer_trusted("127.0.0.1") is True
    assert rate_limit.is_peer_trusted("203.0.113.9") is False
    assert rate_limit.is_peer_trusted("") is False
