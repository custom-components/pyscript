"""Source text and its origin, shared by the interpreter and the functions it defines."""

from dataclasses import dataclass, field
from functools import cached_property
from importlib.util import decode_source
import os
from typing import Self

type SourceInput = str | bytes | bytearray


@dataclass(frozen=True)
class Source:
    """Code for the interpreter, named for Python's parser and compiler."""

    name: str
    text: str | bytes = field(repr=False)

    @property
    def root(self) -> "Source":
        """Return the source this code comes from at the root: itself, unless it's a snippet."""
        return self

    def location(self) -> str:
        """Return the location to display in a traceback."""
        return self.name

    @cached_property
    def lines(self) -> tuple[str, ...]:
        """Split the text only when a traceback needs its lines."""
        if isinstance(self.text, bytes):
            try:
                text = decode_source(self.text)
            except (LookupError, SyntaxError, UnicodeError):
                # Keep malformed input readable without masking the parser's error.
                text = self.text.decode("utf-8", errors="replace")
        elif isinstance(self.text, str):
            text = self.text
        else:
            # eval() and exec() also take an AST, which has no lines to show
            return ()
        return tuple(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))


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


@dataclass(frozen=True)
class StringSource(Source):
    """A snippet derived from a file or notebook cell."""

    origin: Source = field(repr=False, kw_only=True)

    @property
    def root(self) -> Source:
        """Return the root source the snippet comes from."""
        return self.origin

    def location(self) -> str:
        """Identify the snippet and its origin."""
        return f"{self.origin.location()} [{self.name}]"

    @classmethod
    def from_code(cls, name: str, code: SourceInput, *, origin: Source) -> Self:
        """Snapshot mutable input and leave byte strings for Python to parse."""
        if isinstance(code, (bytes, bytearray)):
            code = memoryview(code).tobytes()
        elif isinstance(code, str):
            # a plain copy of the text
            code = str.__str__(code)
        return cls(name, code, origin=origin.root)
