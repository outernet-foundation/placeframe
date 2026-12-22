from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    nebius_project_id: str = Field(description="Nebius project the autoscaler creates GPU VMs in.")
    nebius_subnet_id: str = Field(description="Nebius subnet each GPU VM's network interface joins.")
    nebius_security_group_id: str = Field(description="Nebius security group attached to each GPU VM.")
    nebius_service_account_id: str = Field(description="Nebius service account the autoscaler authenticates as.")
    nebius_public_key_id: str = Field(description="ID of the service account's registered public key.")
    nebius_private_key: str = Field(description="PEM-encoded RSA private key of the Nebius service account.")

    nebius_platform: str = Field(description="Nebius compute platform for GPU VMs, e.g. gpu-l40s-d.")
    nebius_preset: str = Field(description="Nebius resource preset for GPU VMs, e.g. 1gpu-16vcpu-96gb.")
    nebius_image_family: str = Field(description="Nebius image family each GPU VM's boot disk is created from.")
    nebius_disk_type: str = Field(description="Nebius boot disk type, e.g. NETWORK_SSD.")
    nebius_boot_disk_gb: int = Field(description="Boot disk size in GiB for each GPU VM.")
    nebius_instance_name: str = Field(description="Name prefix for GPU VMs; a random suffix makes each name unique.")

    k3s_master_ip: str = Field(description="Public IP of the k3s server that GPU VMs join.")
    k3s_node_token: str = Field(description="k3s node token GPU VMs use to join the cluster.")
    ssh_public_key: str = Field(description="SSH public key authorized on each GPU VM.")
    gpu_node_label: str = Field(description="Node label GPU VMs register with, e.g. placeframe.io/gpu=true.")

    max_gpu_nodes: int = Field(description="Maximum number of GPU VMs the autoscaler runs at once.")
    poll_interval_seconds: int = Field(description="Seconds between reconcile passes.")
    idle_timeout_seconds: int = Field(description="Seconds a GPU node may sit idle before its VM is deleted.")
    max_lifetime_seconds: int = Field(description="Seconds after which a GPU VM is deleted regardless of load.")
    boot_timeout_seconds: int = Field(
        default=900, description="Seconds a GPU VM may run without joining the cluster before it is deleted."
    )

    namespace: str = Field(default="placeframe", description="Namespace the reconstructor pods run in.")
    dry_run: bool = Field(default=False, description="Log intended actions without creating or deleting anything.")


@lru_cache()
def get_settings() -> Settings:
    return Settings.model_validate({})
