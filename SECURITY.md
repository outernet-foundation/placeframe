# Security policy

## Reporting a vulnerability

Report vulnerabilities through GitHub private vulnerability reporting on this repository. Open the Security tab and choose "Report a vulnerability". Never open a public issue for a suspected vulnerability.

## Scope

In scope:

- Vulnerabilities in the server code.
- Vulnerabilities in the server's published images.

Out of scope — documented operator decisions, not vulnerabilities:

- Anonymous mode accepts unauthenticated capture uploads of gigabyte-scale tars.
- Anonymous mode accepts unauthenticated reconstruction jobs.
- Running anonymous mode on a public network is an operator decision that the [security documentation](https://outernet-foundation.github.io/placeframe-docs/Operations/security/) warns about.

## Supported versions

The prerelease channel is the only supported line; no earlier line is supported. Clients and servers ship as matched sets, so pin exact versions.

| Version | Supported |
|---|---|
| Newest `dev-*` prerelease | Yes |
| Every earlier build | No |
