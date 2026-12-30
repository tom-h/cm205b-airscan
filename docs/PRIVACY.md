# Publication and privacy

Use `tools/export_source.py` to prepare release source. It reads
`PUBLIC_FILES.txt`, checks every listed file and copies only those reviewed
bytes. The ZIP has fixed metadata and a SHA-256 manifest. Local agent guidance,
operational records, host configuration, scan outputs, credentials and Git
history are outside the public inventory.

The checks reject symlinks, traversal, private directories, missing files, user
home paths, private network addresses, email addresses and common credential
markers. One explicitly invented path in a negative test is allowlisted by
exact value; no entire test file is exempt. One generated JPEG fixture is
hash-pinned. The scanner encoder checks the four outgoing requests against
recorded hashes at runtime; no embedded packet exemption is needed in the
exporter. Other binary artifacts and long hexadecimal payloads are rejected.

Automated checks supplement manual review. They cannot guarantee that text is
free of personal information, identify every copied device identifier, or prove
authorship. Inspect documentation, examples, fixtures, defaults and packaging
before publication. Use invented identities and documentation-only addresses
in examples and tests.

## Keep operational data separate

Store host-specific deployment configuration, preflight plans, transaction
journals, hardware evidence and scanned documents outside public source. Do not
paste them into issues or support reports. Publish only the minimum relevant
behavior, error classification and non-sensitive version information.

The exporter does not copy `.git`. When preparing a release from a private
workspace, initialize a fresh repository inside the reviewed export. Deleting
files or adding ignore rules does not remove them from existing Git history.
Check the commit author name/email and staged files before publishing.

## Provenance and dependencies

Public source must contain original implementation, publishable protocol facts
and compatible dependencies. Vendor implementation, proprietary incoming USB
payloads and scanned documents are excluded. See
[the licence decision](adr/0003-gpl-2-or-later.md).

Public source does not bundle dependency binaries. Python, Pillow, zeroconf,
ifaddr and system libusb are supplied separately. Redistributing an assembled
deployment bundle requires a review of its dependency licences, notices and
corresponding-source obligations.
