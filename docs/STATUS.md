# Version 0.9.0 status

Version 0.9.0 is a beta release for the Fuji Xerox DocuPrint CM205b. It provides
colour scanning at 300/600 dpi, greyscale and Text at 300 dpi, A4 regions and a
75-dpi overview. See [capabilities and limits](SUPPORT.md).

Physical scanning and Apple Image Capture workflows have been demonstrated.
Final release qualification is incomplete. Remaining verification covers
end-to-end 600-dpi output, service-side Text thresholds, cancellation,
retrieval after a client interruption, and USB/service recovery. These are
limits on release confidence, not a claim that every listed workflow is broken.
Automated checks use generated images and scripted transports; they do not
replace physical verification.

Only the CM205b is supported. Apple Image Capture on macOS is the reference
client; other Apple OS versions, mobile apps and Linux clients are unqualified.
Simultaneous printing and scanning is unsupported. The service is intended for
an explicitly configured trusted LAN and supplies neither HTTP authentication
nor TLS.

Deployment requires explicit host configuration and a reviewed preflight plan.
The installer requires active CUPS printing and, when discovery is enabled,
Avahi. Other tracked host services are protected when present but need not be
installed or running. Deployment still requires a supported Linux/systemd host
and explicitly supplied configuration. See
[deployment](deployment/LIFECYCLE.md), [hardware safety](HARDWARE-SAFETY.md) and
[qualification guidance](QUALIFICATION.md).
