# Bounded npm live sample

This benchmark records seed `20250308` and ten pinned roots. It keeps every
published version of those roots. Non-root dependencies contain only versions
selected by the preserved official-registry lockfile, so the sample does not
recursively collect historical transitive versions.

The build has explicit 16 MiB metadata, 8 MiB per archive, 256 MiB aggregate,
and 15 minute limits. It verifies each archive against SRI or `shasum`, compares
packuments after only local tarball URL substitution, and uses the production
publication and destination-state code.

Run from the repository root with the built-in npm sync method.

```sh
uv run python examples/npm/benchmarks/live_sample.py dist/npm-live-sample
examples/npm/benchmarks/client_check.sh dist/npm-live-sample
```

The client check preserves the official lockfile, starts a TLS static server,
and places the npm client and server on a uniquely named internal Docker
network. It uses the official `node:22-alpine` client image under the invoking
user's UID and GID with a private writable `HOME`. The static server uses
`nginx:stable-alpine`. The script checks that its unique Docker names are unused
before installing a cleanup trap, so it never removes preexisting resources.

Both `npm install` and `npm ci` use fresh caches, with scripts and audit
disabled. The script asserts all pinned root versions in both installations,
checks migrated registry URLs, and proves that `npm ci` did not alter the
official lockfile. It intentionally does not use npm's `--offline` option.
Request paths, resolved root versions, client versions, archive counts, byte
totals, and elapsed time remain in the sample directory. Docker must be able to
pull the two named official images when they are absent locally.

## Interpreting coverage

The sample saves official catalog revisions in `catalog.json` and the first
packument for each package in `snapshot/<package>/index.json`. If the revision
is absent or differs, it captures one `GET ?write=true` response in
`revalidated.json` and downloads archives for the verified document.

The sync code replays these responses against the official revisions. The
sample fails if any package remains pending, the catalog changes during the
run or the published files differ from the captured content. The TLS client
uses this verified `publish/` tree. See `official_catalog_revalidated` in
`report.json` for the packages that required a second read.
