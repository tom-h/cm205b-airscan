# Capabilities and limits

| Scan | Acquisition | Delivered geometry | Formats |
| --- | --- | --- | --- |
| Colour 300 | RGB 300 × 300 dpi | A4: 2480 × 3508; requested regions | JPEG, PNG, single-page PDF |
| Colour 600 | RGB 600 × 600 dpi | A4: 4960 × 7016; requested regions | JPEG, PNG, single-page PDF |
| Greyscale | Native 8-bit 300 × 300 dpi | A4: 2480 × 3508; requested regions | JPEG, PNG, single-page PDF |
| Text | Native greyscale 300, software threshold | One-bit A4 or requested region | PNG, single-page PDF |
| Overview | RGB 300 × 300 dpi | 620 × 877 at 75 dpi | JPEG, PNG, single-page PDF |

Regions use a top-left origin and integer 1/300-inch coordinates within a
2480 × 3508 area. By default, acquisition captures the accepted full-page raster
and extraction happens after device cleanup. A 600-dpi region has twice the
pixel width and height of the same 300-dpi region. Source acquisition extents
and delivered A4 extents differ; `contract.py` and `geometry.py` keep those
definitions separate.

An operator can opt in to **approximate RGB600 regions** with
`"approximate_rgb600_regions": true` in the scanner deployment configuration.
Eligible selections use a padded native window, then crop at the nominal
coordinates without resampling. The result has the requested dimensions and
600-dpi density, but content can be slightly shifted; use the default route for
exact placement or tight framing. The 1 mm experimental placement criterion is
not a guaranteed bound for every selection. Full-page, near-edge and large
selections use the full-page route, chosen before acquisition. A native failure
is a failed job, not an automatic full-page rescan. The switch leaves 300 dpi,
75-dpi overview, and the advertised settings unchanged. The integrated opt-in
route has not yet been physically qualified.

Text has a threshold from 0 to 255, default 127; equality maps to black.
Greyscale and Text at 600 dpi, Text JPEG, asymmetric resolutions, other final
resolutions, TIFF, JPEG2000, full-bed final scans and multiple pages are rejected
before acquisition. The 75-dpi mode is a full-area overview only.

## Clients

Apple Image Capture on macOS is the reference client. Earlier physical trials
completed colour at 300/600 dpi, rectangular regions, greyscale, Text and
overview workflows. This is not a claim of qualification across every Apple OS
version or iPhone/iPad app. Image Capture may convert formats or rewrite density
metadata when saving; service results and client-saved files must be assessed
separately.

Linux clients are unqualified. An observed sane-airscan version silently coerced
600 dpi to 300 and did not expose Text. A successful client request alone does
not establish its actual resolution. Simultaneous printing and scanning is
unsupported; use them separately. Scan time depends on the host, connection and
scanner state; there is no fixed overview latency guarantee. See [status](STATUS.md).

## Resource and privacy policy

One acquisition and one retained result are allowed at a time. Successful delivery
removes the result; unclaimed results expire within 120 seconds. Deletion
or expiry cannot release an in-flight delivery's reservation early: new jobs
remain busy until that response write finishes or fails, even if its job returns
404. Cancellation acknowledgement is separate from safe device cleanup.
Configured acquisition and systemd bounds allow the 600-dpi path to finish cleanup
before stopping.

At most 32 job records are kept, including the current job. When a new job needs
room, the oldest terminal record with no document or active work is removed;
its ID then returns 404, even if its time limit has not elapsed. The latest fault
remains until explicit deletion or normal expiry. This does not evict active
scans, cleanup, retained results or in-flight delivery reservations, or extend
their existing deadlines.

The deployment caps resident memory and private storage at 512 MiB each. HTTP
reads have a 10-second total budget per request, including idle persistent
connections, request line, headers and body. Slow arrivals do not renew it.
The default cap is 16 admitted connections/workers with a finite listen backlog;
excess connections close before starting a worker. Service configuration may
tighten the read budget and select a connection cap from 2 to 32. Aggregate
request line/headers and POST bodies each have a separate 64 KiB limit. Ambiguous
framing, truncated input and bodies on GET/DELETE are rejected with connection
closure. Accepted scans retain their separate acquisition and cleanup deadlines.

HTTP request metadata uses fixed route templates. `/health` and `/diagnostics` report
bounded status and aggregate counts, without images, paths or device identities.
Network access is intended for an explicitly configured trusted LAN, with no
HTTP authentication or TLS supplied by this service. Do not expose it publicly.
