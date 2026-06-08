#!/usr/bin/env python3
# flip the mirror's `current` symlink to a different snapshot.
# no args = list available snapshots. with a snapshot name (or --latest) =
# switch current to it. the switch is a symlink rename so its instantaneous -
# nginx clients never see an inconsistent view.

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

LOG = logging.getLogger("rollback")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="switch the mirrors current symlink to a snapshot",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "snapshot",
        nargs="?",
        help="snapshot to switch to. omit to just list snapshots.",
    )
    p.add_argument(
        "--root",
        default=os.environ.get("MIRROR_ROOT", "/srv/ubuntu-mirror"),
        help="mirror root (env: MIRROR_ROOT)",
    )
    p.add_argument(
        "--latest",
        action="store_true",
        help="switch to the most recent snapshot",
    )
    p.add_argument("-y", "--yes", action="store_true", help="skip the y/n prompt")
    args = p.parse_args(argv)
    # keep output minimal - this is interactive enough already
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return args


def list_snapshots(snapshots_dir: Path, current_target: Path | None) -> int:
    # show all snapshots, mark the current one with a *
    if not snapshots_dir.exists():
        LOG.error("no snapshots directory at %s", snapshots_dir)
        return 1
    snaps = sorted(p for p in snapshots_dir.iterdir() if p.is_dir())
    if not snaps:
        LOG.info("(no snapshots yet)")
        return 0
    for snap in snaps:
        marker = "  *" if current_target and snap.resolve() == current_target else "   "
        print(f"{marker} {snap.name}")
    return 0


def switch_to(root: Path, snapshot: Path) -> None:
    # same trick as mirror.py: write to a temp symlink, then atomic rename.
    # this way `current` is never momentarily broken (which would 404 every
    # in-flight nginx request for the duration).
    current = root / "current"
    tmp = root / "current.tmp"
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(snapshot, tmp)
    os.replace(tmp, current)  # atomic rename on POSIX
    LOG.info("current -> %s", snapshot)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.root)
    snapshots = root / "snapshots"
    current = root / "current"
    current_target = current.resolve() if current.is_symlink() else None

    # no args = list mode
    if not args.snapshot and not args.latest:
        return list_snapshots(snapshots, current_target)

    # figure out which snapshot we're targeting
    if args.latest:
        candidates = sorted(p for p in snapshots.iterdir() if p.is_dir())
        if not candidates:
            LOG.error("no snapshots available")
            return 1
        target = candidates[-1]
    else:
        target = snapshots / args.snapshot
        if not target.is_dir():
            LOG.error("snapshot not found: %s", args.snapshot)
            return 1

    # nothing to do if we're already there
    if current_target and target.resolve() == current_target:
        LOG.info("already pointing at %s - nothing to do", target.name)
        return 0

    # confirm unless -y. dont want to fat-finger a rollback.
    if not args.yes:
        from_name = current_target.name if current_target else "none"
        prompt = f"switch current ({from_name}) -> {target.name}? [y/N] "
        if input(prompt).strip().lower() not in {"y", "yes"}:
            LOG.info("aborted")
            return 1

    switch_to(root, target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
