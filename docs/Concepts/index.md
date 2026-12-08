# Concepts

The other sections of these docs are instructions. This section is the explanation underneath them: what the system is doing, and why it is built the way it is.

## The system

- [Architecture](architecture.md): the services and how they cooperate, the three data paths that move everything through the stack, the lease and worker-pull model behind reconstruction, and the GPU reconcile loop that fits two GPU workloads on one card. The design rationale lives here too: why the lease-server carries no authentication, why blobs live in an S3-compatible object store, and why the GPU services split off the API.

## The pipeline

- [Reconstruction](reconstruction.md): how a capture becomes a localization-ready map, from canonicalization and feature extraction to structure from motion and the map frame. The page explains the choices inside the pipeline: compressed descriptors, priors decided by the rig, keyframes picked by motion. It then follows one job through the lease lifecycle from claim to result, including pause, resume, preemption, and the error budget.

## When to read which

Read [architecture](architecture.md) for the shape of the whole system, before operating one or while you do. Read [reconstruction](reconstruction.md) when a capture sits in the queue and you want to know what is happening to it, or when you need the reason behind pause, resume, and rerun behavior. Neither page needs a running deployment.
