"""
Writing the files the app can not do without: its settings and its configurations.
"""
import errno
import os
import shutil
import uuid

# Internal imports.
import config


def write_text(path: str | os.PathLike, content: str):
    """
    Create a file with the given content, or replace the existing one as a whole. The content is written into a
    temporary file next to it, which then takes its place. So a full disk or a loss of power leaves the old file as it
    is, rather than an empty one or half of the new one.

    A file which can be written but not replaced is written in place: a single file mounted into a container, or one in
    a directory the app may not write into.

    :param path: The path of the file. Its directory has to exist.
    :param content: The content.
    :raises OSError: If the file can not be written.
    :raises UnicodeEncodeError: If the content can not be encoded.
    """
    # What a link points to is replaced, not the link.
    path = os.path.realpath(path)
    try:
        _replace(path, content)
    except OSError as e:
        if e.errno not in (errno.EBUSY, errno.EXDEV, errno.EACCES, errno.EPERM):
            raise
        with open(path, "w", encoding=config.ENCODING) as file:
            file.write(content)


def _replace(path: str, content: str):
    """
    Write a temporary file and put it in the place of the given one, see `write_text`.

    :param path: The path of the file, which is no link.
    :param content: The content.
    """
    # Not named like a configuration file, so it is never listed as one.
    temporary = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temporary, "x", encoding=config.ENCODING) as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        _take_over_access(path, temporary)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass
        raise


def _take_over_access(path: str, temporary: str):
    """
    Give the temporary file the owner and the permissions of the file it replaces.

    :param path: The path of the file, which may not exist yet.
    :param temporary: The path of the temporary file.
    """
    try:
        existing = os.stat(path)
    except FileNotFoundError:
        return
    if hasattr(os, "chown"):
        try:
            os.chown(temporary, existing.st_uid, existing.st_gid)
        except PermissionError:
            # Only root may give a file away.
            pass
    shutil.copymode(path, temporary)
