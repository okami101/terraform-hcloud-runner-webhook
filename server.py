import hashlib
import hmac
import json
import logging
import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any

import yaml
from flask import Flask, jsonify, request
from flask.typing import ResponseReturnValue
from hcloud import Client
from hcloud.images import Image
from hcloud.locations import Location
from hcloud.networks import Network
from hcloud.primary_ips import PrimaryIP
from hcloud.server_types import ServerType
from hcloud.servers import BoundServer, ServerCreatePublicNetwork
from hcloud.ssh_keys import SSHKey
from hcloud.volumes import Volume


@dataclass(frozen=True)
class ServerSpec:
    server_name: str
    server_type: str
    server_location: str
    private_ipv4: str


@dataclass(frozen=True)
class Runner(ServerSpec):
    primary_ipv4_id: str
    primary_ipv6_id: str
    volume_cache_id: str


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

IMAGE = "debian-13"
LABELS = {"managed-by": "runner-webhook"}
CACHE_MOUNT_PATH = "/mnt/runner"
ACT_COMPOSE_FILE_PATH = "/runner/compose.yaml"
ACT_CACHE_PORT = 8088

NETWORK_ID = int(os.environ["NETWORK_ID"])
SSH_KEYS = [
    SSHKey(id=int(key)) if key.isdigit() else SSHKey(name=key)
    for key in os.environ["HCLOUD_SSH_KEYS"].split(",")
    if key.strip()
]
GITEA_INSTANCE_URL = os.environ["GITEA_INSTANCE_URL"]
GITEA_RUNNER_REGISTRATION_TOKEN = os.environ["GITEA_RUNNER_REGISTRATION_TOKEN"]
WEBHOOK_TOKEN = os.environ["WEBHOOK_TOKEN"]
if not WEBHOOK_TOKEN:
    raise ValueError("WEBHOOK_TOKEN must not be empty")
BUILDKIT_VERSION = os.environ.get("BUILDKIT_VERSION", "v0.28.0")
RUNNER_CAPACITY = int(os.environ.get("RUNNER_CAPACITY", "3"))
RUNNER_TIMEOUT = os.environ.get("RUNNER_TIMEOUT", "6h")
ENABLE_BUILDX_RUNNERS = os.environ.get("ENABLE_BUILDX_RUNNERS", "false").lower() in ("1", "true", "yes")
RUNNERS = [Runner(**item) for item in json.loads(os.environ.get("RUNNERS", "[]"))]
BUILDX_SERVERS = [ServerSpec(**item) for item in json.loads(os.environ.get("BUILDX_SERVERS", "[]"))]

client = Client(token=os.environ["HCLOUD_TOKEN"])
# No cookies or sessions: webhook requests are authenticated by HMAC signature, so CSRF does not apply
app = Flask(__name__)  # NOSONAR(S4502)
lock = threading.Lock()


def cloud_config(data: dict[str, Any]) -> str:
    return "#cloud-config\n" + yaml.safe_dump(data, sort_keys=False)


def runner_user_data(runner: Runner) -> str:
    config: dict[str, Any] = {
        "log": {"level": "info"},
        "runner": {"capacity": RUNNER_CAPACITY, "timeout": RUNNER_TIMEOUT},
        # Default Docker bridge gateway, reachable from job containers
        "cache": {"host": "172.17.0.1", "port": ACT_CACHE_PORT},  # NOSONAR(S1313)
        "container": {
            "options": " ".join(f"--add-host={host.server_name}:{host.private_ipv4}" for host in BUILDX_SERVERS)
        },
    }
    compose: dict[str, Any] = {
        "services": {
            "runner": {
                "environment": {
                    "CONFIG_FILE": "/config.yaml",
                    "GITEA_INSTANCE_URL": GITEA_INSTANCE_URL,
                    "GITEA_RUNNER_REGISTRATION_TOKEN": GITEA_RUNNER_REGISTRATION_TOKEN,
                },
                "image": "gitea/runner:6",
                "restart": "always",
                "ports": [f"{ACT_CACHE_PORT}:{ACT_CACHE_PORT}"],
                "volumes": [
                    "./config.yaml:/config.yaml",
                    f"{CACHE_MOUNT_PATH}/data:/data",
                    f"{CACHE_MOUNT_PATH}/.cache:/root/.cache",
                    "/var/run/docker.sock:/var/run/docker.sock",
                ],
            }
        }
    }
    return cloud_config(
        {
            "packages": [],
            "write_files": [
                {
                    "path": "/runner/config.yaml",
                    "permissions": "0644",
                    "content": yaml.safe_dump(config, sort_keys=False),
                },
                {
                    "path": ACT_COMPOSE_FILE_PATH,
                    "permissions": "0644",
                    "content": yaml.safe_dump(compose, sort_keys=False),
                },
            ],
            "runcmd": [
                "sleep 60",
                "curl -fsSL https://get.docker.com -o get-docker.sh",
                "sh get-docker.sh",
                f"mkdir {CACHE_MOUNT_PATH}",
                f"mount -o discard,defaults /dev/disk/by-id/scsi-0HC_Volume_{runner.volume_cache_id} {CACHE_MOUNT_PATH}",
                "sleep 30",
                f"docker compose -f {ACT_COMPOSE_FILE_PATH} pull",
                f"docker compose -f {ACT_COMPOSE_FILE_PATH} up -d",
            ],
        }
    )


