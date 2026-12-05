"""Tests for dulwich.gc."""

import os
import shutil
import tempfile
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from dulwich.config import ConfigDict
from dulwich.gc import (
    GCStats,
    find_reachable_objects,
    find_unreachable_objects,
    garbage_collect,
    maybe_auto_gc,
    prune_unreachable_objects,
    should_run_gc,
)
from dulwich.objects import Blob, Commit, Tag, Tree
from dulwich.repo import MemoryRepo, Repo


def no_op_progress(msg):
    """Progress callback that does nothing."""


class GCTestCase(TestCase):
    """Tests for garbage collection functionality."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir)
        self.repo = Repo.init(self.tmpdir)
        self.addCleanup(self.repo.close)

    def test_find_reachable_objects_empty_repo(self):
        """Test finding reachable objects in empty repository."""
        reachable = find_reachable_objects(self.repo.object_store, self.repo.refs)
        self.assertEqual(set(), reachable)

    def test_find_reachable_objects_with_commit(self):
        """Test finding reachable objects with a commit."""
        # Create a blob
        blob = Blob.from_string(b"test content")
        self.repo.object_store.add_object(blob)

        # Create a tree
        tree = Tree()
        tree.add(b"test.txt", 0o100644, blob.id)
        self.repo.object_store.add_object(tree)

        # Create a commit
        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"Test User <test@example.com>"
        commit.commit_time = commit.author_time = 1234567890
        commit.commit_timezone = commit.author_timezone = 0
        commit.message = b"Test commit"
        self.repo.object_store.add_object(commit)

        # Set HEAD to the commit
        self.repo.refs[b"HEAD"] = commit.id

        # Find reachable objects
        reachable = find_reachable_objects(self.repo.object_store, self.repo.refs)

        # All three objects should be reachable
        self.assertEqual({blob.id, tree.id, commit.id}, reachable)

    def test_find_unreachable_objects(self):
        """Test finding unreachable objects."""
        # Create a reachable blob
        reachable_blob = Blob.from_string(b"reachable content")
        self.repo.object_store.add_object(reachable_blob)

        # Create a tree
        tree = Tree()
        tree.add(b"reachable.txt", 0o100644, reachable_blob.id)
        self.repo.object_store.add_object(tree)

        # Create a commit
        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"Test User <test@example.com>"
        commit.commit_time = commit.author_time = 1234567890
        commit.commit_timezone = commit.author_timezone = 0
        commit.message = b"Test commit"
        self.repo.object_store.add_object(commit)

        # Set HEAD to the commit
        self.repo.refs[b"HEAD"] = commit.id

        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Find unreachable objects
        unreachable = find_unreachable_objects(self.repo.object_store, self.repo.refs)

        # Only the unreachable blob should be found
        self.assertEqual({unreachable_blob.id}, unreachable)

    def test_prune_unreachable_objects(self):
        """Test pruning unreachable objects."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Verify it exists
        self.assertIn(unreachable_blob.id, self.repo.object_store)

        # Prune unreachable objects (grace_period=None means no grace period check)
        pruned, bytes_freed = prune_unreachable_objects(
            self.repo.object_store, self.repo.refs, grace_period=None
        )

        # Verify the blob was pruned
        self.assertEqual({unreachable_blob.id}, pruned)
        self.assertGreater(bytes_freed, 0)

        # Note: We can't test that the object is gone because delete()
        # only supports loose objects and may not be fully implemented

    def test_prune_unreachable_objects_dry_run(self):
        """Test pruning unreachable objects with dry run."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Prune with dry run (grace_period=None means no grace period check)
        pruned, bytes_freed = prune_unreachable_objects(
            self.repo.object_store, self.repo.refs, grace_period=None, dry_run=True
        )

        # Verify the blob would be pruned but still exists
        self.assertEqual({unreachable_blob.id}, pruned)
        self.assertGreater(bytes_freed, 0)
        self.assertIn(unreachable_blob.id, self.repo.object_store)

    def test_garbage_collect(self):
        """Test full garbage collection."""
        # Create some reachable objects
        blob = Blob.from_string(b"test content")
        self.repo.object_store.add_object(blob)

        tree = Tree()
        tree.add(b"test.txt", 0o100644, blob.id)
        self.repo.object_store.add_object(tree)

        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"Test User <test@example.com>"
        commit.commit_time = commit.author_time = 1234567890
        commit.commit_timezone = commit.author_timezone = 0
        commit.message = b"Test commit"
        self.repo.object_store.add_object(commit)

        self.repo.refs[b"HEAD"] = commit.id

        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Run garbage collection (grace_period=None means no grace period check)
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )

        # Check results
        self.assertIsInstance(stats, GCStats)
        self.assertEqual({unreachable_blob.id}, stats.pruned_objects)
        self.assertGreater(stats.bytes_freed, 0)
        # Check that loose objects were counted
        self.assertGreaterEqual(
            stats.loose_objects_before, 4
        )  # At least blob, tree, commit, unreachable
        self.assertLess(
            stats.loose_objects_after, stats.loose_objects_before
        )  # Should have fewer after GC

    def test_garbage_collect_no_prune(self):
        """Test garbage collection without pruning."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Run garbage collection without pruning
        stats = garbage_collect(self.repo, prune=False, progress=no_op_progress)

        # Check that nothing was pruned
        self.assertEqual(set(), stats.pruned_objects)
        self.assertEqual(0, stats.bytes_freed)
        self.assertIn(unreachable_blob.id, self.repo.object_store)

    def test_garbage_collect_dry_run(self):
        """Test garbage collection with dry run."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Run garbage collection with dry run (grace_period=None means no grace period check)
        stats = garbage_collect(
            self.repo,
            prune=True,
            grace_period=None,
            dry_run=True,
            progress=no_op_progress,
        )

        # Check that object would be pruned but still exists
        # On Windows, the repository initialization might create additional unreachable objects
        # So we check that our blob is in the pruned objects, not that it's the only one
        self.assertIn(unreachable_blob.id, stats.pruned_objects)
        self.assertGreater(stats.bytes_freed, 0)
        self.assertIn(unreachable_blob.id, self.repo.object_store)

    def test_grace_period(self):
        """Test that grace period prevents pruning recent objects."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"recent unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Ensure the object is loose
        self.assertTrue(self.repo.object_store.contains_loose(unreachable_blob.id))

        # Run garbage collection with a 1 hour grace period, but dry run to avoid packing
        # The object was just created, so it should not be pruned
        stats = garbage_collect(
            self.repo,
            prune=True,
            grace_period=3600,
            dry_run=True,
            progress=no_op_progress,
        )

        # Check that the object was NOT pruned
        self.assertEqual(set(), stats.pruned_objects)
        self.assertEqual(0, stats.bytes_freed)
        self.assertIn(unreachable_blob.id, self.repo.object_store)

        # Now test with no grace period - it should be pruned
        stats = garbage_collect(self.repo, prune=True, grace_period=None)

        # Check that the object was pruned
        self.assertEqual({unreachable_blob.id}, stats.pruned_objects)
        self.assertGreater(stats.bytes_freed, 0)

    def test_grace_period_old_object(self):
        """Test that old objects are pruned even with grace period."""
        # Create an unreachable blob
        old_blob = Blob.from_string(b"old unreachable content")
        self.repo.object_store.add_object(old_blob)

        # Ensure the object is loose
        self.assertTrue(self.repo.object_store.contains_loose(old_blob.id))

        # Manually set the mtime to 2 hours ago
        path = self.repo.object_store._get_shafile_path(old_blob.id)
        old_time = time.time() - 7200  # 2 hours ago
        os.utime(path, (old_time, old_time))

        # Run garbage collection with a 1 hour grace period
        # The object is 2 hours old, so it should be pruned
        stats = garbage_collect(
            self.repo, prune=True, grace_period=3600, progress=no_op_progress
        )

        # Check that the object was pruned
        self.assertEqual({old_blob.id}, stats.pruned_objects)
        self.assertGreater(stats.bytes_freed, 0)

    def test_packed_objects_pruned(self):
        """Test that packed objects are pruned via repack with exclusion."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable packed content")
        self.repo.object_store.add_object(unreachable_blob)

        # Pack the objects to ensure the blob is in a pack
        self.repo.object_store.pack_loose_objects(progress=no_op_progress)

        # Ensure the object is NOT loose anymore
        self.assertFalse(self.repo.object_store.contains_loose(unreachable_blob.id))
        self.assertIn(unreachable_blob.id, self.repo.object_store)

        # Run garbage collection (grace_period=None means no grace period check)
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )

        # Check that the packed object was pruned
        self.assertEqual({unreachable_blob.id}, stats.pruned_objects)
        self.assertGreater(stats.bytes_freed, 0)
        self.assertNotIn(unreachable_blob.id, self.repo.object_store)

    def test_garbage_collect_with_progress(self):
        """Test garbage collection with progress callback."""
        # Create some objects
        blob = Blob.from_string(b"test content")
        self.repo.object_store.add_object(blob)

        tree = Tree()
        tree.add(b"test.txt", 0o100644, blob.id)
        self.repo.object_store.add_object(tree)

        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"Test User <test@example.com>"
        commit.commit_time = commit.author_time = 1234567890
        commit.commit_timezone = commit.author_timezone = 0
        commit.message = b"Test commit"
        self.repo.object_store.add_object(commit)

        self.repo.refs[b"HEAD"] = commit.id

        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Track progress messages
        progress_messages = []

        def progress_callback(msg):
            progress_messages.append(msg)

        # Run garbage collection with progress
        garbage_collect(
            self.repo, prune=True, grace_period=None, progress=progress_callback
        )

        # Check that progress was reported
        self.assertGreater(len(progress_messages), 0)
        self.assertIn("Finding unreachable objects", progress_messages)
        self.assertIn("Packing references", progress_messages)
        self.assertIn("Repacking repository", progress_messages)
        self.assertIn("Pruning temporary files", progress_messages)

    def test_find_reachable_objects_with_broken_ref(self):
        """Test finding reachable objects with a broken ref."""
        # Create a valid object
        blob = Blob.from_string(b"test content")
        self.repo.object_store.add_object(blob)

        # Create a commit pointing to the blob
        tree = Tree()
        tree.add(b"test.txt", 0o100644, blob.id)
        self.repo.object_store.add_object(tree)

        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"Test User <test@example.com>"
        commit.commit_time = commit.author_time = 1234567890
        commit.commit_timezone = commit.author_timezone = 0
        commit.message = b"Test commit"
        self.repo.object_store.add_object(commit)

        self.repo.refs[b"HEAD"] = commit.id

        # Create a broken ref pointing to non-existent object
        broken_sha = b"0" * 40
        self.repo.refs[b"refs/heads/broken"] = broken_sha

        # Track progress to see warning
        progress_messages = []

        def progress_callback(msg):
            progress_messages.append(msg)

        # Find reachable objects
        reachable = find_reachable_objects(
            self.repo.object_store, self.repo.refs, progress=progress_callback
        )

        # Valid objects should still be found, plus the broken ref SHA
        # (which will be included in reachable but won't be walkable)
        self.assertEqual({blob.id, tree.id, commit.id, broken_sha}, reachable)

        # Check that we got a message about checking the broken object
        # The warning happens when trying to walk from the broken SHA
        check_messages = [msg for msg in progress_messages if "Checking object" in msg]
        self.assertTrue(
            any(broken_sha.decode("ascii") in msg for msg in check_messages)
        )

    def test_find_reachable_objects_with_tag(self):
        """Test finding reachable objects through tags."""
        # Create a blob
        blob = Blob.from_string(b"tagged content")
        self.repo.object_store.add_object(blob)

        # Create a tree
        tree = Tree()
        tree.add(b"tagged.txt", 0o100644, blob.id)
        self.repo.object_store.add_object(tree)

        # Create a commit
        commit = Commit()
        commit.tree = tree.id
        commit.author = commit.committer = b"Test User <test@example.com>"
        commit.commit_time = commit.author_time = 1234567890
        commit.commit_timezone = commit.author_timezone = 0
        commit.message = b"Tagged commit"
        self.repo.object_store.add_object(commit)

        # Create a tag pointing to the commit
        tag = Tag()
        tag.name = b"v1.0"
        tag.message = b"Version 1.0"
        tag.tag_time = 1234567890
        tag.tag_timezone = 0
        tag.object = (Commit, commit.id)
        tag.tagger = b"Test Tagger <tagger@example.com>"
        self.repo.object_store.add_object(tag)

        # Set a ref to the tag
        self.repo.refs[b"refs/tags/v1.0"] = tag.id

        # Find reachable objects
        reachable = find_reachable_objects(self.repo.object_store, self.repo.refs)

        # All objects should be reachable through the tag
        self.assertEqual({blob.id, tree.id, commit.id, tag.id}, reachable)

    def test_prune_with_missing_mtime(self):
        """Test pruning when get_object_mtime raises KeyError."""
        # Create an unreachable blob
        unreachable_blob = Blob.from_string(b"unreachable content")
        self.repo.object_store.add_object(unreachable_blob)

        # Mock get_object_mtime to raise KeyError
        with patch.object(
            self.repo.object_store, "get_object_mtime", side_effect=KeyError
        ):
            # Run garbage collection with grace period
            stats = garbage_collect(
                self.repo, prune=True, grace_period=3600, progress=no_op_progress
            )

        # Object should be kept because mtime couldn't be determined
        self.assertEqual(set(), stats.pruned_objects)
        self.assertEqual(0, stats.bytes_freed)


class AutoGCTestCase(TestCase):
    """Tests for auto GC functionality."""

    def test_should_run_gc_disabled(self):
        """Test that auto GC doesn't run when gc.auto is 0."""
        r = MemoryRepo()
        config = ConfigDict()
        config.set(b"gc", b"auto", b"0")

        self.assertFalse(should_run_gc(r, config))

    def test_should_run_gc_disabled_by_env_var(self):
        """Test that auto GC doesn't run when GIT_AUTO_GC environment variable is 0."""
        r = MemoryRepo()
        config = ConfigDict()
        config.set(b"gc", b"auto", b"10")  # Should normally run

        with patch.dict(os.environ, {"GIT_AUTO_GC": "0"}):
            self.assertFalse(should_run_gc(r, config))

    def test_should_run_gc_disabled_programmatically(self):
        """Test that auto GC doesn't run when disabled via _autogc_disabled attribute."""
        r = MemoryRepo()
        config = ConfigDict()
        config.set(b"gc", b"auto", b"10")  # Should normally run

        # Disable autogc programmatically
        r._autogc_disabled = True
        self.assertFalse(should_run_gc(r, config))

        # Re-enable autogc
        r._autogc_disabled = False
        # Still false because MemoryRepo doesn't support counting loose objects
        self.assertFalse(should_run_gc(r, config))

    def test_should_run_gc_default_values(self):
        """Test auto GC with default configuration values."""
        r = MemoryRepo()
        config = ConfigDict()

        # Should not run with empty repo
        self.assertFalse(should_run_gc(r, config))

    def test_should_run_gc_with_loose_objects(self):
        """Test that auto GC triggers based on loose object count."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"10")  # Low threshold for testing

            # Add some loose objects
            for i in range(15):
                blob = Blob()
                blob.data = f"test blob {i}".encode()
                r.object_store.add_object(blob)

            self.assertTrue(should_run_gc(r, config))

    def test_should_run_gc_with_pack_limit(self):
        """Test that auto GC triggers based on pack file count."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"autoPackLimit", b"2")  # Low threshold for testing

            # Create some pack files by repacking
            for i in range(3):
                blob = Blob()
                blob.data = f"test blob {i}".encode()
                r.object_store.add_object(blob)
                r.object_store.pack_loose_objects(progress=no_op_progress)

            # Force re-enumeration of packs
            r.object_store._update_pack_cache()

            self.assertTrue(should_run_gc(r, config))

    def test_count_loose_objects(self):
        """Test counting loose objects."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)

            # Initially should have no loose objects
            count = r.object_store.count_loose_objects()
            self.assertEqual(0, count)

            # Add some loose objects
            for i in range(5):
                blob = Blob()
                blob.data = f"test blob {i}".encode()
                r.object_store.add_object(blob)

            count = r.object_store.count_loose_objects()
            self.assertEqual(5, count)

    def test_count_pack_files(self):
        """Test counting pack files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)

            # Initially should have no packs
            count = r.object_store.count_pack_files()
            self.assertEqual(0, count)

            # Create a pack
            blob = Blob()
            blob.data = b"test blob"
            r.object_store.add_object(blob)
            r.object_store.pack_loose_objects(progress=no_op_progress)

            # Force re-enumeration of packs
            r.object_store._update_pack_cache()

            count = r.object_store.count_pack_files()
            self.assertEqual(1, count)

    def test_maybe_auto_gc_runs_when_needed(self):
        """Test that auto GC runs when thresholds are exceeded."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"5")  # Low threshold for testing

            # Add enough loose objects to trigger GC
            for i in range(10):
                blob = Blob()
                blob.data = f"test blob {i}".encode()
                r.object_store.add_object(blob)

            with patch("dulwich.gc.garbage_collect") as mock_gc:
                result = maybe_auto_gc(r, config, progress=no_op_progress)

            self.assertTrue(result)
            mock_gc.assert_called_once_with(r, auto=True, progress=no_op_progress)

    def test_maybe_auto_gc_skips_when_not_needed(self):
        """Test that auto GC doesn't run when thresholds are not exceeded."""
        r = MemoryRepo()
        config = ConfigDict()

        with patch("dulwich.gc.garbage_collect") as mock_gc:
            result = maybe_auto_gc(r, config, progress=no_op_progress)

        self.assertFalse(result)
        mock_gc.assert_not_called()

    def test_maybe_auto_gc_with_gc_log(self):
        """Test that auto GC is skipped when gc.log exists and is recent."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"1")  # Low threshold

            # Create gc.log file
            gc_log_path = os.path.join(r.controldir(), "gc.log")
            with open(gc_log_path, "wb") as f:
                f.write(b"Previous GC failed\n")

            # Add objects to trigger GC
            blob = Blob()
            blob.data = b"test"
            r.object_store.add_object(blob)

            # Capture log messages
            import logging

            with self.assertLogs(level=logging.INFO) as cm:
                result = maybe_auto_gc(r, config, progress=no_op_progress)

            self.assertFalse(result)
            # Verify gc.log contents were logged
            self.assertTrue(any("Previous GC failed" in msg for msg in cm.output))

    def test_maybe_auto_gc_with_expired_gc_log(self):
        """Test that auto GC runs when gc.log exists but is expired."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"1")  # Low threshold
            config.set(b"gc", b"logExpiry", b"0.days")  # Expire immediately

            # Create gc.log file
            gc_log_path = os.path.join(r.controldir(), "gc.log")
            with open(gc_log_path, "wb") as f:
                f.write(b"Previous GC failed\n")

            # Make the file old
            old_time = time.time() - 86400  # 1 day ago
            os.utime(gc_log_path, (old_time, old_time))

            # Add objects to trigger GC
            blob = Blob()
            blob.data = b"test"
            r.object_store.add_object(blob)

            with patch("dulwich.gc.garbage_collect") as mock_gc:
                result = maybe_auto_gc(r, config, progress=no_op_progress)

            self.assertTrue(result)
            mock_gc.assert_called_once_with(r, auto=True, progress=no_op_progress)
            # gc.log should be removed after successful GC
            self.assertFalse(os.path.exists(gc_log_path))

    def test_maybe_auto_gc_handles_gc_failure(self):
        """Test that auto GC handles failures gracefully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"1")  # Low threshold

            # Add objects to trigger GC
            blob = Blob()
            blob.data = b"test"
            r.object_store.add_object(blob)

            with patch(
                "dulwich.gc.garbage_collect", side_effect=OSError("GC failed")
            ) as mock_gc:
                result = maybe_auto_gc(r, config, progress=no_op_progress)

            self.assertFalse(result)
            mock_gc.assert_called_once_with(r, auto=True, progress=no_op_progress)

            # Check that error was written to gc.log
            gc_log_path = os.path.join(r.controldir(), "gc.log")
            self.assertTrue(os.path.exists(gc_log_path))
            with open(gc_log_path, "rb") as f:
                content = f.read()
                self.assertIn(b"Auto GC failed: GC failed", content)

    def test_gc_log_expiry_singular_day(self):
        """Test that gc.logExpiry supports singular '.day' format."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"1")  # Low threshold
            config.set(b"gc", b"logExpiry", b"1.day")  # Singular form

            # Create gc.log file
            gc_log_path = os.path.join(r.controldir(), "gc.log")
            with open(gc_log_path, "wb") as f:
                f.write(b"Previous GC failed\n")

            # Make the file 2 days old (older than 1 day expiry)
            old_time = time.time() - (2 * 86400)
            os.utime(gc_log_path, (old_time, old_time))

            # Add objects to trigger GC
            blob = Blob()
            blob.data = b"test"
            r.object_store.add_object(blob)

            with patch("dulwich.gc.garbage_collect") as mock_gc:
                result = maybe_auto_gc(r, config, progress=no_op_progress)

            self.assertTrue(result)
            mock_gc.assert_called_once_with(r, auto=True, progress=no_op_progress)

    def test_gc_log_expiry_invalid_format(self):
        """Test that invalid gc.logExpiry format defaults to 1 day."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"1")  # Low threshold
            config.set(b"gc", b"logExpiry", b"invalid")  # Invalid format

            # Create gc.log file
            gc_log_path = os.path.join(r.controldir(), "gc.log")
            with open(gc_log_path, "wb") as f:
                f.write(b"Previous GC failed\n")

            # Make the file recent (within default 1 day)
            recent_time = time.time() - 3600  # 1 hour ago
            os.utime(gc_log_path, (recent_time, recent_time))

            # Add objects to trigger GC
            blob = Blob()
            blob.data = b"test"
            r.object_store.add_object(blob)

            # Capture log messages
            import logging

            with self.assertLogs(level=logging.INFO) as cm:
                result = maybe_auto_gc(r, config, progress=no_op_progress)

            # Should not run GC because gc.log is recent (within default 1 day)
            self.assertFalse(result)
            # Check that gc.log content was logged
            self.assertTrue(any("gc.log content:" in msg for msg in cm.output))

    def test_maybe_auto_gc_non_disk_repo(self):
        """Test auto GC on non-disk repository (MemoryRepo)."""
        r = MemoryRepo()
        config = ConfigDict()
        config.set(b"gc", b"auto", b"1")  # Would trigger if it were disk-based

        # Add objects that would trigger GC in a disk repo
        for i in range(10):
            blob = Blob()
            blob.data = f"test {i}".encode()
            r.object_store.add_object(blob)

        # For non-disk repos, should_run_gc returns False
        # because it can't count loose objects
        result = maybe_auto_gc(r, config, progress=no_op_progress)
        self.assertFalse(result)

    def test_gc_removes_existing_gc_log_on_success(self):
        """Test that successful GC removes pre-existing gc.log file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            r = Repo.init(tmpdir)
            config = ConfigDict()
            config.set(b"gc", b"auto", b"1")  # Low threshold

            # Create gc.log file from previous failure
            gc_log_path = os.path.join(r.controldir(), "gc.log")
            with open(gc_log_path, "wb") as f:
                f.write(b"Previous GC failed\n")

            # Make it old enough to be expired
            old_time = time.time() - (2 * 86400)  # 2 days ago
            os.utime(gc_log_path, (old_time, old_time))

            # Add objects to trigger GC
            blob = Blob()
            blob.data = b"test"
            r.object_store.add_object(blob)

            # Run auto GC
            result = maybe_auto_gc(r, config, progress=no_op_progress)

            self.assertTrue(result)
            # gc.log should be removed after successful GC
            self.assertFalse(os.path.exists(gc_log_path))


