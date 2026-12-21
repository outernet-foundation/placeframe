# The kubernetes client ships without type information, so every attribute read
# off its objects is "unknown" to basedpyright. These four rules are relaxed for
# this file only; everything else stays strict.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportMissingTypeStubs=false
import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from grpc import StatusCode
from kubernetes import client, config
from kubernetes.client import V1Node, V1NodeList, V1Pod, V1PodList
from kubernetes.client.rest import ApiException
from nebius.aio.service_error import RequestError
from nebius.api.nebius.common.v1 import ResourceMetadata
from nebius.api.nebius.compute.v1 import (
    AttachedDiskSpec,
    CreateDiskRequest,
    CreateInstanceRequest,
    DeleteDiskRequest,
    DeleteInstanceRequest,
    DiskServiceClient,
    DiskSpec,
    ExistingDisk,
    Instance,
    InstanceServiceClient,
    InstanceSpec,
    InstanceStatus,
    IPAddress,
    ListInstancesRequest,
    NetworkInterfaceSpec,
    PublicIPAddress,
    ResourcesSpec,
    SecurityGroup,
    SourceImageFamily,
)
from nebius.base.service_account.service_account import ServiceAccount
from nebius.base.service_account.static import Reader
from nebius.sdk import SDK

from . import reconcile as r
from .settings import Settings, get_settings

log = logging.getLogger("nebius-gpu-autoscaler")

IDLE_SINCE_ANNOTATION = "placeframe.io/idle-since"
MANAGED_BY_LABEL = "managed-by"
MANAGED_BY_VALUE = "placeframe-gpu-autoscaler"
RECONSTRUCTOR_SELECTOR = "app=reconstructor"
# After Nebius says it's out of GPUs, wait this long before asking again.
CAPACITY_BACKOFF = timedelta(minutes=5)
# Upper bound on waiting for one Nebius create/delete operation.
OPERATION_TIMEOUT_SECONDS = 600


# --- Kubernetes helpers -------------------------------------------------------


def get_pending_pods(kube: client.CoreV1Api, settings: Settings) -> list[V1Pod]:
    """Reconstructor pods the scheduler couldn't place (no GPU node fits)."""
    pending_pods: list[V1Pod] = []
    pods: list[V1Pod] = (
        cast(
            V1PodList,
            kube.list_namespaced_pod(
                settings.namespace, field_selector="status.phase=Pending", label_selector=RECONSTRUCTOR_SELECTOR
            ),
        ).items
        or []
    )
    for pod in pods:
        if pod.status is None:
            continue
        for condition in pod.status.conditions or []:
            if condition.type == "PodScheduled" and condition.reason == "Unschedulable":
                pending_pods.append(pod)
    return pending_pods


def get_gpu_nodes(kube: client.CoreV1Api, settings: Settings) -> list[V1Node]:
    return cast(V1NodeList, kube.list_node(label_selector=settings.gpu_node_label)).items or []


def node_is_busy(kube: client.CoreV1Api, node_name: str) -> bool:
    pods_on_node: list[V1Pod] = (
        cast(
            V1PodList,
            kube.list_pod_for_all_namespaces(
                field_selector=f"spec.nodeName={node_name}", label_selector=RECONSTRUCTOR_SELECTOR
            ),
        ).items
        or []
    )
    for pod in pods_on_node:
        if pod.status is None:
            continue
        if pod.status.phase not in ("Succeeded", "Failed"):
            return True
    return False


def get_idle_since(node: V1Node) -> datetime | None:
    if node.metadata is None or node.metadata.annotations is None:
        return None
    value: str | None = node.metadata.annotations.get(IDLE_SINCE_ANNOTATION)
    if value is None:
        return None
    return datetime.fromisoformat(value)


def set_idle_since(kube: client.CoreV1Api, node_name: str, when: datetime) -> None:
    kube.patch_node(node_name, {"metadata": {"annotations": {IDLE_SINCE_ANNOTATION: when.isoformat()}}})


def clear_idle_since(kube: client.CoreV1Api, node_name: str) -> None:
    # Patching an annotation to None removes it.
    kube.patch_node(node_name, {"metadata": {"annotations": {IDLE_SINCE_ANNOTATION: None}}})


def set_cordoned(kube: client.CoreV1Api, node_name: str, cordoned: bool) -> None:
    """Cordoned nodes accept no new pods."""
    kube.patch_node(node_name, {"spec": {"unschedulable": cordoned}})


def delete_node(kube: client.CoreV1Api, node_name: str) -> None:
    try:
        kube.delete_node(node_name)
    except ApiException as e:
        if e.status != 404:  # already gone is fine
            raise


def node_exists(kube: client.CoreV1Api, node_name: str) -> bool:
    try:
        kube.read_node(node_name)
    except ApiException as e:
        if e.status == 404:
            return False
        raise
    return True


# --- Nebius helpers -----------------------------------------------------------


