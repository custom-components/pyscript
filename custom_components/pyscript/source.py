"""Source text and its origin, shared by the interpreter and the functions it defines."""

from dataclasses import dataclass, field
import os
from typing import Self


@dataclass(frozen=True)
class Source:
    """Code for the interpreter, named for Python's parser and compiler."""

    name: str
    text: str = field(repr=False)

    def location(self) -> str:
        """Return the location to display in a traceback."""
        return self.name


@dataclass(frozen=True)
class FileSource(Source):
    """A script or module, named by its path, with its modification time for reload checks."""

    mtime: float

    @classmethod
    def read(cls, filename: str) -> Self:
        """Read a script or module; blocking, so call it from the executor."""
        with open(filename, encoding="utf-8") as file:
            text = file.read()
        return cls(filename, text, os.path.getmtime(filename))
