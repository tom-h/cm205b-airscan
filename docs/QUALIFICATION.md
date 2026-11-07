# Physical qualification

Automated tests exercise generated images, scripted USB transfers, HTTP behavior
and simulated host operations. They establish software behavior on those inputs;
they do not prove physical image quality, client compatibility or recovery on a
particular installation. Current release confidence is described in
[status](STATUS.md).

## Record what was verified

Identify the software version, scanner model, host platform and reference client.
Record the complete request: source, colour mode, acquisition/output resolution,
format, threshold where applicable, and region x/y origin, width and height.
Keep the client's selected settings, the transmitted request and the saved file
distinct; clients may convert formats or rewrite density metadata.

Check physical origin, extent, orientation, readable detail and tone as well as
pixel dimensions. Distinguish service-side Text thresholding from a client's own
black-and-white conversion. Assess cancellation, interrupted-client retrieval
and recovery separately from a successful scan.

Use only the [supported modes](SUPPORT.md). Carry existing results forward when
their relevant dependencies are unchanged; a change calls for verification of
the affected behavior rather than an automatic repeat of every physical check.
Keep incomplete or failed results explicit and avoid extending a result to
untested models, platforms or clients.

## Protect the host and evidence

Follow [hardware safety](HARDWARE-SAFETY.md). Agree a bounded plan before device
access, including permitted requests, resource limits, stop conditions and
restoration. Record failures before cleanup and verify that any changed print
queue or USB-printer state is restored. A successful scan does not by itself
establish safe cancellation or restoration.

Keep scan images, host identities, network configuration and detailed execution
records in private storage. Public reports should describe the version, behavior
verified and remaining limitations without including personal deployment data.
