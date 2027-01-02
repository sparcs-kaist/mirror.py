# Public npm mirror

The built-in `npm` sync method builds static package indexes and tarballs
from the official public registry. It ships in the mirror.py wheel and uses
the existing worker, job log, watchdog and completion notifications.

## Provision the mirror

Use the {download}`example configuration <../../examples/npm/config-example.json>`
as a reference. Set a
dedicated non-root UID and GID, a DNS hostname, a slash-terminated URL prefix
and a package destination. Use the same absolute paths and Python environment
for both services. Only the official HTTPS registry is accepted. The default
concurrency of 16 applies across a job. The default seven-day scan interval
starts after the initial catalog and change feed catch-up finish. Incremental
updates continue between scans. Budget up to 50 minutes per invocation,
shortened for the watchdog.
An hourly schedule gives at most 168 sessions per week before other delays.

Mount a case-sensitive filesystem at the parent of the public destination.
Verify the volume first. As the worker user, provision a **new** empty directory
and a private sibling on that filesystem. The following example deliberately
fails if the directories already exist. Do not regenerate a missing marker
over an existing tree. Restrict writes to the worker and protect the parent
directory from other users.

```sh
python3 - <<'PY'
import json
from pathlib import Path

dst = Path("/srv/ftp/npm")
dst.mkdir(mode=0o755)
private = dst.with_name(f".{dst.name}.npm")
private.mkdir(mode=0o700)
info = dst.stat()
marker = dict(dst=str(dst.resolve(strict=True)), dev=info.st_dev, ino=info.st_ino)
(private / "identity.json").write_text(json.dumps(marker))
PY
```

Keep the sibling outside every web root. It contains the marker, SQLite
state, staging and any quarantined indexes. The worker takes an exclusive lock
on the destination directory. Missing mounts, changed identities and unsafe
permissions stop the job. After a volume move, stop scheduling and reconcile
the mount, ownership and backups before explicitly provisioning a new identity.
Back up state and data consistently under a stopped job. Lost or corrupt state
requires a fresh baseline and freezes deletion. Preserve unknown files and
restore known-good backups under operator control.

Use the normal scheduler or manual start for the configured package.
The standalone command does not supply the configured package URL prefix.
Manual full verification and refresh are deferred. A regular scan can detect
missing and truncated files. A matching recorded digest and compressed size
permit reuse, so same-size corruption needs independent integrity checking.
Schedule storage scrubs according to measured read throughput and production load.

## Serving

Mount only the public directory at `/srv/publish/npm` in a read-only static
server. Adapt the {download}`tested Nginx configuration <../../examples/npm/benchmarks/nginx.conf>` for
the certificate and hostname. Keep autoindex disabled and allow only GET and
HEAD. Test both encoded and decoded scoped names and the exact prefix before
switching traffic. Set the following in the client project.

```ini
registry=https://ftp.kaist.ac.kr/npm/
```

The mirror serves full JSON packuments and original archive bytes. It rewrites
only tarball URLs. It does not provide search, audit, signatures APIs,
per-version lookups, publishing, private packages or a proxy fallback. Git,
URL and file dependencies and install-script downloads are outside the mirror.
Keep old routes available throughout a hostname or prefix change and cache
expiry. A local rewrite can span multiple sessions. A later change supersedes
the previous target.

## Synchronization and monitoring

