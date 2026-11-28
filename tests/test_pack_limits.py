# test_pack_limits.py -- Tests for optional pack receive budgets.
# Copyright (C) 2025 Jelmer Vernooij <jelmer@jelmer.uk>
#
# SPDX-License-Identifier: Apache-2.0 OR GPL-2.0-or-later
# Dulwich is dual-licensed under the Apache License, Version 2.0 and the GNU
# General Public License as public by the Free Software Foundation; version 2.0
# or (at your option) any later version. You can redistribute it and/or
# modify it under the terms of either of these two licenses.
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# You should have received a copy of the licenses; if not, see
# <http://www.gnu.org/licenses/> for a copy of the GNU General Public License
# and <http://www.gnu.org/licenses/> for a copy of the Apache License, Version
# 2.0.

"""Tests for optional pack receive budgets (PackReceiveLimits)."""

import os
import shutil
import tempfile
import zlib
from io import BytesIO

from dulwich.client import LocalGitClient
from dulwich.errors import ChecksumMismatch
from dulwich.object_store import DiskObjectStore, MemoryObjectStore
from dulwich.objects import Blob, Tree
from dulwich.pack import (
    OFS_DELTA,
    REF_DELTA,
    PackData,
    PackIndexer,
    PackLimitExceeded,
    PackReceiveLimits,
    SHA1Writer,
    UnpackedObject,
    apply_delta,
    pack_object_header,
    read_zlib_chunks,
    write_pack_header,
)
from dulwich.repo import Repo
from dulwich.tests.utils import build_pack, make_commit

from . import TestCase


def build_thin_pack(objects_spec, store=None):
    """Build a pack and return it as a fresh BytesIO positioned at the start."""
    f = BytesIO()
    build_pack(f, objects_spec, store=store)
    f.seek(0)
    return f


def make_lying_size_pack(data, declared_size):
    """Build a one-entry pack whose header claims ``declared_size`` bytes."""
    f = BytesIO()
    sf = SHA1Writer(f)
    write_pack_header(sf.write, 1)
    sf.write(bytes(pack_object_header(Blob.type_num, None, declared_size)))
    sf.write(zlib.compress(data))
    sf.write_sha()
    f.seek(0)
    return f