def make_commit_objects(repo, message=b"Test commit", parents=()):
    """Build a blob, tree and commit in the repo's object store.

    Returns:
      Tuple of (commit, tree, blob) objects.
    """
    blob = Blob.from_string(b"content for " + message)
    repo.object_store.add_object(blob)

    tree = Tree()
    tree.add(b"file-" + message + b".txt", 0o100644, blob.id)
    repo.object_store.add_object(tree)

    commit = Commit()
    commit.tree = tree.id
    commit.author = commit.committer = b"Test User <test@example.com>"
    commit.commit_time = commit.author_time = 1234567890
    commit.commit_timezone = commit.author_timezone = 0
    commit.message = message
    if parents:
        commit.parents = list(parents)
    repo.object_store.add_object(commit)

    return commit, tree, blob


def make_commit_for_tree(repo, tree_id, parents=()):
    """Build and store a commit for an existing (or missing) tree id."""
    commit = Commit()
    commit.tree = tree_id
    commit.author = commit.committer = b"Test User <test@example.com>"
    commit.commit_time = commit.author_time = 1234567890
    commit.commit_timezone = commit.author_timezone = 0
    commit.message = b"Test commit"
    if parents:
        commit.parents = list(parents)
    repo.object_store.add_object(commit)
    return commit


