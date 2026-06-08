# ubuntu-mirror-snapshots

A versioned mirror of an Ubuntu APT repository with **point-in-time rollback**.
Each sync produces a timestamped snapshot that shares storage with the previous
one via hardlinks, so retention is cheap and a rollback is a single symlink
flip. No re-download, no downtime.

Runs as `mirror.py` + nginx + a systemd timer on a single host. Provisionable
from scratch with the included Ansible playbook.

## Why

Public Ubuntu mirrors occasionally ship broken metadata or temporarily missing
packages. When that happens, fleets that update from those mirrors fail to
install or upgrade anything until the upstream is healed, typically several
hours.

Running your own mirror gets you most of the way there, but the same problem
shifts one layer down: as soon as you sync the broken state, your local clients
break too.

This project keeps the last N days of mirror state on disk and gives you a
one-command rollback to any of those snapshots:

```
$ rollback.py
    20260106-000000
    20260106-060000
  * 20260106-120000      <- current
    20260106-180000
$ rollback.py 20260106-060000 -y
current -> /srv/ubuntu-mirror/snapshots/20260106-060000
```

The next `apt update` on any client sees the older, working state. When
upstream recovers, the next scheduled run pulls the fix and current moves
forward again.

## How it works

```
/srv/ubuntu-mirror/
├── current  ──┐                  (symlink, atomically flipped)
├── base/      │                  (latest mirror, hardlink farm)
└── snapshots/ │
    ├── 20260106-000000/  ◄──┐
    ├── 20260106-060000/     │
    ├── 20260106-120000/  ◄──┘   <- current points here
    └── 20260106-180000/     │
                             └── new snapshot:
                                 cp -al previous → snapshot,
                                 then rsync mutates in place
```

Each run does roughly this:

1. **Seed** a new `snapshots/<timestamp>/` directory from the previous one
   using `cp -al` recursive hardlinks. The new directory looks identical
   to the old one but adds only a handful of inodes, not gigabytes of data.
2. **Sync** the `dists/<release>/` tree with `rsync --delete`. Indices and
   `Release` files are small and change every run.
3. **Read** the new `Packages.gz` files to learn which `pool/` paths the
   current indices actually reference, then `rsync --files-from` only those.
   Files that haven't changed upstream are hardlinks shared with the previous
   snapshot, rsync doesn't even touch them. Files that *did* change get
   un-shared automatically: rsync writes a new inode and the previous
   snapshot keeps the old one.
4. **Prune** `pool/` entries in the new snapshot that the new indices no
   longer reference, so deleted packages don't leak between snapshots.
5. **Refresh** `base/` to a fresh hardlink copy of the new snapshot,
   a stable name external tools can target.
6. **Flip** `current` to the new snapshot via `symlink + rename`. The
   rename is atomic on POSIX, so clients fetching from nginx never see
   a half-built tree.
7. **Prune** snapshots older than `MIRROR_KEEP_DAYS` (default: 3),
   skipping whichever one `current` happens to point at.

The whole pipeline is protected by an `O_EXCL` lockfile so two timer ticks
or a manual run can't collide.

### Cost of a snapshot

A "no upstream changes" sync writes essentially nothing to disk, the new
snapshot is a thin layer of hardlinks pointing back at the previous one.
A typical sync of `noble-backports` (amd64) on a populated mirror costs
a few seconds of CPU and tens of MB of new data, plus whatever packages
upstream actually changed.

## Repository layout

```
.
├── src/
│   ├── mirror.py             # the sync engine
│   └── rollback.py           # the symlink-flipper
├── config/
│   └── mirror.env.example    # env vars consumed by both scripts
└── deploy/
    └── native/
        ├── nginx.conf
        ├── systemd/          # service + timer
        └── ansible/          # one-shot host provisioning
```

## Quick start — native (single host)

Tested on Ubuntu 24.04. Adjust paths if you customise `MIRROR_ROOT`.

