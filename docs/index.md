# Placeframe documentation

Placeframe is a self-hosted visual positioning system. You capture a place with a phone or a camera box, the server builds a 3D map from the capture, and client devices localize against that map to anchor content in the physical place. The server, the data, and the maps stay on hardware you control. The capture apps live in the [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool) repository.

Pick the route that matches what you are here for:

- **Run a server.** Start with [getting started](Deployment/getting-started.md), which takes you from an empty machine to a verified deployment. Then [deployment shapes](Deployment/deployment-shapes.md) helps you pick the shape that fits your network and your logins.
- **Build a client.** Start with [client authentication](Integration/client-auth.md), then the page for your platform: [Unity](Integration/unity.md), [Python](Integration/python-client.md), [TypeScript](Integration/typescript-client.md), or [C#](Integration/csharp-client.md).
- **Operate a deployment.** The [Operations section](Operations/index.md) holds monitoring, the runbook, backups, security, and the honest limits.
- **Understand the system.** The [Concepts section](Concepts/index.md) explains how the services cooperate and how a capture becomes a map, and why both are shaped the way they are.

> [!IMPORTANT]
> Something is broken and you need it back now. Skip the tour and open the [troubleshooting runbook](Operations/troubleshooting.md).