class PinCommitTestCase(GCTestCase):
    """Tests for Repo.pin_commit/unpin_commit/pinned_commits."""

    def test_pin_commit_returns_none_and_registers(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.assertIsNone(self.repo.pin_commit("keep", commit.id))
        self.assertEqual({"keep": commit.id}, self.repo.pinned_commits())

    def test_pin_commit_invalid_label(self):
        commit, _, _ = make_commit_objects(self.repo)
        for label in (
            "",
            "x" * 65,
            "has space",
            "bad/slash",
            "dot.name",
            "héllo",
            None,
            123,
            b"bytes",
        ):
            with self.assertRaises(ValueError):
                self.repo.pin_commit(label, commit.id)
        # Failed registrations leave nothing behind
        self.assertEqual({}, self.repo.pinned_commits())

    def test_unpin_commit_invalid_label(self):
        for label in ("", "x" * 65, "has space", "bad/slash", None, 123):
            with self.assertRaises(ValueError):
                self.repo.unpin_commit(label)

    def test_pin_commit_invalid_oid(self):
        for oid in (
            b"",
            b"abc",
            b"a" * 39,
            b"a" * 41,
            b"A" * 40,  # uppercase
            b"g" * 40,  # not hex
            "a" * 40,  # str, not bytes
            b"\x00" * 20,  # raw sha, not hex
            None,
        ):
            with self.assertRaises(ValueError):
                self.repo.pin_commit("label", oid)
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pin_commit_non_commit(self):
        commit, tree, blob = make_commit_objects(self.repo)

        tag = Tag()
        tag.name = b"v1.0"
        tag.message = b"Version 1.0"
        tag.tag_time = 1234567890
        tag.tag_timezone = 0
        tag.object = (Commit, commit.id)
        tag.tagger = b"Test Tagger <tagger@example.com>"
        self.repo.object_store.add_object(tag)

        for oid in (blob.id, tree.id, tag.id):
            with self.assertRaises(ValueError):
                self.repo.pin_commit("label", oid)
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pin_commit_missing_commit(self):
        with self.assertRaises(KeyError):
            self.repo.pin_commit("missing", b"1" * 40)
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pin_commit_missing_parent(self):
        commit, tree, blob = make_commit_objects(self.repo)
        orphan = make_commit_for_tree(self.repo, tree.id, parents=[b"2" * 40])
        with self.assertRaises(KeyError):
            self.repo.pin_commit("missing-parent", orphan.id)
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pin_commit_missing_tree(self):
        commit = make_commit_for_tree(self.repo, b"3" * 40)
        with self.assertRaises(KeyError):
            self.repo.pin_commit("missing-tree", commit.id)
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pin_commit_missing_blob(self):
        dangling_tree = Tree()
        dangling_tree.add(b"gone.txt", 0o100644, b"4" * 40)
        self.repo.object_store.add_object(dangling_tree)
        commit = make_commit_for_tree(self.repo, dangling_tree.id)
        with self.assertRaises(KeyError):
            self.repo.pin_commit("missing-blob", commit.id)
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pin_commit_same_label(self):
        c1, _, _ = make_commit_objects(self.repo, b"one")
        c2, _, _ = make_commit_objects(self.repo, b"two")
        self.assertIsNone(self.repo.pin_commit("label", c1.id))
        # Re-registering the same oid is a no-op
        self.assertIsNone(self.repo.pin_commit("label", c1.id))
        # Registering the label for a different oid fails
        with self.assertRaises(ValueError):
            self.repo.pin_commit("label", c2.id)
        # The original registration is untouched
        self.assertEqual({"label": c1.id}, self.repo.pinned_commits())

    def test_unpin_commit(self):
        commit, _, _ = make_commit_objects(self.repo)
        self.assertFalse(self.repo.unpin_commit("not-there"))
        self.repo.pin_commit("keep", commit.id)
        self.assertTrue(self.repo.unpin_commit("keep"))
        self.assertFalse(self.repo.unpin_commit("keep"))
        self.assertEqual({}, self.repo.pinned_commits())

    def test_pinned_commits_returns_copy(self):
        commit, _, _ = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        snapshot = self.repo.pinned_commits()
        snapshot["hacked"] = b"0" * 40
        snapshot.clear()
        self.assertEqual({"keep": commit.id}, self.repo.pinned_commits())

    def test_pins_do_not_change_get_refs(self):
        commit, _, _ = make_commit_objects(self.repo)
        self.repo.refs[b"refs/heads/main"] = commit.id
        before = self.repo.get_refs()
        self.repo.pin_commit("keep", commit.id)
        self.assertEqual(before, self.repo.get_refs())
        self.repo.unpin_commit("keep")
        self.assertEqual(before, self.repo.get_refs())

    def test_pins_persist_across_reopen(self):
        commit, _, _ = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        reopened = Repo(self.tmpdir)
        self.addCleanup(reopened.close)
        self.assertEqual({"keep": commit.id}, reopened.pinned_commits())

    def test_pin_commit_bare_repo(self):
        bare_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bare_dir)
        bare = Repo.init_bare(bare_dir)
        self.addCleanup(bare.close)
        commit, tree, blob = make_commit_objects(bare)
        self.assertIsNone(bare.pin_commit("evidence", commit.id))
        self.assertEqual({"evidence": commit.id}, bare.pinned_commits())
        stats = garbage_collect(
            bare, prune=True, grace_period=None, progress=no_op_progress
        )
        self.assertEqual(set(), stats.pruned_objects)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, bare.object_store)