```bash
sudo apt update
sudo apt install -y python3 rsync nginx

# Drop the scripts somewhere on $PATH
sudo install -m 0755 src/mirror.py   /usr/local/bin/mirror.py
sudo install -m 0755 src/rollback.py /usr/local/bin/rollback.py

# Configure (any subset of these can stay at defaults — see --help)
sudo install -m 0644 config/mirror.env.example /etc/ubuntu-mirror.env
sudo "$EDITOR" /etc/ubuntu-mirror.env

# Wire up nginx
sudo cp deploy/native/nginx.conf /etc/nginx/sites-available/ubuntu-mirror
sudo ln -sf /etc/nginx/sites-available/ubuntu-mirror /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

# Run the first sync by hand so you can see what it does
sudo --preserve-env=MIRROR_RELEASE,MIRROR_ARCH \
     env $(grep -v '^#' /etc/ubuntu-mirror.env | xargs) \
     mirror.py -v

# Enable the timer
sudo cp deploy/native/systemd/ubuntu-mirror.service /etc/systemd/system/
sudo cp deploy/native/systemd/ubuntu-mirror.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ubuntu-mirror.timer
```

Point a client at it:

```bash
echo "deb http://<mirror-host>/ noble-backports main restricted universe multiverse" \
  | sudo tee /etc/apt/sources.list.d/local-mirror.list
sudo apt update
```

### Or with Ansible

```bash
cd deploy/native/ansible
cp inventory.example.ini inventory.ini && $EDITOR inventory.ini
ansible-playbook -i inventory.ini playbook.yml -vvv
```

The playbook is idempotent — re-running it is safe and won't re-trigger a sync.

A real `-vvv` run against a fresh Ubuntu 24.04 VM is checked in at
[`docs/ansible-run.log`](docs/ansible-run.log). The follow-up run showing
`changed=0` (idempotency proof) is at
[`docs/ansible-run-idempotent.log`](docs/ansible-run-idempotent.log).

## Configuration

Both scripts read CLI flags first, then environment variables, then defaults.

| Variable            | CLI flag         | Default                                  | Notes                              |
| ------------------- | ---------------- | ---------------------------------------- | ---------------------------------- |
| `MIRROR_ROOT`       | `--root`         | `/srv/ubuntu-mirror`                     | Top-level mirror directory         |
| `MIRROR_UPSTREAM`   | `--upstream`     | `rsync://archive.ubuntu.com/ubuntu`      | Use `ports.ubuntu.com` for arm/etc. |
| `MIRROR_RELEASE`    | `--release`      | `noble-backports`                        | Any suite name (`noble`, `jammy`…) |
| `MIRROR_ARCH`       | `--arch`         | `amd64`                                  | `arm64`, `riscv64`, …              |
| `MIRROR_KEEP_DAYS`  | `--keep-days`    | `3`                                      | `current` is never pruned          |

## Rollback

```bash
# List snapshots; the current one is marked with *
sudo rollback.py

# Switch (asks for confirmation)
sudo rollback.py 20260106-060000

# Skip the prompt
sudo rollback.py 20260106-060000 -y

# Or jump to the most recent one
sudo rollback.py --latest -y
```

Rolling back doesn't delete the previously-current snapshot, it just stops
being the symlink target. The next scheduled `mirror.py` run will treat
whatever `current` points at as the seed for its next snapshot, so rollback
followed by sync produces a new snapshot diffed from the rollback target,
not from the original head.

## Limitations & non-goals

- **Filesystem must support hardlinks across `snapshots/` and `base/`.**
  All paths live under `MIRROR_ROOT` to make this hold by construction;
  if you bind-mount different filesystems below `MIRROR_ROOT`, `cp -al`
  will fall over.
- **Single suite per deployment.** Mirroring multiple suites means running
  multiple instances with separate roots, or extending `mirror.py` to loop
  over a list of suites. Kept out of scope intentionally, it would
  complicate the snapshot model.
- **Only binary packages are pulled.** Source packages aren't referenced by
  `Packages.gz` and aren't mirrored. Adding them is a matter of also
  parsing `Sources.gz` and merging the path lists.
- **No GPG verification.** The mirror is a byte-for-byte copy and clients
  verify signatures themselves against the `Release` file. If your threat
  model includes a malicious operator of the mirror host, this is not the
  tool for you.

## Development

```bash
# Run the scripts against a scratch directory without touching /srv
python3 src/mirror.py --root /tmp/mirror-test --release noble-backports --dry-run -v
python3 src/rollback.py --root /tmp/mirror-test
```

The Python code is single-file by design (no dependencies beyond the standard
library) so deploying it amounts to copying a file.

## Security

CI runs three security checks on every push:

- **CodeQL** scans the Python for typical bugs and security issues
- **gitleaks** looks for accidentally committed secrets/keys
- **Dependabot** opens PRs when a GitHub Action dependency gets a security fix

Findings land in the repo's Security tab.

## License

MIT — see [LICENSE](LICENSE).