class PackReceiveLimitsTests(TestCase):
    """Unit tests for the limit plumbing in :mod:`dulwich.pack`."""

    def _index(self, spec, limits, store=None):
        f = build_thin_pack(spec, store=store)
        data = PackData("test.pack", file=f)
        resolve = store.get_raw if store is not None else None
        return list(
            PackIndexer.for_pack_data(data, resolve_ext_ref=resolve, limits=limits)
        )

    def assertLimits(self, spec, limits, limit_name, actual, store=None):
        with self.assertRaises(PackLimitExceeded) as cm:
            self._index(spec, limits, store=store)
        exc = cm.exception
        self.assertEqual(limit_name, exc.limit_name)
        self.assertEqual(limits.__getattribute__(limit_name), exc.limit)
        self.assertGreater(exc.actual, exc.limit)
        if actual is not None:
            self.assertEqual(actual, exc.actual)
        self.assertIsNotNone(exc.entry_index)
        self.assertIsNotNone(exc.object_offset)
        return exc

    # -- per-entry size limit -------------------------------------------------

    def test_object_size_exact_limit_accepted(self) -> None:
        spec = [(Blob.type_num, b"x" * 1000)]
        self.assertEqual(
            1, len(self._index(spec, PackReceiveLimits(max_object_size=1000)))
        )

    def test_object_size_exceeded(self) -> None:
        spec = [(Blob.type_num, b"x" * 1000)]
        exc = self.assertLimits(
            spec, PackReceiveLimits(max_object_size=999), "max_object_size", 1000
        )
        self.assertEqual("entry", exc.subject)

    def test_object_size_not_sneaked_past_by_header(self) -> None:
        # Header claims 10 bytes but the stream really inflates to 1000 bytes.
        f = make_lying_size_pack(b"Z" * 1000, 10)
        data = PackData("test.pack", file=f)
        with self.assertRaises(PackLimitExceeded) as cm:
            list(
                PackIndexer.for_pack_data(
                    data, limits=PackReceiveLimits(max_object_size=100)
                )
            )
        # We stop on the actual byte that crosses the budget (101), never
        # exposing the oversized object.
        self.assertEqual(101, cm.exception.actual)
        self.assertEqual(0, cm.exception.entry_index)

    def test_lying_header_is_format_error_without_budget(self) -> None:
        # Without a budget this must still be reported as corruption, not
        # silently accepted.
        f = make_lying_size_pack(b"Z" * 1000, 10)
        data = PackData("test.pack", file=f)
        with self.assertRaises(zlib.error):
            list(PackIndexer.for_pack_data(data))

    def test_delta_resolved_object_size(self) -> None:
        # Base is 600 bytes (fits), the delta payload is small, but the
        # resolved object is 1200 bytes and crosses the 1000-byte budget.
        spec = [(Blob.type_num, b"a" * 600), (OFS_DELTA, (0, b"a" * 1200))]
        with self.assertRaises(PackLimitExceeded) as cm:
            self._index(spec, PackReceiveLimits(max_object_size=1000))
        exc = cm.exception
        self.assertEqual("max_object_size", exc.limit_name)
        self.assertEqual(1000, exc.limit)
        self.assertGreater(exc.actual, 1000)
        self.assertEqual("object", exc.subject)
        self.assertEqual(1, exc.entry_index)

    def test_delta_resolved_exact_limit_accepted(self) -> None:
        spec = [(Blob.type_num, b"a" * 600), (OFS_DELTA, (0, b"a" * 1200))]
        self.assertEqual(
            2, len(self._index(spec, PackReceiveLimits(max_object_size=1200)))
        )

    # -- total size limit -----------------------------------------------------

    def test_total_size_exact_limit_accepted(self) -> None:
        spec = [(Blob.type_num, b"x" * 1000), (Blob.type_num, b"y" * 1000)]
        self.assertEqual(
            2, len(self._index(spec, PackReceiveLimits(max_total_size=2000)))
        )

    def test_total_size_exceeded(self) -> None:
        spec = [(Blob.type_num, b"x" * 1000), (Blob.type_num, b"y" * 1000)]
        exc = self.assertLimits(
            spec, PackReceiveLimits(max_total_size=1999), "max_total_size", 2000
        )
        self.assertEqual(1, exc.entry_index)

    def test_total_counts_duplicate_objects(self) -> None:
        spec = [(Blob.type_num, b"dup" * 10), (Blob.type_num, b"dup" * 10)]
        self.assertEqual(
            2, len(self._index(spec, PackReceiveLimits(max_total_size=60)))
        )
        self.assertLimits(
            spec, PackReceiveLimits(max_total_size=59), "max_total_size", 60
        )

    def test_borrowed_base_not_counted_in_total(self) -> None:
        store = MemoryObjectStore()
        base = Blob.from_string(b"b" * 1000)
        store.add_object(base)
        # Only the 15-byte resolved object is contributed by the pack.
        spec = [(REF_DELTA, (base.id, b"more yummy data"))]
        self.assertEqual(
            1, len(self._index(spec, PackReceiveLimits(max_total_size=15), store=store))
        )

    def test_borrowed_base_still_subject_to_object_size(self) -> None:
        store = MemoryObjectStore()
        base = Blob.from_string(b"b" * 1000)
        store.add_object(base)
        spec = [(REF_DELTA, (base.id, b"more yummy data"))]
        exc = self.assertLimits(
            spec,
            PackReceiveLimits(max_object_size=999),
            "max_object_size",
            1000,
            store=store,
        )
        self.assertEqual(0, exc.entry_index)

    # -- delta depth limit ----------------------------------------------------

    def test_delta_depth_exact_limit_accepted(self) -> None:
        spec = [
            (Blob.type_num, b"a" * 100),
            (OFS_DELTA, (0, b"a" * 99)),
            (OFS_DELTA, (1, b"a" * 98)),
        ]
        self.assertEqual(
            3, len(self._index(spec, PackReceiveLimits(max_delta_depth=2)))
        )

    def test_delta_depth_exceeded(self) -> None:
        spec = [
            (Blob.type_num, b"a" * 100),
            (OFS_DELTA, (0, b"a" * 99)),
            (OFS_DELTA, (1, b"a" * 98)),
        ]
        exc = self.assertLimits(
            spec, PackReceiveLimits(max_delta_depth=1), "max_delta_depth", 2
        )
        self.assertEqual(2, exc.entry_index)

    def test_delta_depth_zero_rejects_any_delta(self) -> None:
        spec = [(Blob.type_num, b"a" * 100), (OFS_DELTA, (0, b"a" * 99))]
        self.assertLimits(
            spec, PackReceiveLimits(max_delta_depth=0), "max_delta_depth", 1
        )

    def test_forward_reference_depth_counted(self) -> None:
        # Entry 0 depends (via a forward REF) on entry 1 which depends on
        # entry 2 which depends on the full entry 3: depth 3.
        spec = [
            (REF_DELTA, (1, b"A" * 400)),
            (REF_DELTA, (2, b"B" * 400)),
            (REF_DELTA, (3, b"C" * 400)),
            (Blob.type_num, b"D" * 400),
        ]
        self.assertLimits(
            spec, PackReceiveLimits(max_delta_depth=2), "max_delta_depth", 3
        )
        self.assertEqual(
            4, len(self._index(spec, PackReceiveLimits(max_delta_depth=3)))
        )

    def test_shared_base_depth_counted(self) -> None:
        # Two deltas both based on the same root: each has depth 1.
        spec = [
            (Blob.type_num, b"q" * 100),
            (OFS_DELTA, (0, b"q" * 90)),
            (OFS_DELTA, (0, b"q" * 80)),
        ]
        self.assertEqual(
            3, len(self._index(spec, PackReceiveLimits(max_delta_depth=1)))
        )
        self.assertLimits(
            spec, PackReceiveLimits(max_delta_depth=0), "max_delta_depth", 1
        )

    def test_external_base_is_depth_zero(self) -> None:
        store = MemoryObjectStore()
        base = Blob.from_string(b"b" * 100)
        store.add_object(base)
        spec = [(REF_DELTA, (base.id, b"b" * 50))]
        self.assertEqual(
            1, len(self._index(spec, PackReceiveLimits(max_delta_depth=1), store=store))
        )

    def test_deep_chain_accepted_when_budget_allows(self) -> None:
        spec = [(Blob.type_num, b"a" * 1000)]
        for i in range(50):
            spec.append((OFS_DELTA, (i, b"a" * (1000 - i))))
        self.assertEqual(
            51, len(self._index(spec, PackReceiveLimits(max_delta_depth=50)))
        )

    def test_wide_fanout_accepted_when_budget_allows(self) -> None:
        spec = [(Blob.type_num, b"r" * 500)]
        spec.extend((OFS_DELTA, (0, b"r" * (500 - i))) for i in range(100))
        total = 500 + sum(500 - i for i in range(100))
        self.assertEqual(
            101,
            len(
                self._index(
                    spec,
                    PackReceiveLimits(max_delta_depth=1, max_total_size=total),
                )
            ),
        )

    # -- no budget keeps old behaviour ---------------------------------------

    def test_no_limits_accepts_everything(self) -> None:
        spec = [
            (Blob.type_num, b"a" * 1000),
            (OFS_DELTA, (0, b"a" * 999)),
            (OFS_DELTA, (1, b"a" * 998)),
        ]
        self.assertEqual(3, len(self._index(spec, None)))

    def test_budget_sufficient_yields_same_objects(self) -> None:
        spec = [
            (Blob.type_num, b"a" * 100),
            (OFS_DELTA, (0, b"a" * 90)),
            (REF_DELTA, (1, b"a" * 80)),
        ]
        plain = self._index(spec, None)
        budgeted = self._index(
            spec,
            PackReceiveLimits(
                max_object_size=10**9,
                max_total_size=10**9,
                max_delta_depth=10**9,
            ),
        )
        self.assertEqual(plain, budgeted)


