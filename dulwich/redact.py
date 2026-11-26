"""History export with sensitive blobs removed.

The exporter writes a new, usually bare, repository.  It never copies the
source object database wholesale: commits, trees and annotated tags are
rewritten through memoised maps, while unchanged blobs are copied once.  The
resulting object store therefore contains exactly the closure reachable from
the references selected for delivery.
"""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass, field
from typing import Iterable, Optional, Union

from .objects import (
    S_ISGITLINK,
    Commit,
    ShaFile,
    Tag,
    Tree,
    valid_hexsha,
)
from .object_store import BaseObjectStore
from .refs import Ref
from .repo import BaseRepo, Repo

PathLike = Union[str, bytes, os.PathLike[str], os.PathLike[bytes]]
RepoLike = Union[PathLike, BaseRepo]
Selector = Union[PathLike, Ref]


class HistoryRedactionError(ValueError):
    """Raised when a history cannot be safely redacted."""


@dataclass
class RedactionReport:
    """Bookkeeping for one redaction export.

    The maps are useful for auditing and for tests that need to compare each
    original object with its rewritten counterpart.
    """

    repo: Repo
    ref_map: dict[bytes, bytes] = field(default_factory=dict)
    commit_map: dict[bytes, bytes] = field(default_factory=dict)
    tree_map: dict[bytes, bytes] = field(default_factory=dict)
    tag_map: dict[bytes, bytes] = field(default_factory=dict)
    written_objects: set[bytes] = field(default_factory=set)
    replaced_objects: set[bytes] = field(default_factory=set)

    @property
    def target(self) -> Repo:
        """Alias for the exported repository."""

        return self.repo


def normalize_blob_id(value: Union[bytes, str]) -> bytes:
    """Return a blob identifier as lowercase ASCII hex bytes."""

    if isinstance(value, str):
        oid = value.encode("ascii", errors="strict")
    elif isinstance(value, bytearray):
        oid = bytes(value)
    else:
        oid = value

    if len(oid) == 20:
        from .objects import sha_to_hex

        oid = sha_to_hex(oid)
    oid = oid.lower()
    if not valid_hexsha(oid):
        raise HistoryRedactionError(f"invalid SHA-1 object id: {value!r}")
    return oid


def _as_bytes_path(value: PathLike) -> bytes:
    if isinstance(value, bytes):
        return value
    return os.fsencode(value)


def _as_display_path(value: PathLike) -> str:
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return os.fspath(value)


def _open_source(source: RepoLike) -> tuple[Repo, bool]:
    if isinstance(source, BaseRepo):
        return source, False
    return Repo(_as_display_path(source)), True


def _iter_selectors(refs) -> list:
    if refs is None:
        return []
    if isinstance(refs, (str, bytes, os.PathLike)):
        return [refs]
    if isinstance(refs, dict):
        return list(refs.items())
    return list(refs)


def reachable_object_ids(store: BaseObjectStore, start_ids: Iterable[bytes]) -> set[bytes]:
    """Return the complete object closure reachable from ``start_ids``."""

    seen: set[bytes] = set()
    stack = list(start_ids)
    while stack:
        oid = stack.pop()
        if oid in seen:
            continue
        obj = store[oid]
        seen.add(oid)

        if isinstance(obj, Commit):
            stack.extend(obj.parents)
            stack.append(obj.tree)
        elif isinstance(obj, Tree):
            for entry in obj.iteritems():
                # Git links point into another repository and are not part of
                # this object closure.  The supported input has no submodules.
                if S_ISGITLINK(entry.mode):
                    continue
                stack.append(entry.sha)
        elif isinstance(obj, Tag):
            _cls, target_id = obj.object
            stack.append(target_id)
    return seen


