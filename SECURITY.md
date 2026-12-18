# Security policy

## Reporting a vulnerability

Report vulnerabilities through GitHub private vulnerability reporting on this repository: open the Security tab and choose "Report a vulnerability". Never open a public issue for a suspected vulnerability.

## Scope

In scope:

- Vulnerabilities in the server code.
- Vulnerabilities in the server's published images.

Out of scope — documented operator decisions, not vulnerabilities:

- Anonymous mode accepts unauthenticated capture uploads of gigabyte-scale tars.
- Anonymous mode accepts unauthenticated reconstruction jobs.
- Running anonymous mode on a public network is an operator decision that the [security documentation](https://outernet-foundation.github.io/placeframe-docs/Operations/security/) warns about.

## Supported versions

The prerelease channel is the real channel: only the newest dev build is supported.

| Version | Supported |
|---|---|
| Newest `dev-*` prerelease | Yes |
| Earlier `dev-*` prereleases | No |
| Earlier stable line (1.x) | No |

The [migration guide](https://outernet-foundation.github.io/placeframe-docs/migration-2.0/) covers moving off the earlier stable line. Clients and servers ship as matched sets: pin exact versions.