class ReadZlibChunksLimitTests(TestCase):
    """Bounds enforced while inflating a single stream."""

    def test_exact_limit_accepted(self) -> None:
        data = b"x" * 1000
        comp = zlib.compress(data) + b"TRAILER"
        pos = 0

        def read(n):
            nonlocal pos
            chunk = comp[pos : pos + n]
            pos += len(chunk)
            return chunk

        unpacked = UnpackedObject(Blob.type_num, decomp_len=len(data), crc32=0)
        read_zlib_chunks(read, unpacked, max_size=len(data))
        self.assertEqual(data, b"".join(unpacked.decomp_chunks))

    def test_over_limit_stops_before_overflow(self) -> None:
        data = b"x" * 1000
        comp = zlib.compress(data) + b"TRAILER"

        for buffer_size in (1, 7, 64, 4096, 65536):
            pos = 0

            def read(n):
                nonlocal pos
                chunk = comp[pos : pos + n]
                pos += len(chunk)
                return chunk

            unpacked = UnpackedObject(Blob.type_num, decomp_len=len(data), crc32=0)
            with self.assertRaises(PackLimitExceeded) as cm:
                read_zlib_chunks(read, unpacked, buffer_size=buffer_size, max_size=999)
            self.assertEqual("max_object_size", cm.exception.limit_name)
            self.assertGreater(cm.exception.actual, 999)
            # Nothing past the budget was exposed to the caller.
            self.assertLessEqual(sum(map(len, unpacked.decomp_chunks)), 1000)

    def test_no_limit_matches_unlimited(self) -> None:
        data = b"y" * 5000
        comp = zlib.compress(data) + b"TAIL"

        def make_read():
            pos = 0

            def read(n):
                nonlocal pos
                chunk = comp[pos : pos + n]
                pos += len(chunk)
                return chunk

            return read

        unpacked = UnpackedObject(Blob.type_num, decomp_len=len(data), crc32=0)
        read_zlib_chunks(make_read(), unpacked)
        self.assertEqual(data, b"".join(unpacked.decomp_chunks))


