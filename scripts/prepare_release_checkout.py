#!/usr/bin/env python3
"""Create a clean tagged checkout without resetting/stashing a shared worktree."""
from __future__ import annotations
import argparse
from pathlib import Path
import subprocess



def prepare_checkout(repo: Path, destination: Path, tag: str) -> None:
    if destination.exists():
        raise FileExistsError(destination)
    remote = subprocess.check_output(["git", "-C", str(repo), "remote", "get-url", "origin"],
                                     text=True).strip()
    subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", str(repo), str(destination)],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(destination), "checkout", "--detach", tag],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(destination), "remote", "set-url", "origin", remote], check=True)
    from forex_ai.versioning import assert_release_tag
    if assert_release_tag(destination) != tag:
        raise ValueError("Requested tag is not the current annotated release")
    # Product checkouts contain only published source, never internal evidence.
    status = subprocess.check_output(["git", "-C", str(destination), "status", "--porcelain"], text=True)
    if status.strip():
        raise RuntimeError("Prepared checkout is not clean")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--tag", required=True)

    args = parser.parse_args()
    prepare_checkout(args.repo, args.destination, args.tag)
    print("Clean tagged checkout prepared; build UI and run deploy_local.sh check before deployment")


if __name__ == "__main__":
    main()