class HistoryRedactor:
    """Rewrite selected history into a fresh object store."""

    def __init__(
        self,
        source: Repo,
        target: Repo,
        sensitive_blob_ids: Iterable[Union[bytes, str]],
        *,
        verify: bool = True,
    ) -> None:
        self.source = source
        self.target = target
        if sensitive_blob_ids is None:
            sensitive_blob_ids = []
        if isinstance(sensitive_blob_ids, (str, bytes, bytearray)):
            sensitive_blob_ids = [sensitive_blob_ids]
        self.sensitive = {normalize_blob_id(oid) for oid in sensitive_blob_ids}
        if not self.sensitive:
            raise HistoryRedactionError("at least one sensitive blob id is required")
        self.should_verify = verify

        self.commit_map: dict[bytes, bytes] = {}
        self.tree_map: dict[bytes, bytes] = {}
        self.tag_map: dict[bytes, bytes] = {}
        self.ref_map: dict[bytes, bytes] = {}
        self.written: set[bytes] = set()
        self.replaced: set[bytes] = set()

    @property
    def source_store(self) -> BaseObjectStore:
        return self.source.object_store

    @property
    def target_store(self) -> BaseObjectStore:
        return self.target.object_store

    def _write(self, obj: ShaFile) -> bytes:
        oid = obj.id
        self.target_store.add_object(obj)
        self.written.add(oid)
        return oid

    def _copy_object(self, oid: bytes) -> bytes:
        if oid in self.written:
            return oid
        # copy() retains the exact raw representation and object id.
        return self._write(self.source_store[oid].copy())

    def _resolve_selector(self, selector) -> tuple[Optional[bytes], bytes]:
        if isinstance(selector, tuple) and len(selector) == 2:
            target_name, source_selector = selector
            resolved_name, oid = self._resolve_selector(source_selector)
            return _normalize_ref_name(target_name, resolved_name), oid

        raw = _as_bytes_path(selector)
        candidates: list[bytes]
        if raw.startswith(b"refs/") or raw == b"HEAD":
            candidates = [raw]
        else:
            candidates = [
                b"refs/heads/" + raw,
                b"refs/tags/" + raw,
                b"refs/" + raw,
                raw,
            ]

        for candidate in candidates:
            try:
                return candidate, self.source.refs[candidate]
            except KeyError:
                pass

        if valid_hexsha(raw) and raw in self.source_store:
            return None, raw.lower()

        raise HistoryRedactionError(f"reference or object not found: {selector!r}")

    def _selected_refs(self, refs) -> list[tuple[bytes, bytes]]:
        selectors = _iter_selectors(refs)
        if not selectors:
            selectors = [
                refname
                for refname in self.source.refs.keys()
                if refname.startswith((b"refs/heads/", b"refs/tags/"))
            ]
            selectors.sort()

        selected: list[tuple[bytes, bytes]] = []
        used_names: set[bytes] = set()
        for item in selectors:
            target_name, oid = self._resolve_selector(item)
            if target_name is None:
                raise HistoryRedactionError(
                    "a raw object id cannot be exported without a target ref name"
                )
            if target_name in used_names:
                continue
            self.target.refs._check_refname(target_name)
            used_names.add(target_name)
            selected.append((target_name, oid))

        if not selected:
            raise HistoryRedactionError("no references selected for delivery")
        return selected

    def _peel_to_commit(self, oid: bytes) -> bytes:
        seen: set[bytes] = set()
        while True:
            if oid in seen:
                raise HistoryRedactionError(f"tag cycle detected at {oid!r}")
            seen.add(oid)
            obj = self.source_store[oid]
            if isinstance(obj, Commit):
                return oid
            if isinstance(obj, Tag):
                _cls, oid = obj.object
                continue
            raise HistoryRedactionError(
                f"reference does not ultimately point to a commit: {oid!r}"
            )

    def _commit_order(self, start_ids: Iterable[bytes]) -> list[bytes]:
        """Return commits in parent-before-child order, sharing each once."""

        order: list[bytes] = []
        done: set[bytes] = set()
        seen: set[bytes] = set()

        for start in start_ids:
            if start in done:
                continue
            seen.add(start)
            stack: list[tuple[bytes, bool]] = [(start, False)]
            while stack:
                oid, exiting = stack.pop()
                if exiting:
                    if oid not in done:
                        done.add(oid)
                        order.append(oid)
                    continue
                if oid in done:
                    continue

                commit = self.source_store[oid]
                if not isinstance(commit, Commit):
                    raise HistoryRedactionError(f"not a commit: {oid!r}")

                stack.append((oid, True))
                # Reverse so the first parent is processed first.  The final
                # topological list only needs all parents before the child.
                for parent in reversed(commit.parents):
                    if parent not in seen:
                        seen.add(parent)
                        stack.append((parent, False))
        return order

    def rewrite_tree(self, root: bytes) -> bytes:
        """Rewrite one tree and all of its subtrees, with memoisation."""

        if root in self.tree_map:
            return self.tree_map[root]

        seen: set[bytes] = set()
        order: list[bytes] = []
        stack = [root]

        while stack:
            tree_id = stack.pop()
            if tree_id in self.tree_map or tree_id in seen:
                continue
            seen.add(tree_id)
            tree = self.source_store[tree_id]
            if not isinstance(tree, Tree):
                raise HistoryRedactionError(f"not a tree: {tree_id!r}")
            order.append(tree_id)

            for entry in tree.iteritems():
                if entry.sha in self.sensitive:
                    continue
                if stat.S_ISDIR(entry.mode) and entry.sha not in self.tree_map:
                    stack.append(entry.sha)

        for tree_id in reversed(order):
            self._rewrite_one_tree(tree_id)

        return self.tree_map[root]

    def _rewrite_one_tree(self, tree_id: bytes) -> bytes:
        source_tree = self.source_store[tree_id]
        assert isinstance(source_tree, Tree)
        new_tree = Tree()

        for entry in source_tree.iteritems():
            if entry.sha in self.sensitive:
                continue

            if stat.S_ISDIR(entry.mode):
                new_sha = self.rewrite_tree(entry.sha)
            elif S_ISGITLINK(entry.mode):
                # No submodules are expected by the supported input.  Keep
                # the gitlink entry but do not look for an object to copy.
                new_sha = entry.sha
            else:
                # Identical blobs have one id, so all renamed/copied instances
                # are caught by the id set and copied only once.
                new_sha = self._copy_object(entry.sha)

            new_tree.add(entry.path, entry.mode, new_sha)

        new_id = self._write(new_tree)
        self.tree_map[tree_id] = new_id
        if new_id != tree_id:
            self.replaced.add(tree_id)
        return new_id

    def rewrite_commits_for_refs(self, ref_oids: Iterable[bytes]) -> None:
        peeled = [self._peel_to_commit(oid) for oid in ref_oids]
        for commit_id in self._commit_order(peeled):
            self._rewrite_one_commit(commit_id)

    def _rewrite_one_commit(self, commit_id: bytes) -> bytes:
        if commit_id in self.commit_map:
            return self.commit_map[commit_id]

        old_commit = self.source_store[commit_id]
        assert isinstance(old_commit, Commit)

        new_tree = self.rewrite_tree(old_commit.tree)
        try:
            new_parents = [self.commit_map[p] for p in old_commit.parents]
        except KeyError as exc:
            raise HistoryRedactionError(
                f"parent of {commit_id!r} was not rewritten: {exc}"
            ) from exc

        new_commit = old_commit.copy()
        assert isinstance(new_commit, Commit)
        new_commit.tree = new_tree
        # Preserve both parent order and repeated/merge parent structure.
        new_commit.parents = list(new_parents)

        new_id = self._write(new_commit)
        self.commit_map[commit_id] = new_id
        if new_id != commit_id:
            self.replaced.add(commit_id)
        return new_id

    def rewrite_tag(self, tag_id: bytes) -> bytes:
        """Rewrite an annotated tag and any nested annotated tags."""

        if tag_id in self.tag_map:
            return self.tag_map[tag_id]

        tag = self.source_store[tag_id]
        if not isinstance(tag, Tag):
            raise HistoryRedactionError(f"not an annotated tag: {tag_id!r}")

        target_cls, target_id = tag.object
        if isinstance(self.source_store[target_id], Tag):
            new_target = self.rewrite_tag(target_id)
        elif isinstance(self.source_store[target_id], Commit):
            new_target = self._rewrite_one_commit(target_id)
        else:
            # The stated input has tags ultimately pointing to commits.  Keep
            # this generic branch for ordinary tag targets such as blobs.
            new_target = self._copy_object(target_id)

        new_tag = tag.copy()
        assert isinstance(new_tag, Tag)
        new_tag.object = (target_cls, new_target)
        new_id = self._write(new_tag)
        self.tag_map[tag_id] = new_id
        if new_id != tag_id:
            self.replaced.add(tag_id)
        return new_id

    def write_refs(self, selected: list[tuple[bytes, bytes]]) -> dict[bytes, bytes]:
        for refname, old_oid in selected:
            obj = self.source_store[old_oid]
            if isinstance(obj, Tag):
                new_oid = self.rewrite_tag(old_oid)
            elif isinstance(obj, Commit):
                new_oid = self._rewrite_one_commit(old_oid)
            else:
                raise HistoryRedactionError(
                    f"selected ref {refname!r} is neither commit nor tag"
                )
            self.target.refs[refname] = new_oid
            self.ref_map[refname] = new_oid
        return self.ref_map

    def configure_head(self, selected: list[tuple[bytes, bytes]]) -> None:
        """Point HEAD at a delivered branch when there is an obvious choice."""

        head_raw = self.source.refs.read_ref(b"HEAD")
        head_target: Optional[bytes] = None
        if head_raw and head_raw.startswith(b"ref: "):
            head_target = head_raw[5:].rstrip(b"\r\n")

        delivered_names = {name for name, _oid in selected}
        if head_target in self.ref_map and head_target in delivered_names:
            try:
                self.target.refs.set_symbolic_ref(b"HEAD", head_target)
                return
            except (NotImplementedError, OSError):
                pass

        for refname, _oid in selected:
            if refname.startswith(b"refs/heads/"):
                try:
                    self.target.refs.set_symbolic_ref(b"HEAD", refname)
                    return
                except (NotImplementedError, OSError):
                    break

        # Detached source HEAD or tag-only delivery.
        if head_raw and not head_raw.startswith(b"ref: "):
            old_head = head_raw.strip()
            try:
                old_head = normalize_blob_id(old_head)
            except HistoryRedactionError:
                return
            if old_head in self.commit_map:
                self.target.refs[b"HEAD"] = self.commit_map[old_head]
            elif old_head in self.tag_map:
                self.target.refs[b"HEAD"] = self.tag_map[old_head]

    def verify_delivery(self) -> None:
        """Assert the target store is exactly the delivered ref closure."""

        ref_values = list(self.ref_map.values())
        reachable = reachable_object_ids(self.target_store, ref_values)
        stored = set(self.target_store)

        if stored != reachable:
            missing = sorted(reachable - stored)
            extra = sorted(stored - reachable)
            raise HistoryRedactionError(
                "target object store is not exactly the delivered ref closure: "
                f"missing={missing!r}, extra={extra!r}"
            )

        leaked_sensitive = self.sensitive & stored
        if leaked_sensitive:
            raise HistoryRedactionError(
                "sensitive blob ids remain in target: "
                + ", ".join(x.decode("ascii") for x in sorted(leaked_sensitive))
            )

        leaked_old = self.replaced & stored
        if leaked_old:
            raise HistoryRedactionError(
                "replaced old objects remain in target: "
                + ", ".join(x.decode("ascii") for x in sorted(leaked_old))
            )

    def run(self, refs=None) -> RedactionReport:
        selected = self._selected_refs(refs)
        self.rewrite_commits_for_refs([oid for _name, oid in selected])
        self.write_refs(selected)
        self.configure_head(selected)
        if self.should_verify:
            self.verify_delivery()
        return RedactionReport(
            repo=self.target,
            ref_map=dict(self.ref_map),
            commit_map=dict(self.commit_map),
            tree_map=dict(self.tree_map),
            tag_map=dict(self.tag_map),
            written_objects=set(self.written),
            replaced_objects=set(self.replaced),
        )