def buildx_user_data(server: ServerSpec) -> str:
    arch = "arm64" if server.server_type.startswith("cax") else "amd64"
    return cloud_config(
        {
            "packages": ["git", "qemu-user-static"],
            "runcmd": [
                f"wget https://github.com/moby/buildkit/releases/download/{BUILDKIT_VERSION}/buildkit-{BUILDKIT_VERSION}.linux-{arch}.tar.gz",
                "tar xf buildkit-*.tar.gz -C /usr/local/bin --strip-components=1",
                f"buildkitd --addr tcp://{server.private_ipv4}:1234",
            ],
        }
    )


def create_server(
    spec: ServerSpec,
    role: str,
    user_data: str,
    public_net: ServerCreatePublicNetwork | None = None,
    volumes: list[Volume] | None = None,
) -> None:
    name = spec.server_name
    if client.servers.get_by_name(name):
        log.info("%s already exists, skipping", name)
        return

    log.info("creating %s", name)
    response = client.servers.create(
        name=name,
        server_type=ServerType(name=spec.server_type),
        image=Image(name=IMAGE),
        location=Location(name=spec.server_location),
        ssh_keys=SSH_KEYS,
        volumes=volumes,
        automount=False if volumes else None,
        public_net=public_net,
        user_data=user_data,
        labels={**LABELS, "role": role},
        # Private IP must be attached before boot so cloud-init can rely on it
        start_after_create=False,
    )
    response.action.wait_until_finished()
    for action in response.next_actions:
        action.wait_until_finished()

    client.servers.attach_to_network(
        response.server, Network(id=NETWORK_ID), ip=spec.private_ipv4
    ).wait_until_finished()
    client.servers.power_on(response.server).wait_until_finished()
    log.info("%s created", name)


def delete_server(server: BoundServer) -> None:
    log.info("deleting %s", server.name)
    client.servers.delete(server).wait_until_finished()
    log.info("%s deleted", server.name)


def run_parallel(tasks: list[Callable[[], None]]) -> None:
    def run(task: Callable[[], None]) -> None:
        try:
            task()
        except Exception:
            log.exception("task failed")

    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(run, tasks))


def apply() -> None:
    tasks: list[Callable[[], None]] = [
        partial(
            create_server,
            runner,
            "runner",
            runner_user_data(runner),
            public_net=ServerCreatePublicNetwork(
                ipv4=PrimaryIP(id=int(runner.primary_ipv4_id)),
                ipv6=PrimaryIP(id=int(runner.primary_ipv6_id)),
            ),
            volumes=[Volume(id=int(runner.volume_cache_id))],
        )
        for runner in RUNNERS
    ]
    if ENABLE_BUILDX_RUNNERS:
        tasks += [partial(create_server, server, "buildx", buildx_user_data(server)) for server in BUILDX_SERVERS]
    run_parallel(tasks)


def destroy() -> None:
    label_selector = ",".join(f"{key}={value}" for key, value in LABELS.items())
    servers = {server.id: server for server in client.servers.get_all(label_selector=label_selector)}
    # Also catch configured servers created without labels
    for spec in [*RUNNERS, *BUILDX_SERVERS]:
        server = client.servers.get_by_name(spec.server_name)
        if server:
            servers[server.id] = server
    run_parallel([partial(delete_server, server) for server in servers.values()])


def run_in_background(name: str, fn: Callable[[], None]) -> None:
    def target() -> None:
        # Serialize apply/destroy so concurrent webhooks don't race each other
        with lock:
            log.info("%s started", name)
            try:
                fn()
            except Exception:
                log.exception("%s failed", name)
            else:
                log.info("%s finished", name)

    threading.Thread(target=target, daemon=True).start()


def has_valid_signature() -> bool:
    signature_received = request.headers.get("X-Gitea-Signature", "")
    signature_calculated = hmac.new(
        key=WEBHOOK_TOKEN.encode(), msg=request.get_data(), digestmod=hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature_received, signature_calculated)


@app.route("/webhook", methods=["POST"])
def webhook() -> ResponseReturnValue:
    if not has_valid_signature():
        return jsonify({"message": "Invalid key"}), 403

    run_in_background("apply", apply)
    return jsonify({"status": "creating..."})


@app.route("/webhook", methods=["DELETE"])
def destroy_webhook() -> ResponseReturnValue:
    if not has_valid_signature():
        return jsonify({"message": "Invalid key"}), 403

    run_in_background("destroy", destroy)
    return jsonify({"status": "destroying..."})


@app.route("/", methods=["GET"])
def health() -> ResponseReturnValue:
    return jsonify({"status": "running"})


if __name__ == "__main__":
    # Must listen on all interfaces to be reachable from outside the container
    app.run(host="0.0.0.0", port=8080)  # NOSONAR(S8392)