class ApplyDeltaLimitTests(TestCase):
    def test_dest_size_over_limit_rejected_early(self) -> None:
        base = b"a" * 100
        delta = list(__import__("dulwich.pack", fromlist=["create_delta"]).create_delta(
            base, b"a" * 1000
        ))
        with self.assertRaises(PackLimitExceeded) as cm:
            apply_delta(base, delta, max_size=500)
        self.assertEqual("max_object_size", cm.exception.limit_name)
        self.assertGreater(cm.exception.actual, 500)

    def test_dest_size_exact_limit_accepted(self) -> None:
        from dulwich.pack import create_delta

        base = b"a" * 100
        delta = list(create_delta(base, b"a" * 1000))
        self.assertEqual(b"a" * 1000, b"".join(apply_delta(base, delta, max_size=1000)))

    def test_no_limit_preserves_behaviour(self) -> None:
        from dulwich.pack import create_delta

        base = b"b" * 50
        target = b"b" * 40 + b"c" * 10
        delta = list(create_delta(base, target))
        self.assertEqual(target, b"".join(apply_delta(base, delta)))


class DiskObjectStoreLimitTests(TestCase):
    def setUp(self) -> None:
        TestCase.setUp(self)
        self.store_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.store_dir)
        self.store = DiskObjectStore.init(self.store_dir)
        self.addCleanup(self.store.close)
        self.base = Blob.from_string(b"yummy data")
        self.store.add_object(self.base)

    def _state(self):
        packs = set(os.listdir(self.store.pack_dir))
        loose = set()
        for name in os.listdir(self.store.path):
            if len(name) == 2:
                loose.update(os.listdir(os.path.join(self.store.path, name)))
        tmp = {n for n in os.listdir(self.store.path) if n.startswith("tmp_pack_")}
        return packs, loose, tmp

    def _thin_pack_stream(self, new_data=b"more yummy data"):
        f = BytesIO()
        build_pack(
            f,
            [(REF_DELTA, (self.base.id, new_data))],
            store=self.store,
        )
        f.seek(0)
        return f

    def test_thin_pack_without_limits(self) -> None:
        pack = self.store.add_thin_pack(self._thin_pack_stream().read, None)
        self.assertEqual(2, len(pack))

    def test_thin_pack_within_budget(self) -> None:
        pack = self.store.add_thin_pack(
            self._thin_pack_stream().read,
            None,
            limits=PackReceiveLimits(max_object_size=10**6, max_total_size=10**6),
        )
        self.assertEqual(2, len(pack))
        self.assertTrue(self.store.contains_packed(self.base.id))

    def test_thin_pack_over_budget_leaves_store_untouched(self) -> None:
        before = self._state()
        f = self._thin_pack_stream()
        with self.assertRaises(PackLimitExceeded):
            self.store.add_thin_pack(
                f.read, None, limits=PackReceiveLimits(max_object_size=5)
            )
        after = self._state()
        self.assertEqual(before, after)
        self.assertFalse(self.store.contains_packed(self.base.id))
        # The base was loose and must remain loose and readable.
        self.assertTrue(self.store.contains_loose(self.base.id))

    def test_thin_pack_budget_counts_only_new_objects(self) -> None:
        # The borrowed base is 10 bytes; the new object is 15. A 15-byte total
        # budget must succeed.
        pack = self.store.add_thin_pack(
            self._thin_pack_stream().read,
            None,
            limits=PackReceiveLimits(max_total_size=15),
        )
        self.assertEqual(2, len(pack))

    def test_thin_pack_checksum_failure_cleans_up(self) -> None:
        payload = self._thin_pack_stream().getvalue()
        corrupt = payload[:-20] + b"\x00" * 20
        before = self._state()
        with self.assertRaises(ChecksumMismatch):
            self.store.add_thin_pack(BytesIO(corrupt).read, None)
        after = self._state()
        self.assertEqual(before, after)
        self.assertEqual(set(), after[2])  # no temp file left behind

    def test_thin_pack_truncation_cleans_up(self) -> None:
        payload = self._thin_pack_stream().getvalue()
        truncated = payload[:20]
        before = self._state()
        with self.assertRaises(Exception):
            self.store.add_thin_pack(BytesIO(truncated).read, None)
        after = self._state()
        self.assertEqual(before, after)
        self.assertEqual(set(), after[2])

    def test_add_pack_data_within_budget(self) -> None:
        blob = Blob.from_string(b"z" * 100)
        from dulwich.pack import full_unpacked_object

        self.store.add_pack_data(
            1,
            iter([full_unpacked_object(blob)]),
            limits=PackReceiveLimits(max_object_size=200),
        )
        self.assertTrue(self.store.contains_packed(blob.id))

    def test_add_pack_data_over_budget(self) -> None:
        blob = Blob.from_string(b"z" * 100)
        from dulwich.pack import full_unpacked_object

        before = self._state()
        with self.assertRaises(PackLimitExceeded):
            self.store.add_pack_data(
                1,
                iter([full_unpacked_object(blob)]),
                limits=PackReceiveLimits(max_object_size=50),
            )
        self.assertEqual(before, self._state())

    def test_add_pack_over_budget_during_commit(self) -> None:
        from dulwich.pack import write_pack_objects

        blob = Blob.from_string(b"z" * 100)
        before = self._state()
        f, commit, abort = self.store.add_pack(
            limits=PackReceiveLimits(max_object_size=50)
        )
        write_pack_objects(f.write, [(blob, None)])
        with self.assertRaises(PackLimitExceeded):
            commit()
        after = self._state()
        self.assertEqual(before[0], after[0])  # no new final pack
        self.assertEqual(set(), after[2])  # no temp file left behind
        self.assertFalse(self.store.contains_packed(blob.id))

    def test_add_pack_within_budget(self) -> None:
        from dulwich.pack import write_pack_objects

        blob = Blob.from_string(b"z" * 100)
        f, commit, abort = self.store.add_pack(
            limits=PackReceiveLimits(max_object_size=200)
        )
        write_pack_objects(f.write, [(blob, None)])
        pack = commit()
        self.assertIsNotNone(pack)
        self.assertTrue(self.store.contains_packed(blob.id))


