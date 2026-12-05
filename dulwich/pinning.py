# pinning.py -- persistent commit pinning
# Copyright (C) 2026 Dulwich contributors
#
# SPDX-License-Identifier: Apache-2.0 OR GPL-2.0-or-later
# Dulwich is dual-licensed under the Apache License, Version 2.0 and the GNU
# General Public License as published by the Free Software Foundation; version 2.0
# or (at your option) any later version. You can redistribute it and/or
# modify it under the terms of either of these two licenses. Unless required
# by applicable law or agreed to in writing, software distributed under the
# License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS
# OF ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
#
# You should have received a copy of the licenses; if not, see
# <http://www.gnu.org/licenses/> for a copy of the GNU General Public License
# and <http://www.apache.org/licenses/> for a copy of the Apache License
# Version 2.0.
#

"""Persistent commit pinning.

Pinning a commit protects it - and everything it references, directly or
indirectly - from garbage collection, without creating or modifying any
refs.  This is useful when a branch has been deleted but its commits must
be preserved, e.g. for a forensic investigation.

Pins are stored as files in the ``pinned-commits`` directory inside the
repository's common control directory (``$GIT_DIR/pinned-commits/<label>``),
each file containing the 40 character lowercase hex object id of the pinned
commit.  Because pins live outside the refs hierarchy they do not show up
in ``Repo.get_refs()``, and they survive the repository being closed and
reopened.

Repositories with submodules, shallow history or alternate object stores
are not supported.
"""

import contextlib
import os
import re
import tempfile
import threading
from typing import TYPE_CHECKING, Optional, Union

from .objects import S_IFGITLINK, Commit, Tree

if TYPE_CHECKING:
    from .object_store import BaseObjectStore

__all__ = [
    "PINNED_COMMITS_DIR",
    "compute_commit_closure",
    "controldir_for_object_store",
    "create_pin",
    "gc_lock_for_controldir",
    "gc_lock_for_object_store",
    "pinned_commits_dir",
    "read_pin",
    "read_pinned_commits",
    "remove_pin",
    "validate_pin_label",
    "validate_pin_oid",
]

#: Name of the directory inside the git control directory that holds the pins.
PINNED_COMMITS_DIR = "pinned-commits"

_LABEL_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_OID_RE = re.compile(rb"[0-9a-f]{40}\Z")


def validate_pin_label(label: str) -> None:
    """Validate a pin label.

    Raises:
      ValueError: If the label is not a string matching ``[A-Za-z0-9_-]{1,64}``.
    """
    if not isinstance(label, str) or _LABEL_RE.fullmatch(label) is None:
        raise ValueError(
            "invalid pin label {!r}: must be a string of 1-64 characters "
            "from [A-Za-z0-9_-]".format(label)
        )


def validate_pin_oid(oid: bytes) -> None:
    """Validate the object id of a pinned commit.

    Raises:
      ValueError: If the oid is not 40 lowercase hex characters as bytes.
    """
    if not isinstance(oid, bytes) or _OID_RE.fullmatch(oid) is None:
        raise ValueError(
            "invalid object id {!r}: must be 40 lowercase hex characters "
            "as bytes".format(oid)
        )


def pinned_commits_dir(controldir: str) -> str:
    """Return the directory that stores pinned commits for a control dir."""
    return os.path.join(controldir, PINNED_COMMITS_DIR)


def controldir_for_object_store(
    object_store: "BaseObjectStore",
) -> Optional[str]:
    """Derive the control directory from a disk based object store.

    Returns:
      The control directory path, or None for stores that are not backed
      by a repository control directory (e.g. MemoryObjectStore).
    """
    path = getattr(object_store, "path", None)
    if path is None:
        return None
    return os.path.dirname(os.path.normpath(os.fsdecode(os.fspath(path))))


# Reentrant locks keyed by control directory, serializing garbage
# collection against pin registration/removal within this process.  Pin
# operations hold the lock briefly; garbage collection holds it for its
# whole run, so a pin that registers while a cleanup is in progress is
# either fully visible to that cleanup or validated against the object
# store state the cleanup leaves behind.
_gc_locks: dict[str, "threading.RLock"] = {}
_gc_locks_guard = threading.Lock()


