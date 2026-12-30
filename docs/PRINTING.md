# Printing with the DocuPrint CM205b on Linux

The working setup uses a Raspberry Pi running Linux as a print server for a
USB-connected Fuji Xerox DocuPrint CM205b. CUPS handles printing, and CM205b
AirScan handles scanning separately. The printer renderer is existing Linux
software; the local additions show progress during server-side rendering. You
do not need AirScan to print.

## Queues and rendering

Both CUPS queues use the same USB printer and the **Fuji Xerox DocuPrint CM205
Foomatic/foo2hbpl2 (recommended)** printer description. The colour queue
defaults to colour; the greyscale queue defaults to monochrome. Both default
to A4 and **1200 × 600 dpi for printing**. These are printer settings, not
scanner capabilities.

The Pi renders the jobs rather than expecting the client to speak the
printer's protocol:

```text
Client → IPP/CUPS → PDF or PostScript → cm205b-progress → foomatic-rip
       → foo2hbpl2-wrapper → Ghostscript raster → foo2hbpl2 → HBPL → USB printer
```

The packaged `foo2hbpl2-wrapper` selects Ghostscript's monochrome PBM output
for monochrome jobs or its `bitcmyk` output for colour. The `foo2hbpl2` encoder
turns those rasters into the printer's HBPL data stream. The installed
components are CUPS, `cups-filters` for `foomatic-rip`, Ghostscript, and
`printer-driver-foo2zjs` plus its `-common` package. CUPS and Avahi advertise
both queues over IPP with AirPrint discovery information. The printer itself
remains a USB device; the Pi provides the network endpoint.

## What the local wrappers add

The two queue descriptions route CUPS PDF and PostScript through a local
Python filter, `cm205b-progress`, which delegates to `foomatic-rip`. The local
Foomatic filter search path also includes narrow `foo2hbpl2` and `gs` shims:

- **Encoding progress.** The `foo2hbpl2` shim runs the packaged encoder,
  forwards the HBPL bytes unchanged, and counts page-end records as the
  encoder emits them. It reports rendering and forwarding milestones to CUPS
  on standard error. A rendered page is not proof that it has printed.
- **Page totals when reliable.** `cm205b-progress` adds totals to CUPS status
  messages for simple jobs when Foomatic provides a usable document page
  count. It avoids assuming that input and output page counts match when page
  selection, N-up, booklet layout or reordering are in use.
- **Faster counting, not lower print quality.** The `gs` shim uses 150 dpi
  only for Foomatic's specific PostScript bounding-box page-count probe on
  these queues. Final page rendering still uses the requested print resolution.

This is a description of the working setup, not an installer for the local
wrappers. The packaged stack does the rendering; the wrappers improve progress
reporting without changing the printer data. The setup has completed A4 test
pages and greyscale PDF alignment targets. Advertisement alone does not
establish compatibility with every print client.

## Sharing the USB device with AirScan

Keep working print queues in place when installing AirScan. In the
[AirScan deployment guide](deployment/LIFECYCLE.md), list both queues targeting
this device in the scanner configuration's `queues` list. AirScan checks for
pending print jobs, temporarily pauses enabled queues and releases the Linux
USB printer binding for the scan. During cleanup it restores the binding and
the queues' previous enabled states. It does not install print drivers or
change printing defaults.

Do not print and scan at the same time. On the Pi, `lpstat -t` shows queue
state and `lpstat -W not-completed -o` lists unfinished print jobs. If a queue
does not return after a scan, check AirScan's status before changing CUPS
settings. See [hardware safety](HARDWARE-SAFETY.md). Keep hostnames, USB device
URIs, serial numbers and live CUPS or Avahi configuration out of published
examples.
