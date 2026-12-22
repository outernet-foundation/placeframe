from datetime import UTC, datetime, timedelta

from nebius_gpu_autoscaler.reconcile import (
    ClearIdle,
    CreateInstance,
    DeleteInstance,
    DeleteNode,
    Instance,
    Limits,
    MarkIdle,
    Node,
    Observed,
    reconcile,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
LIMITS = Limits(
    max_nodes=1,
    idle_timeout=timedelta(minutes=10),
    max_lifetime=timedelta(hours=4),
    boot_timeout=timedelta(minutes=15),
)


def ago(minutes: int) -> datetime:
    return NOW - timedelta(minutes=minutes)


def observed(pending: int = 0, instances: list[Instance] | None = None, nodes: list[Node] | None = None) -> Observed:
    return Observed(now=NOW, pending_pods=pending, instances=instances or [], nodes=nodes or [])


def test_nothing_to_do():
    assert reconcile(observed(), LIMITS) == []


def test_pending_pods_create_an_instance():
    assert reconcile(observed(pending=2), LIMITS) == [CreateInstance()]


def test_no_create_while_one_is_booting():
    booting = Instance("gpu-a", created_at=ago(2))
    assert reconcile(observed(pending=1, instances=[booting]), LIMITS) == []


def test_no_create_at_max_nodes():
    running = Instance("gpu-a", created_at=ago(30))
    node = Node("gpu-a", busy=True, idle_since=None)
    assert reconcile(observed(pending=1, instances=[running], nodes=[node]), LIMITS) == []


def test_idle_node_gets_marked():
    instance = Instance("gpu-a", created_at=ago(30))
    node = Node("gpu-a", busy=False, idle_since=None)
    assert reconcile(observed(instances=[instance], nodes=[node]), LIMITS) == [MarkIdle("gpu-a")]


def test_busy_node_gets_unmarked():
    instance = Instance("gpu-a", created_at=ago(30))
    node = Node("gpu-a", busy=True, idle_since=ago(5))
    assert reconcile(observed(instances=[instance], nodes=[node]), LIMITS) == [ClearIdle("gpu-a")]


def test_idle_under_timeout_is_left_alone():
    instance = Instance("gpu-a", created_at=ago(30))
    node = Node("gpu-a", busy=False, idle_since=ago(5))
    assert reconcile(observed(instances=[instance], nodes=[node]), LIMITS) == []


def test_idle_past_timeout_is_deleted():
    instance = Instance("gpu-a", created_at=ago(30))
    node = Node("gpu-a", busy=False, idle_since=ago(11))
    assert reconcile(observed(instances=[instance], nodes=[node]), LIMITS) == [DeleteInstance("gpu-a", "idle too long")]


def test_lifetime_cap_deletes_even_a_busy_node():
    instance = Instance("gpu-a", created_at=ago(5 * 60))
    node = Node("gpu-a", busy=True, idle_since=None)
    assert reconcile(observed(instances=[instance], nodes=[node]), LIMITS) == [
        DeleteInstance("gpu-a", "exceeded max lifetime")
    ]


def test_instance_that_never_joined_is_deleted():
    instance = Instance("gpu-a", created_at=ago(20))
    assert reconcile(observed(instances=[instance]), LIMITS) == [DeleteInstance("gpu-a", "never joined the cluster")]


def test_orphan_node_is_deleted():
    node = Node("gpu-gone", busy=False, idle_since=None)
    assert reconcile(observed(nodes=[node]), LIMITS) == [DeleteNode("gpu-gone")]


def test_replacement_is_created_when_the_only_instance_is_being_deleted():
    instance = Instance("gpu-a", created_at=ago(5 * 60))
    node = Node("gpu-a", busy=True, idle_since=None)
    assert reconcile(observed(pending=1, instances=[instance], nodes=[node]), LIMITS) == [
        DeleteInstance("gpu-a", "exceeded max lifetime"),
        CreateInstance(),
    ]