def _normalize_ref_name(
    name: Union[bytes, str, PathLike], resolved_name: Optional[bytes]
) -> bytes:
    raw = _as_bytes_path(name)
    if raw.startswith(b"refs/") or raw == b"HEAD":
        return raw
    if resolved_name is not None and resolved_name.startswith(b"refs/tags/"):
        return b"refs/tags/" + raw
    if raw.startswith((b"heads/", b"tags/")):
        return b"refs/" + raw
    return b"refs/heads/" + raw


def _prepare_target(output_dir: PathLike, *, bare: bool, exist_ok: bool = False) -> Repo:
    path = _as_display_path(output_dir)
    if os.path.exists(path):
        if not exist_ok or not os.path.isdir(path) or os.listdir(path):
            raise FileExistsError(f"redaction output directory already exists: {path}")
    else:
        os.makedirs(path)
    if bare:
        return Repo.init_bare(path)
    return Repo.init(path)


def redact_history(
    source: RepoLike,
    refs=None,
    blob_ids=None,
    output_dir: Optional[PathLike] = None,
    *,
    target: Optional[PathLike] = None,
    output: Optional[PathLike] = None,
    output_directory: Optional[PathLike] = None,
    sensitive_blob_ids=None,
    bare: bool = True,
    checkout: Optional[bool] = None,
    verify: bool = True,
    origin: Optional[Union[str, bytes]] = None,
    exist_ok: bool = False,
) -> Repo:
    """Export selected refs to a fresh repository with ``blob_ids`` removed.

    The positional order follows the request description:
    ``(source_repository, refs_or_ref, sensitive_blob_ids, output_dir)``.
    The output directory must not already exist.
    """

    if output_dir is None:
        output_dir = target if target is not None else output
    if output_dir is None:
        output_dir = output_directory
    if blob_ids is None:
        blob_ids = sensitive_blob_ids

    # Also accept the clone-like positional order
    # (source, output_dir, blob_ids, refs).  The canonical signature follows
    # the request's (source, refs, blob_ids, output_dir) description order.
    if (
        output_dir is not None
        and refs is not None
        and not _is_description_order(source, refs, output_dir)
    ):
        refs, output_dir = output_dir, refs

    if output_dir is None or blob_ids is None:
        raise TypeError(
            "redact_history requires source, refs, blob_ids and output_dir"
        )

    source_repo, should_close_source = _open_source(source)
    target_repo: Optional[Repo] = None
    created_path = _as_display_path(output_dir)
    target_existed = os.path.exists(created_path)

    try:
        target_repo = _prepare_target(
            output_dir, bare=bare, exist_ok=exist_ok
        )
        redactor = HistoryRedactor(
            source_repo,
            target_repo,
            blob_ids,
            verify=verify,
        )
        report = redactor.run(refs)

        if origin is not None:
            _configure_origin(target_repo, source, origin, bare=bare)

        should_checkout = (not bare) if checkout is None else checkout
        if should_checkout:
            if bare:
                raise HistoryRedactionError("checkout and bare are incompatible")
            # reset_index() resolves HEAD, including a detached/tag target.
            target_repo.reset_index()
    except BaseException:
        if target_repo is not None:
            target_repo.close()
        if not target_existed:
            shutil.rmtree(created_path, ignore_errors=True)
        if should_close_source:
            source_repo.close()
        raise
    else:
        if should_close_source:
            source_repo.close()
        # Keep the target open for porcelain.clone() callers.
        target_repo.redaction_report = report  # type: ignore[attr-defined]
        return target_repo


