"""What the portal's containers (user servers, published apps) have in common: DNS labels,
Traefik routing labels, resource limits, the create-container request and the QuestDB token."""

import hashlib
import re
import secrets

from auth import mint_jwt
from dockerapi import CONTAINER_CAPS, LABEL

DEEPHAVEN_PORT = 10000


def host_label(user):
    """DNS label of a user's server. Injective: a name made only of [a-z0-9-] (no '--', no trailing
    '-') is its own label; any other name (with '.' or '_', which a host cannot hold) becomes
    <name with those as '-'>--<16 hex of sha256(name)>. Every hashed label contains '--' and no
    plain one does, so a.b, a_b and a-b get three different hosts (and Traefik router names)."""
    if re.fullmatch(r"[a-z0-9-]+", user) and "--" not in user and not user.endswith("-"):
        return user
    tag = hashlib.sha256(user.encode()).hexdigest()[:16]
    return f"{re.sub(r'[^a-z0-9]+', '-', user).strip('-')}--{tag}"


def traefik_labels(cfg, router, host):
    """Docker labels that route `host` to a container's Deephaven port ({} with port routing)."""
    if cfg.routing != "subdomain":
        return {}
    labels = {
        "traefik.enable": "true",
        "traefik.docker.network": cfg.network,
        f"traefik.http.routers.{router}.rule": f"Host(`{host}`)",
        f"traefik.http.routers.{router}.entrypoints": cfg.traefik_entrypoint,
        f"traefik.http.services.{router}.loadbalancer.server.port": str(DEEPHAVEN_PORT),
    }
    if cfg.traefik_certresolver:
        labels[f"traefik.http.routers.{router}.tls.certresolver"] = cfg.traefik_certresolver
    if cfg.server_middlewares:
        labels[f"traefik.http.routers.{router}.middlewares"] = cfg.server_middlewares
    return labels


def clamp_to_host(docker, mem, cpus):
    """(bytes, cpus) limited to what the host has: Docker refuses CPUs beyond the host's count."""
    ncpu, memtotal = docker.host_limits()
    return (min(mem, memtotal) if memtotal else mem), (min(cpus, ncpu) if ncpu else cpus)


def container_body(cfg, *, name, user, mem, cpus, labels, binds, env, extra_opts=()):
    """The create-container request for one Deephaven container, with a fresh key (PSK).
    `labels` get the PSK label added. Returns (body, psk)."""
    psk = secrets.token_urlsafe(24)
    heap_mb = max(512, int(mem * 0.75) // (1 << 20))
    start_opts = " ".join(
        filter(
            None,
            [
                f"-Xmx{heap_mb}m",
                "-DAuthHandlers=io.deephaven.authentication.psk.PskAuthenticationHandler",
                f"-Dauthentication.psk={psk}",
                *extra_opts,
                "-DPeriodicUpdateGraph.targetCycleDurationMillis=250",
                cfg.dh_opts,
            ],
        )
    )
    binds = list(binds)
    if cfg.shared_notebooks:
        binds.append(f"{cfg.shared_notebooks}:/data/storage/notebooks/shared:ro")
    if cfg.config_dir:
        binds.append(f"{cfg.config_dir}:/config:ro")
    body = {
        "Image": cfg.image,
        "Hostname": name,
        "Env": [
            f"START_OPTS={start_opts}",
            "QDB_TOKEN_FILE=/run/qdb/token",
            f"QDB_USER={user}",
            f"QDB_HOST={cfg.questdb_host}",
            *env,
        ],
        "Labels": {**labels, f"{LABEL}.psk": psk},
        "ExposedPorts": {f"{DEEPHAVEN_PORT}/tcp": {}},
        "HostConfig": {
            "PortBindings": {}
            if cfg.routing == "subdomain"
            else {f"{DEEPHAVEN_PORT}/tcp": [{"HostIp": cfg.bind_ip, "HostPort": ""}]},
            "Binds": binds,
            "Memory": mem,
            "NanoCpus": int(cpus * 1e9),
            "RestartPolicy": {"Name": "unless-stopped"},
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "50m", "max-file": "3"}},
            "NetworkMode": cfg.network,
            "Init": True,
            "PidsLimit": cfg.pids_limit,
            **CONTAINER_CAPS,
        },
    }
    return body, psk


def write_token(docker, cfg, container, user):
    """Mint the user's QuestDB token and write it into the container; returns its expiry."""
    token, exp = mint_jwt(cfg.jwt_secret, user.name, user.groups, cfg.token_ttl)
    docker.put_file(container, "/run/qdb/token", token + "\n")
    return exp
