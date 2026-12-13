"""Fail CI when an enabled, pin-managed ingest source lacks an out-of-band pin.

The lockfile (``sources.lock.yaml``) is the trust root for upstream artifacts:
a mutable branch/tag or a same-origin checksum manifest cannot authenticate a
release. This check ensures every enabled source that the immutable-revision /
pinned-digest fetchers consume declares either a commit pin, a digest, or a
``pin_source`` that resolves to one.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MCP_ROOT = Path(__file__).resolve().parent.parent
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from nyaya.ingest.lockfile import (  # noqa: E402
    DEFAULT_LOCKFILE_PATH,
    Lockfile,
    load_and_validate_lockfile,
)

# Sources fetched by the immutable-revision / pinned-digest code paths
# (Vaquill release packs and HuggingFace/GitHub research packs).
PIN_MANAGED_SOURCE_IDS: tuple[str, ...] = (
    "vaquill_open_india_law",
    "vaquill_central_legislation",
    "vaquill_state_legislation",
    "vaquill_regulators",
    "vaquill_tribunals",
    "overthelex_decisions",
    "ildc",
    "opennyai_legal_nlp",
    "india_public_courts",
)

_HEX = set("0123456789abcdefABCDEF")


def _looks_like_digest(value: str) -> bool:
    text = value.strip()
    return len(text) == 64 and all(ch in _HEX for ch in text)


def check_pins(lock: Lockfile) -> list[str]:
    """Return a list of human-readable pin problems (empty means OK)."""
    by_id = {src.id: src for src in lock.sources}
    problems: list[str] = []
    for source_id in PIN_MANAGED_SOURCE_IDS:
        src = by_id.get(source_id)
        if src is None:
            problems.append(f"{source_id}: missing from sources.lock.yaml")
            continue
        if not src.enabled:
            continue
        if not lock.is_pinned(source_id):
            problems.append(
                f"{source_id}: enabled but has no sha256/revision/dataset_revisions "
                "pin (or a resolving pin_source)"
            )
            continue
        if src.revision and src.revision.strip().lower() in {"main", "master", "head"}:
            problems.append(
                f"{source_id}: revision {src.revision!r} is a mutable branch, not a commit"
            )
        for name, digest in src.file_sha256.items():
            if digest and not _looks_like_digest(digest):
                problems.append(
                    f"{source_id}: file_sha256[{name!r}] is not a 64-char hex digest"
                )
        for name, revision in src.dataset_revisions.items():
            if not revision or revision.strip().lower() in {"main", "master", "head"}:
                problems.append(
                    f"{source_id}: dataset_revisions[{name!r}] is not an immutable commit"
                )
    return problems


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify every enabled pin-managed ingest source has an out-of-band pin.",
    )
    parser.add_argument(
        "--lockfile",
        type=Path,
        default=DEFAULT_LOCKFILE_PATH,
        help=f"Path to sources.lock.yaml (default: {DEFAULT_LOCKFILE_PATH}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    lock = load_and_validate_lockfile(args.lockfile)
    problems = check_pins(lock)
    if problems:
        print("Source pin verification failed:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(
        f"All {len(PIN_MANAGED_SOURCE_IDS)} pin-managed ingest sources are pinned."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
