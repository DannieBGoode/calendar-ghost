"""The sections of a guide in docs/, by the anchors links to them use."""

import re
from pathlib import Path


def github_anchor(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, punctuation dropped, spaces as hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def guide_anchors(guide: Path) -> set[str]:
    return {
        github_anchor(line.lstrip("#"))
        for line in guide.read_text().splitlines()
        if re.match(r"#{2,4} ", line)
    }
