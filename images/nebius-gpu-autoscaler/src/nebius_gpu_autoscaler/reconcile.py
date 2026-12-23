"""The autoscaler's decisions, with no I/O.

`reconcile` takes a snapshot of the world (`Observed`) and returns the actions
that move it toward the desired state. Everything that talks to Kubernetes or
Nebius lives in `main.py`; keeping this file pure makes every rule unit-testable.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Instance:
    """A Nebius VM this autoscaler created. Its name is also its k3s node name."""

    name: str
    created_at: datetime


@dataclass(frozen=True)
class Node:
    """A GPU node registered in k3s."""

    name: str
    busy: bool
    idle_since: datetime | None


@dataclass(frozen=True)
class Observed:
    now: datetime
    pending_pods: int
    instances: list[Instance]
    nodes: list[Node]


@dataclass(frozen=True)
class Limits:
    max_nodes: int
    idle_timeout: timedelta
    max_lifetime: timedelta
    boot_timeout: timedelta


@dataclass(frozen=True)
class CreateInstance:
    pass


@dataclass(frozen=True)
class DeleteInstance:
    name: str
    reason: str


@dataclass(frozen=True)
class DeleteNode:
    """Remove a k3s node whose VM no longer exists."""

    name: str


@dataclass(frozen=True)
class MarkIdle:
    name: str


@dataclass(frozen=True)
class ClearIdle:
    name: str


Action = CreateInstance | DeleteInstance | DeleteNode | MarkIdle | ClearIdle


def reconcile(observed: Observed, limits: Limits) -> list[Action]:
    actions: list[Action] = []
    nodes_by_name = {node.name: node for node in observed.nodes}
    deleting: set[str] = set()

    # 1-2. Instance-level safety nets: too old, or never joined the cluster.
    for instance in observed.instances:
        age = observed.now - instance.created_at
        if age > limits.max_lifetime:
            actions.append(DeleteInstance(instance.name, "exceeded max lifetime"))
            deleting.add(instance.name)
        elif instance.name not in nodes_by_name and age > limits.boot_timeout:
            actions.append(DeleteInstance(instance.name, "never joined the cluster"))
            deleting.add(instance.name)

    # 3. Idle tracking for nodes that are still alive.
    instance_names = {instance.name for instance in observed.instances}
    for node in observed.nodes:
        if node.name not in instance_names:
            # 4. Orphan: the VM is gone but the node object lingers.
            actions.append(DeleteNode(node.name))
            continue
        if node.name in deleting:
            continue
        if node.busy:
            if node.idle_since is not None:
                actions.append(ClearIdle(node.name))
        elif node.idle_since is None:
            actions.append(MarkIdle(node.name))
        elif observed.now - node.idle_since > limits.idle_timeout:
            actions.append(DeleteInstance(node.name, "idle too long"))
            deleting.add(node.name)

    # 5. Scale up.
    if should_create(observed, limits, deleting, nodes_by_name):
        actions.append(CreateInstance())

    return actions


def should_create(observed: Observed, limits: Limits, deleting: set[str], nodes_by_name: dict[str, Node]) -> bool:
    if observed.pending_pods == 0:
        return False
    surviving = [instance for instance in observed.instances if instance.name not in deleting]
    if len(surviving) >= limits.max_nodes:
        return False
    # A VM that hasn't joined yet will pick up the pending pods once it does;
    # creating another now would double-provision.
    booting = [instance for instance in surviving if instance.name not in nodes_by_name]
    return not booting
