from __future__ import annotations

from docker import DockerClient
from docker.models.containers import Container

LOCALIZER = "localizer"
RECONSTRUCTOR = "reconstructor"
MANAGED_SERVICES = frozenset({LOCALIZER, RECONSTRUCTOR})
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
CONTAINER_NUMBER_LABEL = "com.docker.compose.container-number"


def containers_by_service(client: DockerClient, project: str) -> dict[str, list[Container]]:
    # List each class's compose containers, stopped included, in container-number order
    containers: dict[str, list[Container]] = {}
    for service_name in sorted(MANAGED_SERVICES):
        matches = client.containers.list(
            all=True,
            filters={
                "label": [
                    f"{COMPOSE_SERVICE_LABEL}={service_name}",
                    f"{COMPOSE_PROJECT_LABEL}={project}",
                ]
            },
        )
        containers[service_name] = sorted(matches, key=container_number)
    return containers


def container_number(container: Container) -> int:
    # Return the compose container-number label when it is present
    labels = container.attrs.get("Config", {}).get("Labels", {})
    number = labels.get(CONTAINER_NUMBER_LABEL)
    if number is not None:
        return int(number)

    # Fall back to the numeric suffix of the name, refusing containers with neither
    if container.name is None:
        raise ValueError(f"container carries neither {CONTAINER_NUMBER_LABEL} nor a name")
    return int(container.name.rsplit("-", 1)[-1])
