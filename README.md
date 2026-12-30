# CM205b AirScan

A Linux service that exposes a USB-connected **Fuji Xerox DocuPrint CM205b**
over the local network using eSCL/AirScan.

## Supported modes

| Mode | Resolution | Output |
| --- | --- | --- |
| Colour | **300 and 600 dpi** | JPEG, PNG, single-page PDF |
| Greyscale | 300 dpi | JPEG, PNG, single-page PDF |
| Black-and-white Text | 300 dpi, adjustable threshold | One-bit PNG, single-page PDF |
| Overview | 300-dpi acquisition, 75-dpi output | JPEG, PNG, single-page PDF |

Final scans support A4 and rectangular regions within A4. Only the CM205b is
supported. There is no ADF, multipage scanning, OCR, or 150/1200-dpi mode.
See [capabilities and limits](docs/SUPPORT.md).

**Version 0.9.0 (beta).** Physical scanning and Apple Image Capture workflows
have been demonstrated; final release qualification is incomplete. Simultaneous
printing and scanning is unsupported. See [release status](docs/STATUS.md) for
remaining limitations.

## Try it without a scanner

Requires Python 3.11 or later.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
cm205b-airscan --demo
```

The demo serves generated colour images on loopback, with the same 300/600-dpi
output paths. Inspect it from another terminal:

```sh
curl http://127.0.0.1:8090/health
curl http://127.0.0.1:8090/eSCL/ScannerCapabilities
```

Stop with Ctrl-C. The demo does not access USB or publish network discovery.
For a physical scanner, follow the [Linux deployment guide](docs/deployment/LIFECYCLE.md).
Deployment uses an explicit host configuration, isolated application dependencies,
and a preflight/rollback workflow that preserves existing printing and services.

## Forking and development

You are welcome to fork this project and develop your own version. This
repository does not accept pull requests. See [the contribution policy](CONTRIBUTING.md).

```sh
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
```

Tests use generated images, scripted USB transports, temporary files and local
HTTP/DNS-SD. They never request a physical scan. See
[the architecture guide](docs/ARCHITECTURE.md).

## Prepare source for GitHub

```sh
python tools/release_review.py
python tools/export_source.py dist/cm205b-airscan-source
```

The export creates a folder and ZIP containing only [PUBLIC_FILES.txt](PUBLIC_FILES.txt),
plus a SHA-256 manifest. It excludes Git history, local evidence, host configuration,
and scanned documents. Start a **new Git repository from that exported folder**.
Review the export before publishing and keep private workspace history separate.
See [publication and privacy](docs/PRIVACY.md).

## Acknowledgements

Thanks to [nidan2703](https://github.com/nidan2703) for the independent
[Xerox WorkCentre 6027 Linux driver](https://github.com/nidan2703/xerox-workcentre-6027-linux-driver)
and its protocol notes. They helped us verify the CM205b's scan-settings packet
layout and investigate scanner-side region capture. The CM205b implementation
and device tests are separate; this project does not support the WorkCentre 6027.

## Licence

GPL-2.0-or-later; see [LICENSE](LICENSE). This is an independent project, with
no vendor affiliation or AirScan certification claim. No vendor driver or
proprietary incoming USB capture is distributed. This software is based in part
on the work of the Independent JPEG Group.