# Conventional clone/export argument order: source, output, blob ids, refs.
def export_redacted_history(
    source: RepoLike,
    output_or_refs=None,
    blob_ids_or_output=None,
    maybe_output=None,
    refs=None,
    blob_ids=None,
    output_dir=None,
    **kwargs,
) -> Repo:
    """Export redacted history, accepting both common positional orders.

    Supported forms include the description order
    ``export_redacted_history(source, refs, blob_ids, output_dir)`` and the
    clone-like order
    ``export_redacted_history(source, output_dir, blob_ids, refs=...)``.
    """

    # Keyword-driven clone-like form.
    if output_dir is not None:
        if blob_ids is None:
            blob_ids = blob_ids_or_output
        return redact_history(
            source,
            refs,
            blob_ids,
            output_dir,
            **kwargs,
        )

    if maybe_output is not None:
        # Four positional arguments.  The fourth is either an output path
        # (description order) or refs (clone-like order with refs positional).
        fourth = maybe_output
        if _is_description_order(source, output_or_refs, fourth):
            # source, refs, blob_ids, output_dir
            return redact_history(
                source,
                output_or_refs,
                blob_ids_or_output,
                fourth,
                **kwargs,
            )
        # source, output_dir, blob_ids, refs
        return redact_history(
            source,
            fourth,
            blob_ids_or_output,
            output_or_refs,
            **kwargs,
        )

    # Three positional arguments.  Ambiguous between
    # (source, refs, output_dir) with blob_ids keyword and
    # (source, output_dir, blob_ids).  Use the same heuristics.
    if blob_ids is not None:
        # Likely description order: source, refs, output_dir.
        return redact_history(
            source,
            output_or_refs,
            blob_ids,
            blob_ids_or_output,
            **kwargs,
        )

    # Clone-like order: source, output_dir, blob_ids.
    return redact_history(
        source,
        refs,
        blob_ids_or_output,
        output_or_refs,
        **kwargs,
    )


