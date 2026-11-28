#!/usr/bin/env python3
"""Print the production MCP tool count declared for the checked-out revision.

``.github/ci-cd-config.yaml`` (``expected_tools``) is the single declaration
of the production catalog size. Release and CI workflows read it from the
selected revision and compare a built image against it, instead of copying a
literal into each workflow where it drifts from the declaration. The value
never comes from the image under test: the image reports its own catalog and
this declaration is the independent expectation it is compared with.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

DECLARATION = ".github/ci-cd-config.yaml"
_ENTRY = re.compile(r"^expected_tools:\s*(\d+)\s*(?:#.*)?$", re.MULTILINE)


def declared_tool_count(root: Path) -> int:
    """Return the declared production tool count of the revision rooted at ``root``.

    Args:
        root: Repository root of the selected revision.

    Returns:
        The declared production tool count.

    Raises:
        ValueError: The declaration is missing, malformed, or not positive.
    """
    path = root / DECLARATION
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{DECLARATION} must declare expected_tools: {exc}") from exc
    match = _ENTRY.search(text)
    if match is None:
        raise ValueError(f"{DECLARATION} must declare expected_tools as a positive integer")
    count = int(match.group(1))
    if count <= 0:
        raise ValueError(f"{DECLARATION} declares a non-positive expected_tools: {count}")
    return count


def main() -> None:
    """Print the declaration for the requested revision root."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        type=Path,
        # Default to the revision that ships this script, never to the caller's
        # working directory: CI reads the declaration from outside the checkout.
        default=Path(__file__).resolve().parents[1],
        help="Repository root of the selected revision (default: the revision of this script)",
    )
    args = parser.parse_args()
    try:
        count = declared_tool_count(args.root)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(count)


if __name__ == "__main__":
    main()
