# Architecture

The service controls USB directly and exposes eSCL. SANE is a possible client;
it is not a required layer between this service and the scanner.

| Module | Responsibility |
| --- | --- |
| `config.py`, `discovery.py` | Validated service limits, safe request metadata and DNS-SD lifetime |
| `escl.py` | Capabilities, XML validation and protocol status documents |
| `http.py` | Trusted-client admission, connection ownership, request framing, byte limits and read deadlines |
| `service.py` | eSCL routes, validated source selection and output rendering |
| `jobs.py` | Exclusive job lifetime, acquisition completion, delivery leases, cancellation, expiry, shutdown and immutable status |
| `diagnostics.py` | Privacy-safe aggregate JSON from status snapshots |
| `source.py`, `physical.py` | Scan source interface and validation of physical results |
| `contract.py`, `geometry.py` | Fixed outgoing acquisition contracts and requested output regions |
| `raster.py`, `preview.py` | Validated raster conversion, density, PDF geometry and overview rendering |
| `helper_client.py`, `helper.py`, mode helpers | Narrow unprivileged-to-privileged acquisition interface and private result transfer |
| `coordinator.py`, `linux.py`, `retry.py` | Scanner lock, print queue/USB printer restoration and bounded busy retry |
| `acquisition.py` | Scanner-session interpretation, exact raster assembly, cancellation drain and bounded protocol recovery |
| `usb.py` | Bounded opaque-byte I/O, explicitly requested read pipelines and transfer cleanup |
| `deployment*.py` | Explicit host configuration, isolated bundle construction and transactional install/rollback |

## Privileged helper setup

`helper.run_mode_helper` owns mode policy and physical-source assembly for all
four fixed privileged commands. The small mode entry modules supply their fixed
mode; deployment's `helper_main` supplies the validated runtime configuration
loader. Package commands retain their existing default account/queues, while
deployment commands use the explicitly configured account/queues and lock.
Both paths share coordination, bounded retry, encoding and private publication.
RGB600 retains synchronous USB reads. Configured account resolution precedes
acquisition; configuration cannot select a new acquisition contract.

Once the shared helper client launches a command, it waits for completion even
if cancellation polling or marker creation/close fails. Error propagation and
owned-file removal follow that wait. Marker ownership begins on successful
creation, so a close error cannot leave an untracked marker. The privileged
helper retains its deadline and restoration responsibility; the client does not
kill or time out a child that may still own the scanner.

## Physical-result validation

Each physical scan source admits the supported scanner and invokes its fixed
mode. All four sources then use `physical.validated_physical_document` to require
completion, device cleanup, restored print queues and USB printer binding, and
both byte counts matching the source's fixed raster contract. The shared check
preserves existing failure order and overview-specific error messages.

## Inbound HTTP resources

`BoundedHTTPServer` owns connection admission and release, including failed worker
startup. Trusted-LAN checks precede admission; excess connections close before
creating a worker. `BoundedHTTPRequestHandler` owns one absolute read deadline
per request, including idle keep-alive, request line, headers and body. Each
socket receive uses the remaining budget, so slow trickles cannot renew it.
Aggregate headers and request bodies have separate 64 KiB limits. Ambiguous
framing and truncated input close the connection before job admission; routes
explicitly close rejected POSTs whose bodies have not been read.

The read budget ends before routing a body-free request or processing a complete
POST. Acquisition keeps its own lifetime and cleanup rules; document writes keep
their existing delivery bound. Shutdown closes idle/partial readers, lets the
job owner drain processing scans, and prevents another request on those sockets.
The HTTP module has no scanner or job-state knowledge.

## Scan-job lifetime

`run_service` creates one `ScanJobs` owner. HTTP code submits an already validated
acquisition/rendering callback and uses the owner's create, retrieve and delete
operations. All mutable job state, locking, deadlines, retention and cancellation
rules live inside `jobs.py`; diagnostics and eSCL receive immutable snapshots.
Snapshots contain status/counts, not image data or source exceptions.

The visible job dictionary has a fixed 32-record cap, including the current job.
Admission is its only insertion point. After existing resource/busy checks pass,
it evicts the oldest terminal, document-free record when it needs room. Active
acquisitions, cleanup, retained results and delivery reservations are protected;
the latest fault is kept until explicit deletion or normal expiry. This bounds
metadata and status generation without a separate history store or count. Old
terminal job IDs may return 404 before their time limit under history pressure.

Retrieval leases a document while the socket write runs outside the job lock.
Success consumes it; a failed delivery preserves it for the same job's retry.
The owner tracks the single in-flight delivery independently of the visible job
list. DELETE or expiry may remove the job and return 404 for later retrieval,
but admission stays closed until that delivery succeeds or fails. A removed
result cannot be resurrected by a failed write. Status snapshots still describe
visible jobs and retained results; the delivery reservation stays private.
Stopping closes admission and signals cancellation. Completion events account for
both synchronous and background acquisition, so shutdown waits for cleanup rather
than an idle HTTP connection. Unstarted workers cannot leave a pending drain.

## Protocol session and USB transfers

Acquisition owns command meanings, header parsing and session transitions. Its
allowlisted settings write requests `stream_response=True`; receiving a complete
terminal status ends the read stream. USB transport does not identify settings
by packet length or infer terminal status from returned bytes.

`ScannerTransport.write` quiesces existing reads before any write and optionally
starts a response pipeline. `stop_read_stream` cancels queued reads; `read` returns
opaque bytes. Transfer lengths, timeouts, queue depth and libusb cleanup remain
bounded inside USB. Fixed RGB600 setup disables read-ahead, overriding streamed
response requests. Protocol cleanup still precedes encoding.

## Raster conversion

The existing RGB300/600 entry functions share private conversion mechanics in
`raster.py`, retaining their fixed modes and limits. A decoded RGB JPEG has one
owner through validation and conversion, with explicit close on every exit.
Size/mode and RGB600 density checks use that same decoded image. RGB regions,
greyscale and overview use shared JPEG/PNG/PDF encoding mechanics; Text keeps its
separate one-bit threshold path. Overview retains its fixed size and source cap.

Full-page JPEGs and their PDF embeddings retain pass-through behavior, with
the existing JFIF correction at 300/75 dpi. Full-page sources close before PDF
assembly. Crop geometry, quality, density, PDF colour space and byte limits are
unchanged. Native-raster encoders and acquisition/cleanup ordering are unchanged.

## Scan flow

1. Validate mode, format, resolution and region before claiming a job.
2. On `NextDocument`, invoke the configured scan source. A physical source uses
   a fixed privileged helper, which coordinates printer ownership and USB access.
3. Validate completion and restore print queues and the USB printer interface.
4. Convert the accepted raster to the requested region/format, preserving density.
5. Deliver once. A disconnected client can retry the same result until expiry.

`run_service` is the serving interface; its sources are injected. Tests substitute
scripted sources and transports through the same interfaces. `RecordedRasterContract.settings_packet()`
encodes a four-byte command and 160 bytes of little-endian settings. Channel
count determines colour selector and bit depth. The recorded requests have
zero device origins; output regions never enter this encoder. Before replacing
only the six clock bytes at offsets 16–21, it verifies the entire request at its
recorded time against the approved hash for that mode. The opt-in approximate
RGB600 path derives its request from the validated RGB600 packet and replaces
only the rectangle, using a plan independently checked by the privileged helper.
A matching protocol layout on another model is not permission to send these
settings to it.

The package initializer only exports the serving interface. Protocol helpers and
job implementation stay in their own modules. Historical experiment names do
not determine production module or test names.
