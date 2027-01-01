# npm

Maintain a read-only full mirror of the public npm registry. mirror.py fetches
package metadata and every public tarball, verifies downloads, and writes a
static tree for a separate HTTP server. It does not run package code and does
not provide npm publishing, search, authentication, or audit APIs.

The initial population can take many scheduled runs. Each run saves a bounded
checkpoint before the global runtime limit and the next run resumes from that
point. After initial population, the method processes the npm change feed and
spreads a full filesystem and registry scan across normal scheduled runs.

## Requirements

- Use the official public registry URL `https://registry.npmjs.org` as
  `settings.src`. Custom and private registries are not supported.
- Set the top-level `hostname` to the DNS name that serves this mirror. Do not
  include a scheme, credentials, port, or path.
- Set `href` to the absolute public web path. mirror.py combines HTTPS,
  `hostname`, and `href` when rewriting tarball URLs. There is no separate
  public URL option.
- Give `settings.dst` a dedicated, normalized, non-root absolute directory.
  It must be empty when npm mirroring takes ownership. Confirm the filesystem
  has enough space and inodes for a full registry. Check upstream bulk access
  and redistribution terms before enabling a public mirror.
- Serve only `settings.dst`. The synchronizer keeps its lock, ownership marker,
  and staged files in a private sibling on the same filesystem, such as
  `/srv/mirror/.npm-private/` for `/srv/mirror/npm`. Give the configured Worker
  UID/GID permission to create both directories, or pre-create both with that
  ownership. Keep both trees separate from other package destinations.
  The private directory must have mode `0700`. On a dedicated
  mount, put both directories under the mount point for atomic publication.

The master stores durable cursors and retry state in
`/var/lib/mirror/stat.json`. The master and the npm subprocess must share
`/run/mirror-npm/` outside the web root. The master creates this directory
with mode `0711`. If it cannot create directories under `/run`, provision
the directory with the master's ownership and mode `0711` at boot.
The subprocess needs access to the installed npm module through the same
Python interpreter used by the master. No worker protocol change is required.

The synchronizer uses only Python standard-library networking. No database or
external synchronization executable is required.

## Package options

| Option | Type | Default | Required | Description |
|--------|------|---------|----------|-------------|
| `concurrency` | integer from 1 to 64 | `16` | No | Combined maximum for metadata and tarball requests. |
| `scan_interval` | positive ISO 8601 duration | `P7D` | No | Target time for one rolling registry and local-file scan. Supports days, hours, minutes, and seconds. |

Unknown options are rejected. `scan_interval` controls distributed verification
work and does not create another scheduler. `syncrate` remains the interval at
which the daemon starts each resumable unit of work.

## Example

This entry is ready to place inside the top-level `packages` object. It is
disabled deliberately because enabling it starts a full public-registry mirror.

```json
"npm": {
  "name": "npm",
  "id": "npm",
  "href": "/npm",
  "synctype": "npm",
  "syncrate": "PT1H",
  "disabled": true,
  "link": [{ "rel": "HOME", "href": "https://www.npmjs.com/" }],
  "settings": {
    "hidden": false,
    "src": "https://registry.npmjs.org",
    "dst": "/srv/mirror/npm",
    "options": {
      "concurrency": 16,
      "scan_interval": "P7D"
    }
  }
}
```

With top-level `hostname` set to `ftp.kaist.ac.kr`, the client registry is
`https://ftp.kaist.ac.kr/npm/`. Changing `hostname` or `href` rewrites stored
metadata over resumable runs without downloading verified tarballs again.
Changing the destination starts a new population with independent cursors.

## Progress and recovery

The first run records the sequence at `https://replicate.npmjs.com/registry/`
before paging through `_all_docs`. It fetches full metadata for each package
from the official registry and follows `_changes` to catch up with changes
made during enumeration. Later runs process the change feed, due retries and
a share of the rolling scan. Downloads never depend on a client request.