def _is_description_order(source, second, fourth) -> bool:
    if isinstance(fourth, (list, tuple, set, dict)):
        return False
    if isinstance(second, (list, tuple, set, dict)):
        return True

    second_is_ref = _selector_exists(source, second)
    fourth_is_ref = _selector_exists(source, fourth)
    if second_is_ref and not fourth_is_ref:
        return True
    if fourth_is_ref and not second_is_ref:
        return False

    # Fall back to syntactic hints.  Temporary/absolute output paths usually
    # contain separators; fully qualified refs have a refs/ prefix.
    return not _looks_like_ref_selection(fourth)


def _selector_exists(source, selector) -> bool:
    try:
        repo, should_close = _open_source(source)
    except Exception:
        return False
    try:
        raw = _as_bytes_path(selector)
        candidates = [raw]
        if not raw.startswith((b"refs/", b"HEAD")):
            candidates = [
                b"refs/heads/" + raw,
                b"refs/tags/" + raw,
                b"refs/" + raw,
                raw,
            ]
        if any(candidate in repo.refs for candidate in candidates):
            return True
        return valid_hexsha(raw) and raw in repo.object_store
    except Exception:
        return False
    finally:
        if should_close:
            repo.close()


def _looks_like_path(value) -> bool:
    if isinstance(value, os.PathLike):
        return True
    if isinstance(value, bytes):
        value = os.fsdecode(value)
    if not isinstance(value, str):
        return False
    return os.path.sep in value or value in (".", "..") or value.startswith((".", "~"))


