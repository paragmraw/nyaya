"""Export or drift-check Nyaya HTTP/REST JSON Schemas for frontend contract tests."""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path

MCP_ROOT = Path(__file__).resolve().parent.parent
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from nyaya.api_schemas import export_all_schemas  # noqa: E402

DEFAULT_TARGET = MCP_ROOT.parent / "web" / "tests" / "contracts" / "api-schemas.json"


def render_schemas_json() -> str:
    """Serialize ``export_all_schemas()`` deterministically with a trailing newline."""
    return json.dumps(export_all_schemas(), indent=2, sort_keys=True) + "\n"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export or verify Nyaya API JSON Schemas against web/tests/contracts/api-schemas.json.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--write",
        action="store_true",
        help="Write the generated JSON Schemas to the target file.",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify that the target file on disk matches the generated JSON Schemas.",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=DEFAULT_TARGET,
        help=f"Output contract file path (default: {DEFAULT_TARGET}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    target: Path = args.target
    rendered = render_schemas_json()

    if args.write:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
        print(f"Wrote API schemas to {target}")
        return 0

    if not target.is_file():
        print(
            f"ERROR: API schema contract file is missing: {target}\n"
            "Run `uv run python scripts/export_schemas.py --write` inside mcp/ to generate it.",
            file=sys.stderr,
        )
        return 1

    on_disk = target.read_text(encoding="utf-8")
    if on_disk != rendered:
        diff_lines = list(
            difflib.unified_diff(
                on_disk.splitlines(keepends=True),
                rendered.splitlines(keepends=True),
                fromfile=str(target),
                tofile="generated:export_all_schemas()",
                n=3,
            )
        )
        preview = "".join(diff_lines[:60])
        print(
            f"ERROR: API schema contract drift detected in {target}.\n"
            "Run `uv run python scripts/export_schemas.py --write` inside mcp/ to update it.\n"
            f"{preview}",
            file=sys.stderr,
        )
        return 1

    print(f"API schemas are up to date: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
