"""Markdown archive: one file per day under ``<output_dir>/archive``."""

from __future__ import annotations

from pathlib import Path

from gazzetta.delivery.base import Digest, write_atomic
from gazzetta.delivery.render import render


class MarkdownDeliverer:
    """Write ``archive/YYYY-MM-DD.md``."""

    name = "markdown"

    def __init__(self, output_dir: Path) -> None:
        self._output_dir = output_dir

    def path_for(self, digest: Digest) -> Path:
        """File the digest is written to."""
        return self._output_dir / "archive" / f"{digest.day.isoformat()}.md"

    def deliver(self, digest: Digest) -> str:
        """Render and write the Markdown file."""
        path = self.path_for(digest)
        content = render(
            "digest.md.j2", locale=digest.locale, site_title=digest.title, day=digest.day, picks=list(digest.picks)
        )
        write_atomic(path, content)
        return str(path)