def gc_lock_for_controldir(controldir: str) -> "threading.RLock":
    """Return the reentrant lock serializing GC and pin changes for a repo."""
    key = os.path.realpath(controldir)
    with _gc_locks_guard:
        try:
            return _gc_locks[key]
        except KeyError:
            lock = threading.RLock()
            _gc_locks[key] = lock
            return lock


def gc_lock_for_object_store(
    object_store: "BaseObjectStore",
) -> Union["threading.RLock", "contextlib.nullcontext"]:
    """Return the GC/pin lock for an object store.

    For object stores that are not backed by a repository control
    directory (and therefore cannot hold pins) a no-op context manager
    is returned.
    """
    controldir = controldir_for_object_store(object_store)
    if controldir is None:
        return contextlib.nullcontext()
    return gc_lock_for_controldir(controldir)


def read_pin(controldir: str, label: str) -> Optional[bytes]:
    """Return the raw contents of a single pin file.

    Returns:
      The pin file contents (stripped), or None if the label is not
      registered.
    """
    try:
        with open(os.path.join(pinned_commits_dir(controldir), label), "rb") as f:
            return f.read().strip()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None


def read_pinned_commits(controldir: str) -> dict[str, bytes]:
    """Read the currently registered pins.

    Returns:
      A new dict mapping each pin label (str) to the pinned commit object
      id (40 lowercase hex bytes).  Entries that cannot be read or are
      malformed are skipped.
    """
    pins: dict[str, bytes] = {}
    try:
        labels = os.listdir(pinned_commits_dir(controldir))
    except (FileNotFoundError, NotADirectoryError):
        return pins
    for label in labels:
        if _LABEL_RE.fullmatch(label) is None:
            continue
        oid = read_pin(controldir, label)
        if oid is not None and _OID_RE.fullmatch(oid) is not None:
            pins[label] = oid
    return pins


def create_pin(controldir: str, label: str, oid: bytes) -> None:
    """Atomically register a pin.

    The pin file is written to a temporary name and hard linked into
    place, so a partially written pin is never visible and an existing
    registration is never clobbered.

    Raises:
      FileExistsError: If the label is already registered.
    """
    dirpath = pinned_commits_dir(controldir)
    os.makedirs(dirpath, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dirpath, prefix=".pin-tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(oid)
        os.link(tmp_path, os.path.join(dirpath, label))
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def remove_pin(controldir: str, label: str) -> bool:
    """Remove a pin.

    Returns:
      True if a pin was registered and has been removed, False otherwise.
    """
    try:
        os.unlink(os.path.join(pinned_commits_dir(controldir), label))
    except FileNotFoundError:
        return False
    return True


def compute_commit_closure(
    object_store: "BaseObjectStore", commit_id: bytes
) -> set[bytes]:
    """Compute every object id that must be preserved for a commit.

    This covers the commit itself, all of its ancestor commits and every
    tree, subtree and blob referenced by those commits.

    Args:
      object_store: Store to read objects from.
      commit_id: Object id of the commit (40 lowercase hex bytes).
    Returns:
      Set of object ids (hex bytes), including ``commit_id`` itself.
    Raises:
      KeyError: If an object that needs to be preserved is missing from
        the object store.
      ValueError: If ``commit_id`` or one of its ancestors is not a
        commit.
    """
    seen: set[bytes] = set()
    pending_commits = [commit_id]
    pending_trees: list[bytes] = []
    while pending_commits:
        sha = pending_commits.pop()
        if sha in seen:
            continue
        obj = object_store[sha]  # KeyError propagates
        if not isinstance(obj, Commit):
            raise ValueError(
                "object {} is a {}, not a commit".format(
                    sha.decode("ascii"), obj.type_name.decode("ascii")
                )
            )
        seen.add(sha)
        pending_commits.extend(obj.parents)
        pending_trees.append(obj.tree)
    while pending_trees:
        sha = pending_trees.pop()
        if sha in seen:
            continue
        obj = object_store[sha]  # KeyError propagates
        seen.add(sha)
        if isinstance(obj, Tree):
            for entry in obj.items():
                if entry.mode == S_IFGITLINK:
                    # Submodule pointer; no local object to preserve.
                    continue
                if entry.sha not in seen:
                    pending_trees.append(entry.sha)
    return seen
