from kubernetes import client, config
config.load_incluster_config()        # inside the pod
kube = client.CoreV1Api()

from nebius.sdk import SDK
from nebius.api.nebius.compute.v1 import InstanceServiceClient, DiskServiceClient
from .settings import Settings
import asyncio

sdk = SDK(credentials=...)            # service-account private key + public key id + account id
instances = InstanceServiceClient(sdk)
disks = DiskServiceClient(sdk)`

async def main():
    settings = Settings()

    config.load_incluster_config()
    kube = client.CoreV1Api()

    sdk = SDK(credentials=None) # im going to fill this in after
    disks = DiskServiceClient(sdk)
    instances = InstanceServiceClient(sdk)

def get_pending_pods(kube, settings) :
    return kube.list_namespaced_pod(kube, field_selector="status.phase=Pending")



def run():
    asyncio.run(main())