def build_sdk(settings: Settings) -> SDK:
    key = load_pem_private_key(settings.nebius_private_key.encode(), password=None)
    if not isinstance(key, RSAPrivateKey):
        raise TypeError("NEBIUS_PRIVATE_KEY must be an RSA private key")
    account = ServiceAccount(key, settings.nebius_public_key_id, settings.nebius_service_account_id)
    return SDK(credentials=Reader(account), user_agent_prefix="placeframe-gpu-autoscaler/0.1")


async def list_managed_instances(instances: InstanceServiceClient, settings: Settings) -> list[Instance]:
    """Every VM this autoscaler created that isn't already being deleted."""
    found: list[Instance] = []
    page_token = ""
    while True:
        response = await instances.list(
            ListInstancesRequest(parent_id=settings.nebius_project_id, page_token=page_token)
        )
        for instance in response.items:
            if instance.metadata.labels.get(MANAGED_BY_LABEL) != MANAGED_BY_VALUE:
                continue
            if instance.status.state == InstanceStatus.InstanceState.DELETING:
                continue
            found.append(instance)
        page_token = response.next_page_token
        if not page_token:
            return found


def build_cloud_init(name: str, settings: Settings) -> str:
    """cloud-config that installs the NVIDIA runtime and joins the VM to k3s as node `name`.

    Adapted from `cloud_init` in infra/placeframe/program/nebius.py. Differences:
    the node name is pinned (so the node and the VM share a name) and the public
    IP is discovered at boot, because it isn't known when the VM is created.
    """
    gpu_present_label = "nvidia.com/gpu.present=true"
    script = [
        "set -eu",
        "if ! command -v nvidia-container-runtime >/dev/null 2>&1; then",
        (
            "  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey"
            " | gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
        ),
        (
            "  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list"
            " | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g'"
            " > /etc/apt/sources.list.d/nvidia-container-toolkit.list"
        ),
        "  apt-get update",
        "  apt-get install -y nvidia-container-toolkit",
        "fi",
        "PUBLIC_IP=$(curl -fsS https://checkip.amazonaws.com)",
        "curl -sfL https://get.k3s.io -o /tmp/install-k3s.sh",
        (
            f"K3S_URL=https://{settings.k3s_master_ip}:6443"
            f" K3S_TOKEN={settings.k3s_node_token.strip()}"
            f' INSTALL_K3S_EXEC="--node-name={name}'
            " --node-external-ip=$PUBLIC_IP"
            f" --node-label {settings.gpu_node_label}"
            f' --node-label {gpu_present_label}"'
            " sh /tmp/install-k3s.sh"
        ),
    ]
    lines = [
        "#cloud-config",
        "ssh_authorized_keys:",
        f"  - {settings.ssh_public_key.strip()}",
        "runcmd:",
        "  - |",
        *(f"    {line}" for line in script),
        "",
    ]
    return "\n".join(lines)


async def create_instance(instances: InstanceServiceClient, disks: DiskServiceClient, settings: Settings) -> str:
    """Create a boot disk, then a GPU VM on it. Returns the VM name."""
    name = f"{settings.nebius_instance_name}-{uuid.uuid4().hex[:8]}"
    labels = {MANAGED_BY_LABEL: MANAGED_BY_VALUE}

    disk_op = await disks.create(
        CreateDiskRequest(
            metadata=ResourceMetadata(parent_id=settings.nebius_project_id, name=f"{name}-boot", labels=labels),
            spec=DiskSpec(
                size_gibibytes=settings.nebius_boot_disk_gb,
                type=DiskSpec.DiskType[settings.nebius_disk_type],
                source_image_family=SourceImageFamily(image_family=settings.nebius_image_family),
            ),
        )
    )
    await disk_op.wait(timeout=OPERATION_TIMEOUT_SECONDS)
    disk_id = disk_op.resource_id

    try:
        instance_op = await instances.create(
            CreateInstanceRequest(
                metadata=ResourceMetadata(parent_id=settings.nebius_project_id, name=name, labels=labels),
                spec=InstanceSpec(
                    resources=ResourcesSpec(platform=settings.nebius_platform, preset=settings.nebius_preset),
                    boot_disk=AttachedDiskSpec(
                        attach_mode=AttachedDiskSpec.AttachMode.READ_WRITE,
                        existing_disk=ExistingDisk(id=disk_id),
                    ),
                    network_interfaces=[
                        NetworkInterfaceSpec(
                            name="eth0",
                            subnet_id=settings.nebius_subnet_id,
                            ip_address=IPAddress(),
                            public_ip_address=PublicIPAddress(),
                            security_groups=[SecurityGroup(id=settings.nebius_security_group_id)],
                        )
                    ],
                    cloud_init_user_data=build_cloud_init(name, settings),
                ),
            )
        )
        await instance_op.wait(timeout=OPERATION_TIMEOUT_SECONDS)
    except Exception:
        # Don't leave a paid-for disk behind when the VM couldn't be created.
        await delete_disk(disks, disk_id)
        raise
    return name


async def delete_disk(disks: DiskServiceClient, disk_id: str) -> None:
    op = await disks.delete(DeleteDiskRequest(id=disk_id))
    await op.wait(timeout=OPERATION_TIMEOUT_SECONDS)


