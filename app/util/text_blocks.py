"""Minimal Markdown fence state shared by instruction and handoff parsers."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Fence:
    marker: str = ""

    def consume(self, line: str) -> bool:
        """Return true for opening, enclosed and closing lines, including longer closers."""
        line = line.strip()
        if self.marker:
            if line.startswith(self.marker) and not line.rstrip(self.marker[0]):
                self.marker = ""
            return True
        if line.startswith(("`" * 3, "~" * 3)):
            self.marker = line[:len(line) - len(line.lstrip(line[0]))]
            return True
        return False
