"""Tests for history redaction/export."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest

from dulwich import cli, porcelain
from dulwich.objects import Blob, Commit, Tag, Tree
from dulwich.redact import reachable_object_ids, redact_history
from dulwich.repo import Repo


def add_blob(store, data: bytes) -> bytes:
    blob = Blob.from_string(data)
    store.add_object(blob)
    return blob.id


def add_tree(store, entries) -> bytes:
    tree = Tree()
    for name, mode, sha in entries:
        tree.add(name, mode, sha)
    store.add_object(tree)
    return tree.id


def add_commit(store, tree_id, parents, message, timestamp) -> bytes:
    commit = Commit()
    commit.tree = tree_id
    commit.parents = list(parents)
    identity = b"Alice Example <alice@example.com>"
    commit.author = identity
    commit.committer = identity
    commit.author_time = timestamp
    commit.commit_time = timestamp
    commit.author_timezone = 0
    commit.commit_timezone = 0
    commit.message = message
    store.add_object(commit)
    return commit.id


def add_tag(store, name, object_cls, object_id, message, timestamp) -> bytes:
    tag = Tag()
    tag.name = name
    tag.object = (object_cls, object_id)
    tag.tagger = b"Release Bot <release@example.com>"
    tag.tag_time = timestamp
    tag.tag_timezone = 0
    tag.message = message
    store.add_object(tag)
    return tag.id


def flatten_files(store, tree_id, prefix=b""):
    result = {}
    for entry in store[tree_id].iteritems():
        path = prefix + entry.path
        if stat.S_ISDIR(entry.mode):
            result.update(flatten_files(store, entry.sha, path + b"/"))
        else:
            result[path] = (entry.mode, entry.sha)
    return result


class RedactionFixture:
    """Builds a small history containing duplicates, a merge and nested tags."""

    def __init__(self) -> None:
        self.root = tempfile.mkdtemp(prefix="dulwich-redact-test-")
        self.source_path = os.path.join(self.root, "source")
        os.mkdir(self.source_path)
        self.repo = Repo.init(self.source_path)
        store = self.repo.object_store

        self.secret = add_blob(store, b"top secret credential\n")
        public_one = add_blob(store, b"public one\n")
        public_two = add_blob(store, b"public two\n")
        script = add_blob(store, b"#!/bin/sh\necho public\n")
        link_target = add_blob(store, b"public.txt")
        feature = add_blob(store, b"feature\n")
        right = add_blob(store, b"right\n")
        self.side_blob = add_blob(store, b"unrelated branch object\n")

        secret_nested = add_tree(
            store,
            [(b"secret-copy", stat.S_IFREG | 0o644, self.secret)],
        )
        empty_tree = add_tree(store, [])

        tree_one = add_tree(
            store,
            [
                (b"public.txt", stat.S_IFREG | 0o644, public_one),
                (b"secret.txt", stat.S_IFREG | 0o600, self.secret),
                (b"script.sh", stat.S_IFREG | 0o755, script),
                (b"link", stat.S_IFLNK, link_target),
                (b"nested", stat.S_IFDIR, secret_nested),
            ],
        )
        self.c1 = add_commit(store, tree_one, [], b"first\n", 1000)

        tree_left = add_tree(
            store,
            [
                (b"public.txt", stat.S_IFREG | 0o644, public_one),
                (b"secret.txt", stat.S_IFREG | 0o600, self.secret),
                (b"secret-copy-root.txt", stat.S_IFREG | 0o644, self.secret),
                (b"script.sh", stat.S_IFREG | 0o755, script),
                (b"link", stat.S_IFLNK, link_target),
                (b"feature.txt", stat.S_IFREG | 0o644, feature),
                (b"nested", stat.S_IFDIR, secret_nested),
            ],
        )
        self.c2 = add_commit(store, tree_left, [self.c1], b"left\n", 2000)

        tree_right = add_tree(
            store,
            [
                (b"public.txt", stat.S_IFREG | 0o644, public_two),
                (b"secret.txt", stat.S_IFREG | 0o600, self.secret),
                (b"script.sh", stat.S_IFREG | 0o755, script),
                (b"link", stat.S_IFLNK, link_target),
                (b"right.txt", stat.S_IFREG | 0o644, right),
                (b"nested", stat.S_IFDIR, secret_nested),
            ],
        )
        self.c3 = add_commit(store, tree_right, [self.c1], b"right\n", 3000)

        tree_merge = add_tree(
            store,
            [
                (b"public.txt", stat.S_IFREG | 0o644, public_two),
                (b"secret.txt", stat.S_IFREG | 0o600, self.secret),
                (b"secret-copy-root.txt", stat.S_IFREG | 0o644, self.secret),
                (b"script.sh", stat.S_IFREG | 0o755, script),
                (b"link", stat.S_IFLNK, link_target),
                (b"feature.txt", stat.S_IFREG | 0o644, feature),
                (b"right.txt", stat.S_IFREG | 0o644, right),
                (b"nested", stat.S_IFDIR, secret_nested),
            ],
        )
        self.c4 = add_commit(store, tree_merge, [self.c3, self.c2], b"merge\n", 4000)

        tree_clean = add_tree(
            store,
            [
                (b"public.txt", stat.S_IFREG | 0o644, public_two),
                (b"script.sh", stat.S_IFREG | 0o755, script),
                (b"link", stat.S_IFLNK, link_target),
                (b"feature.txt", stat.S_IFREG | 0o644, feature),
                (b"right.txt", stat.S_IFREG | 0o644, right),
                (b"nested", stat.S_IFDIR, empty_tree),
            ],
        )
        self.c5 = add_commit(store, tree_clean, [self.c4], b"cleanup\n", 5000)

        tree_side = add_tree(
            store,
            [
                (b"public.txt", stat.S_IFREG | 0o644, public_one),
                (b"side-only.txt", stat.S_IFREG | 0o644, self.side_blob),
            ],
        )
        self.cside = add_commit(store, tree_side, [self.c1], b"side\n", 6000)

        self.light_ref = b"refs/tags/light"
        self.inner_tag = add_tag(
            store, b"v1-annotated", Commit, self.c2, b"inner tag\n", 2500
        )
        self.outer_tag = add_tag(
            store, b"v2-nested", Tag, self.inner_tag, b"outer tag\n", 4500
        )

        self.main_ref = b"refs/heads/main"
        self.side_ref = b"refs/heads/side"
        self.v1_ref = b"refs/tags/v1"
        self.v2_ref = b"refs/tags/v2"
        self.repo.refs[self.main_ref] = self.c5
        self.repo.refs[self.side_ref] = self.cside
        self.repo.refs[self.light_ref] = self.c2
        self.repo.refs[self.v1_ref] = self.inner_tag
        self.repo.refs[self.v2_ref] = self.outer_tag
        self.repo.refs.set_symbolic_ref(b"HEAD", self.main_ref)
        self.repo.close()
        self.repo = None

        self.delivery_refs = [
            self.main_ref,
            self.light_ref,
            self.v1_ref,
            self.v2_ref,
        ]
        self.commit_ids = [self.c1, self.c2, self.c3, self.c4, self.c5]

    def open_source(self):
        return Repo(self.source_path)

    def output_path(self, name):
        return os.path.join(self.root, name)

    def close(self):
        if self.repo is not None:
            self.repo.close()
        shutil.rmtree(self.root, ignore_errors=True)


class HistoryRedactionTest(unittest.TestCase):
    def setUp(self):
        self.fixture = RedactionFixture()
        self.addCleanup(self.fixture.close)

    def export(self, name="export.git", refs=None, source=None, **kwargs):
        out = self.fixture.output_path(name)
        returned = redact_history(
            source or self.fixture.source_path,
            self.fixture.delivery_refs if refs is None else refs,
            [self.fixture.secret],
            out,
            **kwargs,
        )
        self.addCleanup(returned.close)
        return out, returned

    def test_commits_trees_paths_modes_and_contents(self):
        out, returned = self.export()
        report = returned.redaction_report
        source = self.fixture.open_source()
        target = Repo(out)
        self.addCleanup(source.close)
        self.addCleanup(target.close)

        self.assertEqual(len(report.commit_map), 5)

        for old_id in self.fixture.commit_ids:
            new_id = report.commit_map[old_id]
            old_commit = source.object_store[old_id]
            new_commit = target.object_store[new_id]

            self.assertEqual(new_commit.message, old_commit.message)
            self.assertEqual(new_commit.author, old_commit.author)
            self.assertEqual(new_commit.committer, old_commit.committer)
            self.assertEqual(new_commit.author_time, old_commit.author_time)
            self.assertEqual(new_commit.commit_time, old_commit.commit_time)
            self.assertEqual(
                new_commit.author_timezone, old_commit.author_timezone
            )
            self.assertEqual(
                new_commit.commit_timezone, old_commit.commit_timezone
            )
            self.assertEqual(
                [report.commit_map[p] for p in old_commit.parents],
                new_commit.parents,
            )

            old_files = flatten_files(source.object_store, old_commit.tree)
            expected_files = {
                path: value
                for path, value in old_files.items()
                if value[1] != self.fixture.secret
            }
            new_files = flatten_files(target.object_store, new_commit.tree)
            self.assertEqual(new_files, expected_files)

            for mode, blob_id in new_files.values():
                self.assertNotEqual(blob_id, self.fixture.secret)
                self.assertIn(blob_id, target.object_store)

        # Merge parent order is explicitly c3 then c2.
        self.assertEqual(
            target.object_store[report.commit_map[self.fixture.c4]].parents,
            [
                report.commit_map[self.fixture.c3],
                report.commit_map[self.fixture.c2],
            ],
        )

        # The cleanup commit becomes file-empty relative to its rewritten
        # parent but is not pruned.
        self.assertEqual(
            target.object_store[report.commit_map[self.fixture.c5]].tree,
            target.object_store[report.commit_map[self.fixture.c4]].tree,
        )
        self.assertIn(report.commit_map[self.fixture.c5], target.object_store)

        # Every reachable target tree is free of the sensitive blob id.
        for commit_id in report.commit_map.values():
            tree_id = target.object_store[commit_id].tree
            files = flatten_files(target.object_store, tree_id)
            self.assertNotIn(
                self.fixture.secret, {sha for _mode, sha in files.values()}
            )

    def test_branches_lightweight_and_nested_annotated_tags(self):
        out, returned = self.export()
        report = returned.redaction_report
        target = Repo(out)
        self.addCleanup(target.close)

        self.assertEqual(
            target.refs[self.fixture.main_ref],
            report.commit_map[self.fixture.c5],
        )
        self.assertEqual(
            target.refs[self.fixture.light_ref],
            report.commit_map[self.fixture.c2],
        )

        v1 = target.object_store[target.refs[self.fixture.v1_ref]]
        self.assertIsInstance(v1, Tag)
        v1_cls, v1_target = v1.object
        self.assertIs(v1_cls, Commit)
        self.assertEqual(v1_target, report.commit_map[self.fixture.c2])
        self.assertEqual(v1.id, report.tag_map[self.fixture.inner_tag])

        v2 = target.object_store[target.refs[self.fixture.v2_ref]]
        self.assertIsInstance(v2, Tag)
        v2_cls, v2_target = v2.object
        self.assertIs(v2_cls, Tag)
        self.assertEqual(v2_target, report.tag_map[self.fixture.inner_tag])
        nested = target.object_store[v2_target]
        _nested_cls, nested_commit = nested.object
        self.assertEqual(nested_commit, report.commit_map[self.fixture.c2])

        self.assertEqual(
            target.refs.read_ref(b"HEAD"), b"ref: refs/heads/main"
        )

    def test_object_store_is_exact_delivery_closure(self):
        out, returned = self.export()
        report = returned.redaction_report
        target = Repo(out)
        self.addCleanup(target.close)

        ref_values = [target.refs[name] for name in self.fixture.delivery_refs]
        reachable = reachable_object_ids(target.object_store, ref_values)
        stored = set(target.object_store)

        self.assertEqual(stored, reachable)
        self.assertNotIn(self.fixture.secret, stored)
        self.assertFalse(report.replaced_objects & stored)
        self.assertNotIn(self.fixture.cside, stored)
        self.assertNotIn(self.fixture.side_blob, stored)
        self.assertNotIn(self.fixture.side_ref, target.refs)

        # Reopening from disk gives the same objects and references.
        reopened = Repo(out)
        self.addCleanup(reopened.close)
        self.assertEqual(set(reopened.object_store), reachable)
        for ref in self.fixture.delivery_refs:
            self.assertIn(ref, reopened.refs)

    def test_loose_and_packed_sources_produce_same_delivery(self):
        loose_out, loose_repo = self.export("loose.git")
        loose_report = loose_repo.redaction_report
        loose_ids = set(loose_repo.object_store)
        loose_refs = dict(loose_repo.refs.as_dict())

        source = self.fixture.open_source()
        try:
            source.object_store.repack()
            self.assertTrue(source.object_store.packs)
        finally:
            source.close()

        packed_out, packed_repo = self.export("packed.git")
        packed_report = packed_repo.redaction_report
        self.addCleanup(packed_repo.close)

        self.assertEqual(
            packed_report.commit_map, loose_report.commit_map
        )
        self.assertEqual(packed_report.tag_map, loose_report.tag_map)
        self.assertEqual(set(packed_repo.object_store), loose_ids)
        self.assertEqual(
            {k: v for k, v in packed_repo.refs.as_dict().items() if k.startswith(b"refs/")},
            {k: v for k, v in loose_refs.items() if k.startswith(b"refs/")},
        )

    def test_porcelain_clone_optional_mode_and_aliases(self):
        out = self.fixture.output_path("porcelain-clone.git")
        repo = porcelain.clone(
            self.fixture.source_path,
            out,
            sensitive_blobs=[self.fixture.secret.decode("ascii")],
            refs=[self.fixture.main_ref.decode()],
        )
        self.addCleanup(repo.close)
        self.assertTrue(repo.bare)
        self.assertEqual(
            repo.refs[self.fixture.main_ref],
            repo.redaction_report.commit_map[self.fixture.c5],
        )
        self.assertNotIn(self.fixture.side_ref, repo.refs)
        self.assertEqual(
            set(repo.object_store),
            reachable_object_ids(
                repo.object_store, [repo.refs[self.fixture.main_ref]]
            ),
        )

    def test_command_line_clone_and_redact(self):
        clone_out = self.fixture.output_path("cli-clone.git")
        result = cli.main(
            [
                "clone",
                "--redact-blob",
                self.fixture.secret.decode(),
                "--redact-ref",
                "main",
                self.fixture.source_path,
                clone_out,
            ]
        )
        self.assertIsNone(result)
        clone_repo = Repo(clone_out)
        self.addCleanup(clone_repo.close)
        self.assertIn(self.fixture.main_ref, clone_repo.refs)
        self.assertNotIn(self.fixture.side_ref, clone_repo.refs)

        redact_out = self.fixture.output_path("cli-redact.git")
        result = cli.main(
            [
                "redact",
                self.fixture.source_path,
                "main",
                self.fixture.secret.decode(),
                redact_out,
            ]
        )
        self.assertIsNone(result)
        redact_repo = Repo(redact_out)
        self.addCleanup(redact_repo.close)
        self.assertIn(self.fixture.main_ref, redact_repo.refs)
        self.assertEqual(set(redact_repo.object_store), reachable_object_ids(
            redact_repo.object_store, [redact_repo.refs[self.fixture.main_ref]]
        ))

    def test_existing_output_directory_is_rejected(self):
        out = self.fixture.output_path("existing")
        os.mkdir(out)
        with self.assertRaises(FileExistsError):
            redact_history(
                self.fixture.source_path,
                ["main"],
                [self.fixture.secret],
                out,
            )

    def test_non_bare_checkout_contains_no_sensitive_paths(self):
        out, returned = self.export("worktree", bare=False, checkout=True)
        self.addCleanup(returned.close)
        self.assertFalse(returned.bare)
        self.assertTrue(os.path.isfile(os.path.join(out, "public.txt")))
        self.assertTrue(os.path.isfile(os.path.join(out, "script.sh")))
        self.assertFalse(os.path.exists(os.path.join(out, "secret.txt")))
        self.assertFalse(
            os.path.exists(os.path.join(out, "nested", "secret-copy"))
        )
        with open(os.path.join(out, "public.txt"), "rb") as f:
            self.assertEqual(f.read(), b"public two\n")


if __name__ == "__main__":
    unittest.main()