class MemoryObjectStoreLimitTests(TestCase):
    def setUp(self) -> None:
        TestCase.setUp(self)
        self.store = MemoryObjectStore()
        self.base = Blob.from_string(b"yummy data")
        self.store.add_object(self.base)

    def _thin_pack_stream(self):
        f = BytesIO()
        build_pack(
            f, [(REF_DELTA, (self.base.id, b"more yummy data"))], store=self.store
        )
        f.seek(0)
        return f

    def test_thin_pack_within_budget(self) -> None:
        self.store.add_thin_pack(
            self._thin_pack_stream().read,
            None,
            limits=PackReceiveLimits(max_object_size=10**6),
        )
        self.assertEqual(2, len(list(self.store)))

    def test_thin_pack_over_budget_leaves_store_untouched(self) -> None:
        before = set(self.store)
        with self.assertRaises(PackLimitExceeded):
            self.store.add_thin_pack(
                self._thin_pack_stream().read,
                None,
                limits=PackReceiveLimits(max_object_size=5),
            )
        self.assertEqual(before, set(self.store))


class ClientFetchLimitTests(TestCase):
    def setUp(self) -> None:
        TestCase.setUp(self)
        self.src_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.src_dir)
        self.src = Repo.init(self.src_dir, mkdir=False)
        self.addCleanup(self.src.close)
        blob = Blob.from_string(b"hello world\n" * 1000)
        self.src.object_store.add_object(blob)
        tree = Tree()
        tree.add(b"file.txt", 0o100644, blob.id)
        self.src.object_store.add_object(tree)
        commit = make_commit(tree=tree.id)
        self.src.object_store.add_object(commit)
        self.src.refs[b"refs/heads/master"] = commit.id
        self.src.refs[b"HEAD"] = commit.id
        self.commit = commit

    def _target(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        target = Repo.init(d, mkdir=False)
        self.addCleanup(target.close)
        return target

    def _snapshot(self, repo):
        return (
            dict(repo.get_refs()),
            set(repo.get_shallow()),
            {sha: repo.object_store.get_raw(sha) for sha in repo.object_store},
        )

    def test_fetch_rejected_leaves_target_untouched(self) -> None:
        target = self._target()
        before = self._snapshot(target)
        with self.assertRaises(PackLimitExceeded):
            LocalGitClient().fetch(
                self.src.path,
                target,
                limits=PackReceiveLimits(max_object_size=10),
            )
        self.assertEqual(before, self._snapshot(target))

    def test_fetch_within_budget(self) -> None:
        target = self._target()
        result = LocalGitClient().fetch(
            self.src.path,
            target,
            limits=PackReceiveLimits(
                max_object_size=10**6, max_total_size=10**6, max_delta_depth=10**6
            ),
        )
        self.assertEqual(self.src.get_refs(), result.refs)
        for sha in self.src.object_store:
            self.assertIn(sha, target.object_store)

    def test_fetch_without_budget(self) -> None:
        target = self._target()
        LocalGitClient().fetch(self.src.path, target)
        self.assertEqual(set(self.src.object_store), set(target.object_store))

    def test_fetch_budget_yields_identical_objects(self) -> None:
        plain_target = self._target()
        budgeted_target = self._target()
        LocalGitClient().fetch(self.src.path, plain_target)
        LocalGitClient().fetch(
            self.src.path,
            budgeted_target,
            limits=PackReceiveLimits(
                max_object_size=10**6, max_total_size=10**6, max_delta_depth=10**6
            ),
        )
        plain = {
            sha: plain_target.object_store.get_raw(sha)
            for sha in plain_target.object_store
        }
        budgeted = {
            sha: budgeted_target.object_store.get_raw(sha)
            for sha in budgeted_target.object_store
        }
        self.assertEqual(plain, budgeted)


class PackLimitErrorTests(TestCase):
    def test_error_distinguishes_budget_from_corruption(self) -> None:
        exc = PackLimitExceeded(
            "max_total_size", 100, 150, object_offset=42, entry_index=3
        )
        self.assertEqual("max_total_size", exc.limit_name)
        self.assertEqual(100, exc.limit)
        self.assertEqual(150, exc.actual)
        self.assertEqual(42, exc.object_offset)
        self.assertEqual(3, exc.entry_index)
        self.assertIn("max_total_size", str(exc))
        self.assertIn("150", str(exc))
        self.assertIn("entry 3", str(exc))
        self.assertNotIsInstance(exc, ChecksumMismatch)

    def test_is_enabled(self) -> None:
        self.assertFalse(PackReceiveLimits().is_enabled)
        self.assertTrue(PackReceiveLimits(max_object_size=1).is_enabled)
        self.assertTrue(PackReceiveLimits(max_total_size=1).is_enabled)
        self.assertTrue(PackReceiveLimits(max_delta_depth=1).is_enabled)


class PackObjectRoundTripTests(TestCase):
    """A budget sufficient for the pack must not change the imported objects."""

    def test_pack_contents_identical(self) -> None:
        store = MemoryObjectStore()
        blob = Blob.from_string(b"data " * 200)
        store.add_object(blob)
        f = BytesIO()
        build_pack(f, [(REF_DELTA, (blob.id, b"data " * 199))], store=store)
        f.seek(0)
        raw = f.getvalue()

        def inflate(limits):
            data = PackData("test.pack", file=BytesIO(raw))
            return list(
                PackIndexer.for_pack_data(
                    data, resolve_ext_ref=store.get_raw, limits=limits
                )
            )

        plain = inflate(None)
        budgeted = inflate(
            PackReceiveLimits(
                max_object_size=10**9, max_total_size=10**9, max_delta_depth=10**9
            )
        )
        self.assertEqual(plain, budgeted)
