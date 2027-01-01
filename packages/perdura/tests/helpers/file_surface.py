"""Shared helper for preserving the interpreter file-call surface in tests.

`install_patches` replaces the stdlib file entrypoints in place, capturing the
current callable as the real one to delegate to. A test that installs patches
and does not put the surface back therefore leaves a wrapper installed, and the
next install wraps that wrapper: the outer check passes against its own
workdir, the inner one refuses the same path against the previous test's. The
failure surfaces in whichever test runs later, which is why it reads as an
ordering flake rather than as the leak it is.

This lives here, once, because three test modules previously carried
byte-identical private copies of it and only the one whose own change added
`os.truncate` interception updated its copy. A single authority is what makes
the next patched entrypoint a one-line change rather than three that can drift.
"""

from __future__ import annotations

import _io
import builtins
import io
import os
import shutil


def snapshot_file_surface():
    # Deliberately a positional tuple, not `dict[str, object]`: a dict's value
    # type must unify across all entries, which would widen every callable
    # here to `object` and lose its real stdlib signature. A tuple keeps each
    # position's own precise inferred type end to end, so `ty` can verify the
    # restore below actually puts back a same-typed callable. Do not add an
    # explicit return annotation -- that would reintroduce the widening this
    # avoids. Positions line up 1:1 with the unpacking in
    # `restore_file_surface`.
    return (
        builtins.open,
        io.open,
        io.FileIO,
        io.open_code,
        os.open,
        os.unlink,
        os.remove,
        os.rename,
        os.replace,
        os.rmdir,
        shutil.rmtree,
        os.write,
        os.close,
        os.stat,
        os.truncate,
        os.read,
        os.lseek,
        os.fstat,
        os.ftruncate,
        os.lstat,
        os.listdir,
        os.scandir,
        os.mkdir,
        os.chmod,
        os.utime,
        os.readlink,
        os.symlink,
        getattr(os, "chflags", None),
        os.path.realpath,
        os.fchmod,
        os.link,
        os.mkfifo,
        _io.open,
        _io.FileIO,
        _io.open_code,
    )


def restore_file_surface(originals) -> None:
    (
        real_open,
        real_io_open,
        real_io_fileio,
        real_io_open_code,
        real_os_open,
        real_unlink,
        real_remove,
        real_rename,
        real_replace,
        real_rmdir,
        real_rmtree,
        real_write,
        real_close,
        real_stat,
        real_truncate,
        real_read,
        real_lseek,
        real_fstat,
        real_ftruncate,
        real_lstat,
        real_listdir,
        real_scandir,
        real_mkdir,
        real_chmod,
        real_utime,
        real_readlink,
        real_symlink,
        real_chflags,
        real_realpath,
        real_fchmod,
        real_link,
        real_mkfifo,
        real_c_open,
        real_c_fileio,
        real_c_open_code,
    ) = originals
    builtins.open = real_open
    io.open = real_io_open
    io.FileIO = real_io_fileio
    io.open_code = real_io_open_code
    os.open = real_os_open
    os.unlink = real_unlink
    os.remove = real_remove
    os.rename = real_rename
    os.replace = real_replace
    os.rmdir = real_rmdir
    shutil.rmtree = real_rmtree
    os.write = real_write
    os.close = real_close
    os.stat = real_stat
    os.truncate = real_truncate
    os.read = real_read
    os.lseek = real_lseek
    os.fstat = real_fstat
    os.ftruncate = real_ftruncate
    os.lstat = real_lstat
    os.listdir = real_listdir
    os.scandir = real_scandir
    os.mkdir = real_mkdir
    os.chmod = real_chmod
    os.utime = real_utime
    os.readlink = real_readlink
    os.symlink = real_symlink
    os.path.realpath = real_realpath
    os.fchmod = real_fchmod
    os.link = real_link
    os.mkfifo = real_mkfifo
    _io.open = real_c_open
    _io.FileIO = real_c_fileio
    _io.open_code = real_c_open_code
    if real_chflags is not None:
        os.__dict__["chflags"] = real_chflags
