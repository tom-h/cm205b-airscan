# Hardware and deployment safety

Preserve printing, networking, authentication and unrelated services. Deployment
must explicitly name its account, print queues, network interface, trusted LAN,
scanner identity and managed files. Review the exact preflight plan before
changing the host; modify only the named scanner service and its managed files.
See the [deployment lifecycle](deployment/LIFECYCLE.md).

Use isolated staging, bounded requests and timeouts, private backups and a
reviewed rollback procedure. Before physical work, identify the scanner,
permitted requests, time/resource limits, stop conditions and restoration checks.
Do not print and scan simultaneously. Record a failure before cleanup, and
verify restoration of any changed print queues and USB-printer binding.

Use existing authentication settings. Never place passwords or private key
contents in source, logs or support reports. Verify authorization in the command
context performing the change; refresh expired credentials in a private terminal.

Keep scan images, host configuration, plans and transaction journals private.
Never log image pixels or proprietary incoming USB payloads. Report bounded
phase/status information instead. See [privacy](PRIVACY.md) and
[qualification guidance](QUALIFICATION.md).

Do not claim eSCL certification or accept third-party certification terms without
the appropriate authorization.
