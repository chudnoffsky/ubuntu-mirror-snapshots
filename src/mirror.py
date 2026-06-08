#!/usr/bin/env python3
# ubuntu apt mirror with versioned snapshots.
# each run makes a new snapshot under snapshots/ and flips the `current`
# symlink to it. snapshots share storage with the previous one via hardlinks
# (cp -al), so an unchanged sync only costs a few inodes plus whatever rsync
# actually downloaded.
# rollback.py flips `current` to a different snapshot without re-downloading.
# config via cli flags first, then env vars, then defaults. see --help.

from __future__ import annotations

import argparse
import gzip  # for reading Packages.gz indices
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

LOG = logging.getLogger("mirror")


@dataclass(frozen=True)
class Config:
    # all runtime config in one place. resolved once from cli/env in parse_args.
    root: Path
    upstream: str
    release: str
    arch: str
    keep_days: int
    dry_run: bool

    # helper paths under root so we dont repeat root / "snapshots" everywhere
    @property
    def snapshots(self) -> Path:
        return self.root / "snapshots"

    @property
    def current(self) -> Path:
        return self.root / "current"

    @property
    def base(self) -> Path:
        return self.root / "base"

    @property
    def lockfile(self) -> Path:
        return self.root / ".mirror.lock"


def parse_args(argv: list[str] | None = None) -> Config:
    # cli flags > env vars > defaults. argparse handles the first two layers,
    # os.environ.get(..., default) handles the rest.
    p = argparse.ArgumentParser(
        description="sync an ubuntu apt repo and snapshot it",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.environ.get("MIRROR_ROOT", "/srv/ubuntu-mirror"),
        help="where the mirror lives (env: MIRROR_ROOT)",
    )
    p.add_argument(
        "--upstream",
        default=os.environ.get("MIRROR_UPSTREAM", "rsync://archive.ubuntu.com/ubuntu"),
        help="upstream rsync url (env: MIRROR_UPSTREAM)",
    )
    p.add_argument(
        "--release",
        default=os.environ.get("MIRROR_RELEASE", "noble-backports"),
        help="suite to mirror, like noble or noble-backports (env: MIRROR_RELEASE)",
    )
    p.add_argument(
        "--arch",
        default=os.environ.get("MIRROR_ARCH", "amd64"),
        help="binary arch (env: MIRROR_ARCH)",
    )
    p.add_argument(
        "--keep-days",
        type=int,
        default=int(os.environ.get("MIRROR_KEEP_DAYS", "3")),
        help="how many days of snapshots to keep (env: MIRROR_KEEP_DAYS)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would happen, dont touch disk or network",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    return Config(
        root=Path(args.root),
        upstream=args.upstream,
        release=args.release,
        arch=args.arch,
        keep_days=args.keep_days,
        dry_run=args.dry_run,
    )


def run(cmd: list[str], *, dry_run: bool) -> None:
    # tiny wrapper around subprocess.run so dry-run + logging is uniform.
    # check=True so any non-zero exit blows up the whole script - we dont
    # want to silently continue with a half-broken snapshot.
    LOG.info("$ %s", " ".join(cmd))
    if dry_run:
        return
    subprocess.run(cmd, check=True)


@contextmanager
def acquire_lock(path: Path) -> Iterator[None]:
    # stop two runs from stepping on each other (cron tick fires while a
    # manual run is still going, etc). O_EXCL means "create file, fail if
    # it already exists" - atomic, no race.
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        LOG.error(
            "lockfile %s exists - another run is in progress "
            "(remove it manually if youre sure nothing else is running)",
            path,
        )
        sys.exit(2)
    try:
        # leave pid inside so if it does get stuck we know who to kill
        os.write(fd, f"{os.getpid()}\n".encode())
        os.close(fd)
        yield
    finally:
        # always clean up even if rsync blew up
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def prepare_snapshot(cfg: Config) -> Path:
    # make a new snapshot dir named with the current timestamp.
    # if there's already a `current`, hardlink-copy it as the seed - the new
    # snapshot starts as a free clone of the old one, then rsync mutates it.
    name = datetime.now().strftime("%Y%m%d-%H%M%S")
    snapshot = cfg.snapshots / name
    LOG.info("preparing snapshot %s", snapshot)
    if cfg.dry_run:
        return snapshot

    snapshot.mkdir(parents=True, exist_ok=False)
    if cfg.current.is_symlink():
        # cp -al = recursive hardlink copy. nearly free in time and space.
        # rsync below only burns real disk for files that actually changed.
        run(
            ["cp", "-al", f"{cfg.current.resolve()}/.", str(snapshot)],
            dry_run=False,
        )
    return snapshot


def sync_indices(cfg: Config, snapshot: Path) -> None:
    # sync the dists/<release>/ tree - this is the metadata: Release files,
    # InRelease, Packages.gz, by-hash dirs, etc. small but changes every run.
    # --delete so files removed upstream get removed locally too.
    target = snapshot / "dists" / cfg.release
    target.mkdir(parents=True, exist_ok=True)
    run(
        [
            "rsync",
            "-aH",
            "--delete",
            f"{cfg.upstream}/dists/{cfg.release}/",
            f"{target}/",
        ],
        dry_run=cfg.dry_run,
    )


def collect_pool_paths(cfg: Config, snapshot: Path) -> list[str]:
    # walk through all Packages.gz files for our arch and pull out the
    # Filename: lines. those are the relative paths under pool/ that we
    # actually need to mirror.
    pattern = f"*/binary-{cfg.arch}/Packages.gz"
    paths: set[str] = set()
    for pkg in (snapshot / "dists" / cfg.release).glob(pattern):
        LOG.debug("reading %s", pkg)
        with gzip.open(pkg, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("Filename: "):
                    rel = line.split("Filename: ", 1)[1].strip()
                    # sanity check - everything we want lives under pool/
                    if rel.startswith("pool/"):
                        paths.add(rel)
    LOG.info("indices reference %d pool files", len(paths))
    return sorted(paths)


def sync_pool(cfg: Config, snapshot: Path, pool_paths: list[str]) -> None:
    # rsync only the .debs that the new indices actually point at.
    # writing the list to a temp file and using --files-from is way faster
    # than calling rsync once per package (which would also rate-limit us).
    if not pool_paths:
        LOG.warning("no pool files referenced - check release/arch")
        return
    with tempfile.NamedTemporaryFile("w", delete=False) as f:
        files_from = f.name
        f.write("\n".join(pool_paths))
        f.write("\n")
    try:
        run(
            [
                "rsync",
                "-aH",
                f"--files-from={files_from}",
                f"{cfg.upstream}/",
                f"{snapshot}/",
            ],
            dry_run=cfg.dry_run,
        )
    finally:
        # always clean up the temp file
        os.unlink(files_from)


def prune_pool(cfg: Config, snapshot: Path, pool_paths: list[str]) -> None:
    # drop pool/ files that the new indices no longer reference. without
    # this, deleted/superseded packages would just accumulate forever
    # (the hardlink-copy from the previous snapshot brought them along).
    if cfg.dry_run:
        return
    pool_root = snapshot / "pool"
    if not pool_root.exists():
        return
    keep = {(snapshot / p).resolve() for p in pool_paths}
    removed = 0
    # reverse=True so we visit files before their parent dirs - lets us
    # rmdir empty dirs as we go without a second pass
    for path in sorted(pool_root.rglob("*"), reverse=True):
        if path.is_file() and path.resolve() not in keep:
            path.unlink()
            removed += 1
        elif path.is_dir():
            try:
                path.rmdir()  # only works if empty, which is what we want
            except OSError:
                pass
    if removed:
        LOG.info("pruned %d stale pool files", removed)


def refresh_base(cfg: Config, snapshot: Path) -> None:
    # base/ is a stable name pointing at the latest snapshot. handy for
    # tools that want a fixed path. rebuild it from the new snapshot via
    # hardlinks so it costs nothing.
    if cfg.dry_run:
        LOG.info("would refresh %s", cfg.base)
        return
    if cfg.base.is_symlink():
        cfg.base.unlink()
    elif cfg.base.exists():
        shutil.rmtree(cfg.base)
    run(["cp", "-al", str(snapshot), str(cfg.base)], dry_run=False)


def flip_current(cfg: Config, snapshot: Path) -> None:
    # point `current` at the new snapshot. doing symlink+rename means the
    # switch is atomic on POSIX - clients fetching from nginx never see
    # a half-built tree.
    if cfg.dry_run:
        LOG.info("would flip %s -> %s", cfg.current, snapshot)
        return
    tmp = cfg.root / "current.tmp"
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(snapshot, tmp)
    os.replace(tmp, cfg.current)  # this is the atomic part
    LOG.info("current -> %s", snapshot)


def prune_old_snapshots(cfg: Config) -> None:
    # delete snapshots older than keep_days. never touch the one `current`
    # points at, even if its ancient - that would break clients hard.
    cutoff = datetime.now() - timedelta(days=cfg.keep_days)
    current_target = cfg.current.resolve() if cfg.current.is_symlink() else None
    for snap in cfg.snapshots.iterdir():
        if not snap.is_dir():
            continue
        try:
            ts = datetime.strptime(snap.name, "%Y%m%d-%H%M%S")
        except ValueError:
            # not one of ours, skip
            continue
        if ts >= cutoff:
            continue
        if current_target and snap.resolve() == current_target:
            # never delete what current points at
            continue
        LOG.info("pruning old snapshot %s", snap.name)
        if not cfg.dry_run:
            shutil.rmtree(snap)


def main(argv: list[str] | None = None) -> int:
    cfg = parse_args(argv)
    # make sure root + snapshots exist before anything else
    cfg.root.mkdir(parents=True, exist_ok=True)
    cfg.snapshots.mkdir(parents=True, exist_ok=True)

    # everything below this is protected by the lockfile
    with acquire_lock(cfg.lockfile):
        snapshot = prepare_snapshot(cfg)
        sync_indices(cfg, snapshot)
        # dry-run skips the actual rsync, so the indices we'd read dont
        # exist - bail on pool collection to keep the dry-run useful
        pool_paths = collect_pool_paths(cfg, snapshot) if not cfg.dry_run else []
        sync_pool(cfg, snapshot, pool_paths)
        prune_pool(cfg, snapshot, pool_paths)
        refresh_base(cfg, snapshot)
        flip_current(cfg, snapshot)
        prune_old_snapshots(cfg)

    LOG.info("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
