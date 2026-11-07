---
status: accepted
---

# Expose eSCL directly rather than require a SANE backend

The CM205b AirScan service will control the supported scanner over USB and expose
eSCL directly. We chose this boundary because the required outcome is a network
scanner, the existing SANE `xerox_mfp` backend does not speak the observed CM205b
protocol, and inserting a custom SANE backend plus another network daemon would
add a second integration layer and pressure to modify the host's system packages.
The acquisition boundary should remain reusable so a later SANE backend can be
added as a separate adapter if a concrete local-SANE workflow justifies it.