During local reconciliation the worker uses the
[npm replication API](https://github.com/orgs/community/discussions/152515)
to look up batches of up to 256 names. It sends a read-only POST to
`_all_docs` so the list of keys does not have to fit in a URL. Allow this
outbound request when filtering traffic from the worker.

Catalog revisions can be ahead of the public package metadata. The mirror
can populate verified versions from the public document and revisit the
mismatch during a scan. It will not roll back a newer local revision or
remove files based on metadata behind the expected revision.

An `ACTIVE` job can represent one successful batch of a larger population.
Before exposing a new mirror, inspect the package's private
`status.statusinfo.npm` in [stat.json](../guide/state-files.md). Check for
`phase` equal to `incremental`, an empty `retry` queue, no `pending` removals
and a recent successful sync. The `initial` and `catchup` phases indicate
that initial population is still underway.

Each scheduled run has a budget of 250,000 requests and observes the global
runtime limit. A successful checkpoint includes the cursor and failed package
IDs together. Reaching either limit reports an error if package failures
remain. A worker restart replays the last unfinished batch. Long
HTTP 429 pauses are stored in `retry_at`. If 1,024 outstanding retry entries
are already in use, the job reports an error and retains the previous cursor.

Use the job log to track the current sequence, scan progress, overdue scans
and the oldest outstanding retry. Measure the request volume, storage,
inode usage and scan duration on the intended filesystem before increasing
concurrency.

### Checkpoint recovery

For each scheduled run, the npm module creates a private directory under
`/run/mirror-npm/`. The master writes the starting state to `init.json`.
The npm subprocess submits one batch at a time in `request/pending.json`
and waits for the master to save it in `stat.json` before accepting
`ack.json`. The worker only supervises the process.

Do not remove these files while a job is running. After a master restart,
the npm module resumes the same exchange. If a batch was already saved,
an exact retry receives the same acknowledgement. After a reboot the next
run starts from `stat.json`. At startup the module closes exchanges without
a matching active run, so a job removed while the master was offline cannot
wait indefinitely for acknowledgement. Standalone maintenance does not use
this channel.

## Static Nginx configuration

The following minimal mapping assumes `settings.dst` is `/srv/mirror/npm`.
Keep the private sibling outside every static location.

```nginx
location ^~ /npm/ {
    root /srv/mirror;
    autoindex off;
    disable_symlinks on from=/srv/mirror/npm;
    limit_except GET HEAD { deny all; }

    default_type application/octet-stream;
    types {
        application/json json;
        application/octet-stream tgz;
    }

    try_files $uri/index.json $uri =404;
}
```

Test the final server with ordinary and scoped package names. In particular,
verify that `/npm/@types%2fnode` resolves to the scoped package metadata while
the ownership marker and partial downloads return 404 for every HTTP path.
The daemon state directory containing `stat.json` must also remain private.

Set the registry in the user's or project's `.npmrc`.

```ini
registry=https://ftp.kaist.ac.kr/npm/
```

Package locks created through this mirror contain its prefixed tarball URLs.
Before relying on a lock generated against another registry, test it with
an empty cache and upstream access blocked. Check that the client's registry
host replacement preserves the `/npm/` prefix. If an absolute `resolved` URL
bypasses the prefix, update the affected lockfile through the mirror.

## Verification and maintenance

Every new tarball is streamed to private staging and checked against
`dist.integrity`, preferring SHA-512. Older packages use `dist.shasum` only when
integrity is absent. Verified files and metadata are published atomically.
Routine scans check upstream revisions, local metadata, file presence, and a
recorded compressed size. Storage-level checksum tools such as ZFS scrub remain
independent.

The verified compressed size is recorded as `user.mirror.size` when supported.
A missing attribute or a size mismatch triggers a digest check. Filesystems
without user extended attributes fall back to existence checks for unchanged
archives. A changed digest always triggers verification. A matching size
cannot reveal same-length corruption.

If a digest changes at an existing URL, all replacement downloads must pass
verification before switching files. Private hard links retain the previous
archives until the index is published. After an interruption the next run
checks the index inode, restores the previous files when the old index is
still live and removes the temporary links.

Run either manual operation with the configured package identity. These modes
share the destination lock with the daemon and do not update daemon state.

```bash
mirror standalone npm --config /etc/mirror/config.json --id npm --option mode=verify
mirror standalone npm --config /etc/mirror/config.json --id npm --option mode=refresh
```

`verify` walks the local tree once, hashes every referenced tarball and repairs
failures. `refresh` refetches every package metadata document, including those
whose upstream revision appears unchanged. Use it to restore missing versions
in a locally valid index. Stop the daemon's npm job before starting either
operation. Interrupted maintenance starts over. Only scheduled jobs remove files.

## Permanent removals

The synchronizer preserves deprecated versions. After initial catch-up it
permanently removes confirmed withdrawals without a retention period.

| Candidate | Confirmation |
|-----------|--------------|
| Package deletion in the feed | A direct registry check confirms absence. |
| Local-only package | Finish the catalog and reconcile changes, check the name directly in the catalog and confirm absence on separate runs. Check again before unlinking. |
| Removed version or obsolete archive | Fetch metadata independently and require the same revision and no reference to the file. |

The master saves the proposed removals before the worker withdraws or updates
the index and unlinks obsolete archives. Replay repeats confirmation.
Timeouts, rate limits, invalid responses and incomplete scans never authorize
deletion.

If a batch would bring the run above 1,000 file removals, the worker stops
before applying that batch. The job reports `ERROR` and saves the proposed
count in `blocked_deletions`. Automatic retries remain blocked. Check the
source, destination and logs before resuming. Once the cause has been resolved,
stop the master and worker, back up `stat.json`, reset only that package's
`status.statusinfo.npm.blocked_deletions` to `0`, and start the worker and
master again. The safety limit applies again on replay.

## Unsupported npm operations

The mirror serves the metadata and tarball GET requests used for installation.
It has no dynamic security API, so `npm audit` against this registry fails. Run
`npm ci --no-audit` to install without an audit request. Run an explicit audit
against the official registry when sending the project's dependency versions
to that service is acceptable.

```bash
npm audit --registry=https://registry.npmjs.org/
```

Install scripts may download tools from unrelated hosts. Mirroring npm registry
content does not make those external downloads available offline.