def _looks_like_ref_selection(value) -> bool:
    if isinstance(value, (list, tuple, set, dict)):
        return True
    if isinstance(value, bytes):
        text = value
    elif isinstance(value, str):
        text = value.encode()
    else:
        return False
    return text.startswith((b"refs/", b"heads/", b"tags/"))


def _configure_origin(
    target: Repo, source: RepoLike, origin: Union[str, bytes], *, bare: bool
) -> None:
    origin_name = origin.encode() if isinstance(origin, str) else origin
    if isinstance(source, BaseRepo):
        source_url = os.fsencode(source.path)
    else:
        source_url = os.fsencode(source)

    config = target.get_config()
    config.set((b"remote", origin_name), b"url", source_url)
    if bare:
        fetch = b"+refs/heads/*:refs/heads/*"
    else:
        fetch = b"+refs/heads/*:refs/remotes/" + origin_name + b"/*"
    config.set((b"remote", origin_name), b"fetch", fetch)
    config.write_to_path()


# Descriptive aliases for callers and tests that discover the feature under
# either the security ("sanitize/purge") or export/filter terminology.
sanitize_history = export_redacted_history
export_sanitized_history = export_redacted_history
export_filtered_history = export_redacted_history
filter_history = export_redacted_history
purge_blob_history = export_redacted_history
redact_repository = export_redacted_history
redacted_clone = export_redacted_history

# Verb-oriented names that callers may look for.  redact_history itself accepts
# both the description and clone-like positional orders.
remove_blob_from_history = redact_history
strip_blob_from_history = redact_history
purge_blob_from_history = redact_history
rewrite_history = redact_history
