"""Internal Python file I/O requests crossing the existing syscall boundary."""

from enum import StrEnum
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FileIOAction(StrEnum):
    OPEN = "open"
    PREPARE = "prepare"
    SNAPSHOT = "snapshot"
    READ = "read"
    WRITE = "write"
    SEEK = "seek"
    STAT = "stat"
    LSTAT = "lstat"
    READLINK = "readlink"
    SYMLINK = "symlink"
    SCANDIR = "scandir"
    TRUNCATE = "truncate"
    CLOSE = "close"
    UNLINK = "unlink"
    MKDIR = "mkdir"
    RMDIR = "rmdir"
    RENAME = "rename"
    CHMOD = "chmod"
    CHFLAGS = "chflags"
    UTIME = "utime"


class FileIORequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    action: FileIOAction
    path: str = Field(min_length=1)
    requested_path: str | None = None
    requested_destination: str | None = None
    descriptor: int | None = None
    flags: int = 0
    mode: int = 0o666
    count: int = Field(default=65536, ge=0, le=1_048_576)
    content: str = ""
    offset: int = 0
    whence: int = 0
    destination: str | None = None
    destination_descriptor: int | None = None
    times: tuple[float, float] | None = None
    ns: tuple[int, int] | None = None

    @field_validator("path", "destination")
    @classmethod
    def _absolute_path(cls, value: str | None) -> str | None:
        if value is not None and not PurePosixPath(value).is_absolute():
            raise ValueError("Host file I/O requires an absolute path")
        return value
