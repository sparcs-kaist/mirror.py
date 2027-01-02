# Downstream mirroring over SSH

Use a push when the downstream should pull through its own sync method.
Use ZFS replication when both peers run Mirror.py and have dedicated ZFS
filesystems. Test ZFS routes on disposable datasets before deployment.

## Deploy the sender

Install the updated worker and master. Drain existing jobs before replacing
a worker that lacks the `execute_pipeline` and `pipeline_results` capabilities.
Existing single-command syncs continue to work with the older worker.
Subsequent master restarts can recover jobs and unacknowledged results from
the running worker. A worker restart loses its in-memory results.

Place `downstreams.json` beside `config.json`. Run `mirror config reload` to
read changes. A missing file disables new deliveries. On malformed input the
master logs the error and suspends delivery without stopping upstream syncs.

```json
{
  "pull.example.org": {
    "user": "mirror",
    "identity_file": "/etc/mirror/keys/pull",
    "packages": {"debian": {}}
  },
  "replica.example.org": {
    "protocol": "mirrorpy",
    "user": "mirror",
    "port": 22,
    "identity_file": "/etc/mirror/keys/replica",
    "packages": {
      "debian": {"method": "zfs-ftpsync"},
      "rocky-linux": {"method": "zfs"},
      "ubuntu": {"method": "push"}
    }
  }
}
```

Provision the server key in the sending account's known hosts and make
the private identity file readable only by the intended account. SSH uses
noninteractive public-key authentication and strict host verification.
Ensure the configured UID/GID can run the required commands. Give each
ZFS source package a dedicated mounted dataset at its exact destination.
Delegate only the ZFS operations needed for snapshot management and sending.

| Protocol | Method | Behavior |
| --- | --- | --- |
| `standard` (default) | `push` (default) | Send `sync:archive:debian sync:all` for the Debian example. |
| `mirrorpy` | `push` | Ask the remote master to run the authorized local package. |
| `mirrorpy` | `zfs` | Replicate one archive snapshot and publish a read-only view. |
| `mirrorpy` | `zfs-ftpsync` | Also exchange the full trace tree and build a local ftpsync trace before publication. |

Use one trigger mechanism per destination. Avoid routing a target through
both ftpsync HUB and Mirror.py. Push acceptance does not mean the remote
pull finished. A push-triggered local sync does not send another push.
Keep the topology acyclic. A successful FFTS no-op creates no new generation.
A new ZFS subscription can bootstrap from an existing completed mirror.

## Authorize a receiver

For a single standard package, bind a dedicated SSH key to the existing
`mirror push debian` forced command. A shared standard key needs a dispatcher
that validates and routes archive names.

For a Mirror.py peer, use a dedicated key per upstream and a fixed command.
Replace the public key placeholder and executable path for the installation.

```text
restrict,command="/usr/bin/mirror receive origin --config /etc/mirror/config.json" ssh-ed25519 <public-key>
```

Define the receiving account's allowlist in `upstreams.json` beside that
configuration. Each receiving package and dataset has a single owner.
The receiving end chooses the dataset and publication paths locally.

```json
{
  "origin": {
    "packages": {
      "ubuntu": {"method": "push"},
      "rocky-linux": {
        "method": "zfs",
        "dataset": "tank/incoming/rocky-linux",
        "staging_root": "/srv/staging/rocky-linux",
        "publication_root": "/srv/views/rocky-linux"
      },
      "debian": {
        "method": "zfs-ftpsync",
        "dataset": "tank/incoming/debian",
        "trace_dataset": "tank/traces/debian",
        "staging_root": "/srv/staging/debian",
        "publication_root": "/srv/views/debian",
        "trace_identity": {
          "mirror_name": "replica.example.org",
          "hostname": "replica.example.org",
          "upstream": "origin.example.org"
        }
      }
    }
  }
}
```

- A push requires a running local master and an enabled package.
- For ZFS, create the parent dataset and leave the initial target absent.
  Keep the package absent or disabled in the receiver's main configuration.
  Stop any existing local writer before switching ownership. To relay a
  received generation, define a disabled local package of the same ID and
  add its subscriptions to the receiver's `downstreams.json`.
- Use a trusted receiving account. It must be able to run ZFS receive,
  inspect and mount snapshots read-only, retire managed generations and
  write receiver state beside the stat file. The forced command owns the
  incoming SSH stream. Never grant an upstream an unrestricted shell.
- Provision separate private staging and publication directories per
  package. For Debian, mount a separate trace dataset before the first
  transfer. Keep the archive's `project/trace` directory present.
- Serve only `<publication_root>/current/root`. Allow the service account
  to traverse the staging and trace paths and follow the generated symlinks.
  Inspect server-specific symlink and chroot restrictions before enabling
  public access. A generation switch replaces the `current` symlink.

## Recovery and retention

A full transfer pins the source while local syncs continue. If a newer
generation exists when the first receive finishes, the sender selects one
catch-up target before the first publication. Later updates use a common
snapshot or GUID bookmark. The receiver needs its actual base snapshot.

On an unsuccessful pipeline the master checks the receiver over SSH.
A matching saved receive resumes with `zfs send -t`. After a complete
receive, pending trace or publication work can continue without repeating
the stream. Divergent history requires operator review. The service does
not force rollback or discard a partial receive automatically.

Set `settings.zfs_snapshot_keep` in each host's `config.json` to a positive
integer. The default is 3. Protected generations can exceed that count.
Each peer retains its last confirmed bookmark reference without expiry.
A shared bookmark becomes eligible for removal only after the final
subscription and active job release it.

Check the master log and private `status.statusinfo.delivery` under each
package in `stat.json` for attempts, exit codes and confirmed generations.
Receiver progress lives in `downstream-receives.json` beside the stat file.
Remove a subscription first and let its jobs drain before deleting a package
or reassigning its storage. If removal interrupts an unconfirmed ZFS stream,
its source holds and transfer ID remain reserved. Restore the original
subscription to resume it and wait for publication before removing it again.
Avoid manually changing managed snapshots or holds while replication is active.
