# Deployment lifecycle

The public Python boundary is `cm205b_airscan.deployment.Deployment`; its public
operations are `preflight`, `install`, `upgrade`, `rollback`, `uninstall`, and
`restore`. `cm205b-airscan-deploy` exposes the same operations after package
installation. In an isolated staging checkout use
`python3 -B -m cm205b_airscan.deployment` with that checkout's `src` on `PYTHONPATH`.

Preflight is read-only. Its JSON is **private**, including configuration-derived
values, artifact bytes, prior bytes, permissions, queues, network state and
protected configuration fingerprints. Keep configuration and plan files owned
by the invoking deployment operator with mode `0600` in an owner-private
`0700` directory. Never paste a plan or journal into a public support report.
A published report should contain only approved comparisons, counts and public
source checksums.

## Review and apply

The configuration names a scope, absolute target root, private transaction root,
one allowlisted service, and an exact file list. Every entry declares its
relative target, absolute staged source, numeric owner/group and final mode.
The scanner scope is restricted to the application releases/selector, private
scanner configuration, scanner unit, four fixed helpers and scanner sudoers
fragment. The isolated live scope admits only its disposable application tree
and its own unit. Neither scope admits changes to printing, networking,
discovery, SSH, other scanner services or system packages.

Build scanner artifacts with `deployment_bundle.build_bundle`. Supply every
runtime value explicitly: account, queues, listener, interface, trusted LANs,
verified identity, runtime/lock paths, limits and discovery choice. The runtime
paths are restricted to the scanner's application runtime. The bundle
uses the RGB300, native greyscale300, Text and synchronous RGB600 paths;
this does not advertise native 75–200 or 1200 acquisition. Application admission
rejects connections outside the configured LANs before handling HTTP. Systemd
also constrains network scope. Existing Avahi publishing is used only when
explicitly configured; loopback deployments can disable discovery.

The optional Boolean `approximate_rgb600_regions` defaults to `false`. Set it
in the private runtime input when building a candidate bundle; use the same
reviewed scanner-scope plan and rollback as any other configuration change.
No sudoers or helper-command argument changes are required. When enabled,
the existing RGB600 helper accepts only a bounded eSCL selection on standard
input and independently validates the native window plan. Empty standard input
still requests a full-page scan. Leave the setting off for exact region
placement or until the opt-in route has been verified on the installation.

Before applying, run preflight for the intended operation and save the complete
private plan. The mutating command requires that exact plan via `--plan`; it
rechecks the configuration, artifacts, targets, directory metadata, host facts
and receipt twice, including under an exclusive transaction lock. A changed
input requires a new reviewed plan. There is no force or skip-validation flag.

```sh
umask 077
python3 -B -m cm205b_airscan.deployment preflight --config "$REVIEW/scanner-config.json" > "$REVIEW/scanner-plan.json"
# Apply only after the scanner installation boundary is approved:
python3 -B -m cm205b_airscan.deployment install --config "$REVIEW/scanner-config.json" --plan "$REVIEW/scanner-plan.json"
```

Set `$REVIEW` to the root-owned private staging directory on the target host;
it must have mode `0700`. The configuration must refer to staged sources on that
host. Review the plan before applying it.

For upgrade, prepare the new release's staged artifacts and configuration. For
uninstall, use the installed release's exact file list and retain its staged
sources through completion; do not substitute a future release's manifest.
Request the corresponding plan using `preflight --for upgrade` or
`preflight --for uninstall`, then invoke that operation with `--plan`.
Uninstall restores the original file/service state,
including absence, and removes only empty directories created by deployment.
It retains the private transaction store and never removes the service account.
Upgrades may change the exact release file list. Existing managed bytes and
metadata must still match the installation receipt.

## Recovery

Each successful mutation returns a transaction identifier. Before the first
service stop, a durable private journal saves and verifies exact prior file
bytes, hashes, owner/group, permissions, directory metadata, service existence,
active/enabled state and prior ownership receipt. Atomic replacement, file and
directory synchronization, and a persistent pending status support recovery
after interruption. The private control directory and lock remain as audit
infrastructure; they are not scanner installation artifacts.

```sh
python3 -B -m cm205b_airscan.deployment rollback --config "$REVIEW/scanner-config.json" --transaction "$TRANSACTION"
python3 -B -m cm205b_airscan.deployment restore --config "$REVIEW/scanner-config.json" --transaction "$TRANSACTION"
```

Both restore the recorded prior state. Restoration is idempotent only while
that restored state still matches; it does not overwrite later edits. Restore
uses the verified journal and does not require the original source artifacts.
Foreign bytes, symlinks, directory content, corrupted journals, insecure state
files or conflicting transactions fail closed. Service absence is an explicit
state: restoration can recreate an uninstalled unit, or disable and remove a
new unit without leaving an enablement link.

A mutation failure attempts automatic restoration. A restoration failure is an
explicit fault and leaves a private `restoration-fault` journal. New deployment
work is blocked until the operator resolves it with `restore`. A process killed
without cleanup leaves `pending`/`restoring` for the same recovery route. Do not
manually delete the transaction store to bypass a fault. Backups are retained;
no age-based purge or broad recursive deletion is provided.

Systemd stop is bounded to 300 seconds to allow accepted acquisition cleanup;
its controlling command allows an additional ten seconds. The unit preserves a
failed runtime for investigation and removes only an empty runtime directory
from the deployment host namespace after verifying service stop. The unit
retains `RuntimeDirectoryPreserve=yes`: an empty-only removal inside its mount
namespace cannot reliably remove that mount. Nonempty runtime or failed service
stop remains an explicit fault. An ordinary service stop may retain the empty
runtime; lifecycle uninstall/rollback removes it.

## Validation and current status

`tests/test_deployment*.py` exercises disposable files and simulated services,
including mutation checkpoints, permissions, rollback, interruption and CLI
behaviour. They do not establish physical scanner qualification or compatibility
with every Linux host. CUPS must be running; Avahi is required when discovery is
enabled. Other tracked services may be absent, stopped or running: their states
and protected configuration are recorded and must remain unchanged. They are
never started, stopped or installed by scanner deployment. The tool does not install system packages
or create the service account. See [status](../STATUS.md).