class PinnedCommitGCTestCase(GCTestCase):
    """Tests for the interaction between pinned commits and GC."""

    def test_find_reachable_objects_includes_pins(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        reachable = find_reachable_objects(self.repo.object_store, self.repo.refs)
        self.assertEqual({commit.id, tree.id, blob.id}, reachable)
        self.assertEqual(
            set(),
            find_unreachable_objects(self.repo.object_store, self.repo.refs),
        )

    def test_prune_unreachable_objects_respects_pin(self):
        commit, tree, blob = make_commit_objects(self.repo)
        garbage = Blob.from_string(b"unpinned garbage")
        self.repo.object_store.add_object(garbage)
        self.repo.pin_commit("keep", commit.id)
        pruned, bytes_freed = prune_unreachable_objects(
            self.repo.object_store, self.repo.refs, grace_period=None
        )
        # Only the unpinned object was pruned
        self.assertEqual({garbage.id}, pruned)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_prune_unreachable_objects_dry_run_respects_pin(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        pruned, bytes_freed = prune_unreachable_objects(
            self.repo.object_store, self.repo.refs, grace_period=None, dry_run=True
        )
        self.assertEqual(set(), pruned)
        self.assertEqual(0, bytes_freed)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_garbage_collect_respects_pin(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        self.assertEqual(set(), stats.pruned_objects)
        self.assertEqual(0, stats.bytes_freed)
        # The pinned objects were packed by the repack and remain readable
        # from the object store by their original ids
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)
            self.assertFalse(self.repo.object_store.contains_loose(oid))

    def test_garbage_collect_dry_run_respects_pin(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        stats = garbage_collect(
            self.repo,
            prune=True,
            grace_period=None,
            dry_run=True,
            progress=no_op_progress,
        )
        self.assertEqual(set(), stats.pruned_objects)
        self.assertEqual(0, stats.bytes_freed)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_garbage_collect_keeps_packed_pinned_objects(self):
        commit, tree, blob = make_commit_objects(self.repo)
        # Pack everything first so the pinned objects only exist in a pack
        self.repo.object_store.pack_loose_objects(progress=no_op_progress)
        for oid in (commit.id, tree.id, blob.id):
            self.assertFalse(self.repo.object_store.contains_loose(oid))
        self.repo.pin_commit("keep", commit.id)
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        self.assertEqual(set(), stats.pruned_objects)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_garbage_collect_still_collects_unpinned(self):
        commit, tree, blob = make_commit_objects(self.repo)
        garbage = Blob.from_string(b"garbage")
        self.repo.object_store.add_object(garbage)
        self.repo.pin_commit("keep", commit.id)
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        self.assertEqual({garbage.id}, stats.pruned_objects)
        self.assertNotIn(garbage.id, self.repo.object_store)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_pin_covers_ancestors_and_subtrees(self):
        blob = Blob.from_string(b"deep content")
        self.repo.object_store.add_object(blob)
        subtree = Tree()
        subtree.add(b"deep.txt", 0o100644, blob.id)
        self.repo.object_store.add_object(subtree)
        tree = Tree()
        tree.add(b"dir", 0o040000, subtree.id)
        self.repo.object_store.add_object(tree)
        c1 = make_commit_for_tree(self.repo, tree.id)
        c2 = make_commit_for_tree(self.repo, tree.id, parents=[c1.id])

        # Only pin the tip commit
        self.repo.pin_commit("keep", c2.id)
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        self.assertEqual(set(), stats.pruned_objects)
        # The ancestor commit, both trees and the blob are all preserved
        for oid in (c1.id, c2.id, tree.id, subtree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_multiple_labels_cover_same_objects(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("one", commit.id)
        self.repo.pin_commit("two", commit.id)
        self.assertEqual(
            {"one": commit.id, "two": commit.id}, self.repo.pinned_commits()
        )
        # Removing one label keeps the objects protected
        self.assertTrue(self.repo.unpin_commit("one"))
        pruned, _ = prune_unreachable_objects(
            self.repo.object_store, self.repo.refs, grace_period=None
        )
        self.assertEqual(set(), pruned)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)
        # Removing the last label makes them prunable again
        self.assertTrue(self.repo.unpin_commit("two"))
        pruned, _ = prune_unreachable_objects(
            self.repo.object_store, self.repo.refs, grace_period=None
        )
        self.assertEqual({commit.id, tree.id, blob.id}, pruned)

    def test_unpin_does_not_delete_objects(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        self.assertTrue(self.repo.unpin_commit("keep"))
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, self.repo.object_store)

    def test_normal_rules_apply_after_last_unpin(self):
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        self.assertTrue(self.repo.unpin_commit("keep"))
        # The plain grace period rules apply again: the objects are too
        # new to prune with a one hour grace period ...
        stats = garbage_collect(
            self.repo,
            prune=True,
            grace_period=3600,
            dry_run=True,
            progress=no_op_progress,
        )
        self.assertEqual(set(), stats.pruned_objects)
        # ... and are collected with no grace period
        stats = garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        self.assertEqual({commit.id, tree.id, blob.id}, stats.pruned_objects)
        for oid in (commit.id, tree.id, blob.id):
            self.assertNotIn(oid, self.repo.object_store)

    def test_porcelain_gc_respects_pin(self):
        try:
            from dulwich import porcelain
        except ImportError:
            self.skipTest("dulwich.porcelain is not importable")
        commit, tree, blob = make_commit_objects(self.repo)
        self.repo.pin_commit("keep", commit.id)
        stats = porcelain.gc(self.tmpdir, prune=True, grace_period=None)
        self.assertEqual(set(), stats.pruned_objects)
        # Check with a fresh Repo, since porcelain.gc rewrote the packs
        reopened = Repo(self.tmpdir)
        self.addCleanup(reopened.close)
        for oid in (commit.id, tree.id, blob.id):
            self.assertIn(oid, reopened.object_store)


class PinnedCommitConcurrencyTestCase(GCTestCase):
    """Pin/unpin/query from separate Repo instances racing garbage collection."""

    def test_pins_and_queries_survive_concurrent_gc(self):
        commits = [
            make_commit_objects(self.repo, b"commit-%d" % i) for i in range(9)
        ]
        # An anchor pin that is registered before any GC starts, so at
        # least one closure is guaranteed to survive.
        anchor = commits[0]
        self.repo.pin_commit("anchor", anchor[0].id)

        errors = []
        registered = []
        registered_lock = threading.Lock()
        stop = threading.Event()

        def gc_loop():
            repo = Repo(self.tmpdir)
            try:
                while not stop.is_set():
                    garbage_collect(
                        repo, prune=True, grace_period=None, progress=no_op_progress
                    )
            except Exception as e:  # noqa: BLE001
                errors.append(("gc", e))
            finally:
                repo.close()

        def pin_loop(worker):
            repo = Repo(self.tmpdir)
            try:
                for i in range(worker, len(commits), 3):
                    commit, tree, blob = commits[i]
                    label = "worker-%d-%d" % (worker, i)
                    try:
                        repo.pin_commit(label, commit.id)
                    except KeyError:
                        # GC collected the objects before the pin was
                        # registered; a valid serial ordering.
                        continue
                    with registered_lock:
                        registered.append((label, commit.id, tree.id, blob.id))
                    # Queries overlapping with GC must yield well-formed
                    # snapshots.
                    for key, value in repo.pinned_commits().items():
                        self.assertIsInstance(key, str)
                        self.assertEqual(40, len(value))
            except Exception as e:  # noqa: BLE001
                errors.append(("pin-%d" % worker, e))
            finally:
                repo.close()

        gc_thread = threading.Thread(target=gc_loop)
        gc_thread.start()
        workers = [threading.Thread(target=pin_loop, args=(i,)) for i in range(3)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        stop.set()
        gc_thread.join()

        self.assertEqual([], errors)

        # Every pin that registered successfully is still registered.
        expected = {"anchor": anchor[0].id}
        for label, commit_id, _, _ in registered:
            expected[label] = commit_id
        self.assertEqual(expected, self.repo.pinned_commits())

        # ... and one more GC keeps every registered closure intact.
        garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        for obj in anchor:
            self.assertIn(obj.id, self.repo.object_store)
        for _, commit_id, tree_id, blob_id in registered:
            for oid in (commit_id, tree_id, blob_id):
                self.assertIn(oid, self.repo.object_store)

        # Unpinning everything makes a final GC reclaim all objects.
        for label in list(self.repo.pinned_commits()):
            self.assertTrue(self.repo.unpin_commit(label))
        garbage_collect(
            self.repo, prune=True, grace_period=None, progress=no_op_progress
        )
        for commit, tree, blob in commits:
            for obj in (commit, tree, blob):
                self.assertNotIn(obj.id, self.repo.object_store)