The first pass persists the initial replication sequence before listing keys.
Catch-up uses a fixed target. When a packument omits `_rev` or it differs from
the catalog revision, the worker retries once with `GET /{package}?write=true`
to [revalidate npm's cache](https://github.com/npm/npm-registry-fetch#caching-and-writetrue-query-strings).
The full revision must match before publication. A 404 on the second read
does not establish deletion. Failed packages retain their previous index and
a durable retry. Check the worker log for HTTP failures, rate limits, rejected
layouts, revision conflicts, storage headroom, progress and the oldest pending
item. Limits are 64 MiB of decoded JSON per document and 1 GiB per archive.
Redirects are rejected. HTTP 429 pauses persist across restarts. Delays over
seven days trigger a warning and a probe after seven days. No archives are extracted or executed.

`INITIALIZING` and `CATCHING_UP` describe incomplete initial work. A package
can be present while dependencies are unavailable. `CAUGHT_UP` describes a
completed feed interval only. `DEGRADED` identifies pending work or a blocked
policy. `FAILED` requires investigation before progress can resume. Never
advertise full coverage based solely on a successful process exit. Require
complete enumeration, successful catch-up, no known gaps and release client
checks. Alert on sustained backlog growth or scans missing their target.

See the {download}`bounded sample guide <../../examples/npm/benchmarks/README.md>` for reproducible client tests.
On the deployment host measure archive and metadata growth, file counts,
SQLite and staging space, peak RSS, requests, rate limits and catch-up speed.
Check ZFS dataset and special-vdev headroom and scrub impact where applicable.
Test with and without Varnish. Bound positive, negative and stale cache TTLs.
A small sample cannot establish registry-wide capacity or a bootstrap ETA.

## Withdrawal policy

Omit `settings.options.deletion` to keep all withdrawals and unlinking disabled.
A missing packument or omitted version is a candidate. An archive error alone
never establishes absence. Two distinct invocations must confirm current
absence. Retention must cover cache expiry and route migration. Unpublished
archives cannot be promised indefinitely to clients with old lockfiles.

The worker upgrades the private SQLite database to schema 2 on first use.
Back up both state and data before upgrading. A downgrade requires restoring
a consistent backup. Existing retry entries block withdrawal review until
reclassified. A publication failure after a matching revision does not block
review of unrelated candidates. Unknown failures, candidate conflicts and
incomplete catalog or feed checks still block review.

For a controlled dry run set `enabled` to false and `dry_run` to true inside
that object. Supply all of the following positive integer values based on
measured traffic and capacity.

| Keys | Meaning |
| --- | --- |
| `retention_seconds` | Minimum time after removing index references |
| `max_packages_per_set`, `max_packages_per_day` | Affected packages including version changes |
| `max_archives_per_set`, `max_archives_per_day` | Unique compressed archives |
| `max_bytes_per_set`, `max_bytes_per_day` | Total compressed bytes |

Keep package ceilings within 1,000 and 0.1% of the catalog per set and 5,000
per rolling 24 hours. Review the complete decision set, impact and destructive
test results before enabling anything. For an approved set, preserve all
measured limits, set `approval` to its logged decision hash, `dry_run` to false
and `enabled` to true. A policy change requires another dry run. Reservations
survive restarts. After retention, cleanup rechecks ownership and references.
Keep deletion disabled during rollout and whenever evidence is uncertain.

To roll back, stop npm scheduling and wait for the job to exit. Preserve the
public tree and private state. Restore previous routes and cache policies,
remove the npm package entry and reload the configuration. Check that the remaining methods still run.

## Validation record

In the bounded run with seed `20250308`, five of ten packages matched the
official catalog on the first read. Revalidation resolved the revision
mismatches for `concat-map`, `inherits`, `is-number`, `path-is-absolute` and
`wrappy`. All ten packages were published with their exact catalog revisions.
A direct registry sync also recovered the missing `_rev` for `ytu`.

The official catalog replay verified 138 versions and 1,070,005 archive bytes.
Node 22.24.0 and npm 10.9.9 completed a cold install and an official-lockfile
`npm ci` through the TLS prefix. This sample does not establish full registry
coverage or Yarn and pnpm compatibility.

A separate SQLite measurement inserted two million synthetic package rows in
batches of 1,000 in 55.66 seconds. A name-ordered scan in pages of 100 took
0.78 seconds. The database was 165,584,896 bytes with no archive records.
These measurements exclude network latency, archive verification and real
registry workload. No production retention or storage sizing follows from them.