async def delete_instance(instances: InstanceServiceClient, disks: DiskServiceClient, instance: Instance) -> None:
    """Delete the VM, then its boot disk (a disk can't be deleted while attached)."""
    existing_disk = instance.spec.boot_disk.existing_disk
    op = await instances.delete(DeleteInstanceRequest(id=instance.metadata.id))
    await op.wait(timeout=OPERATION_TIMEOUT_SECONDS)
    if existing_disk is not None and existing_disk.id:
        await delete_disk(disks, existing_disk.id)


def is_capacity_error(err: Exception) -> bool:
    """True when Nebius refused because it has no GPUs (or quota) to give."""
    return isinstance(err, RequestError) and err.status.code == StatusCode.RESOURCE_EXHAUSTED


# --- Loop ---------------------------------------------------------------------


class Autoscaler:
    def __init__(self, settings: Settings, kube: client.CoreV1Api, sdk: SDK) -> None:
        self.settings = settings
        self.kube = kube
        self.instances = InstanceServiceClient(sdk)
        self.disks = DiskServiceClient(sdk)
        self.limits = r.Limits(
            max_nodes=settings.max_gpu_nodes,
            idle_timeout=timedelta(seconds=settings.idle_timeout_seconds),
            max_lifetime=timedelta(seconds=settings.max_lifetime_seconds),
            boot_timeout=timedelta(seconds=settings.boot_timeout_seconds),
        )
        # Raw Nebius objects from the last observe, keyed by name, so execute
        # can find IDs (the reconcile dataclasses only carry names).
        self.nebius_by_name: dict[str, Instance] = {}
        self.no_creates_until = datetime.min.replace(tzinfo=UTC)

    async def observe(self) -> r.Observed:
        now = datetime.now(UTC)
        pending = get_pending_pods(self.kube, self.settings)
        nebius = await list_managed_instances(self.instances, self.settings)
        self.nebius_by_name = {instance.metadata.name: instance for instance in nebius}

        nodes: list[r.Node] = []
        for node in get_gpu_nodes(self.kube, self.settings):
            if node.metadata is None:
                continue
            name: str = node.metadata.name
            nodes.append(r.Node(name=name, busy=node_is_busy(self.kube, name), idle_since=get_idle_since(node)))

        return r.Observed(
            now=now,
            pending_pods=len(pending),
            instances=[
                r.Instance(name=instance.metadata.name, created_at=instance.metadata.created_at or now)
                for instance in nebius
            ],
            nodes=nodes,
        )

    async def execute(self, action: r.Action, now: datetime) -> None:
        if self.settings.dry_run:
            log.info("dry run: would %s", action)
            return

        match action:
            case r.CreateInstance():
                if now < self.no_creates_until:
                    return
                try:
                    name = await create_instance(self.instances, self.disks, self.settings)
                except Exception as e:
                    if not is_capacity_error(e):
                        raise
                    self.no_creates_until = now + CAPACITY_BACKOFF
                    log.warning("Nebius has no GPU capacity; retrying after %s", self.no_creates_until)
                    return
                log.info("created instance %s", name)

            case r.DeleteInstance(name=name, reason=reason):
                await self.delete_instance_and_node(name, reason)

            case r.DeleteNode(name=name):
                log.info("deleting orphan node %s", name)
                delete_node(self.kube, name)

            case r.MarkIdle(name=name):
                set_idle_since(self.kube, name, now)

            case r.ClearIdle(name=name):
                clear_idle_since(self.kube, name)

    async def delete_instance_and_node(self, name: str, reason: str) -> None:
        has_node = node_exists(self.kube, name)
        if has_node:
            # Stop new pods landing, then re-check: a pod may have been
            # scheduled between observe and now.
            set_cordoned(self.kube, name, True)
            if reason == "idle too long" and node_is_busy(self.kube, name):
                set_cordoned(self.kube, name, False)
                log.info("node %s picked up work; not deleting", name)
                return

        instance = self.nebius_by_name.get(name)
        if instance is not None:
            log.info("deleting instance %s: %s", name, reason)
            await delete_instance(self.instances, self.disks, instance)
        if has_node:
            delete_node(self.kube, name)

    async def tick(self) -> None:
        observed = await self.observe()
        actions = r.reconcile(observed, self.limits)
        for action in actions:
            # One failed action shouldn't stop the others.
            try:
                await self.execute(action, observed.now)
            except Exception:
                log.exception("action %s failed", action)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()

    config.load_incluster_config()
    kube = client.CoreV1Api()

    sdk = build_sdk(settings)
    async with sdk:
        autoscaler = Autoscaler(settings, kube, sdk)
        log.info("started (max_gpu_nodes=%d, dry_run=%s)", settings.max_gpu_nodes, settings.dry_run)
        while True:
            try:
                await autoscaler.tick()
            except Exception:
                # Never let one bad tick (API blip, Nebius outage) kill the controller.
                log.exception("reconcile tick failed")
            await asyncio.sleep(settings.poll_interval_seconds)


def run() -> None:
    asyncio.run(main())
