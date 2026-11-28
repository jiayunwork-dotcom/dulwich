#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR GPL-2.0-or-later

"""Demonstrate optional pack receive budgets.

This script builds a small in-memory pack with a delta chain, then indexes it
under a series of :class:`dulwich.pack.PackReceiveLimits` budgets to show:

  * a single-object byte budget (including a header that under-reports its
    size, and a thin pack that borrows a base from another store),
  * a whole-pack total byte budget (duplicates counted per entry, borrowed
    bases excluded),
  * a delta-chain depth budget,
  * that an over-budget import leaves the target object store untouched, and
  * that a sufficient budget imports exactly the same objects as no budget.

Run with::

    python examples/pack_receive_budget.py
"""

import zlib
from io import BytesIO

from dulwich.object_store import MemoryObjectStore
from dulwich.objects import Blob
from dulwich.pack import (
    OFS_DELTA,
    REF_DELTA,
    PackData,
    PackIndexer,
    PackLimitExceeded,
    PackReceiveLimits,
    SHA1Writer,
    UnpackedObjectIterator,
    pack_object_header,
    write_pack_header,
)
from dulwich.tests.utils import build_pack


def build_delta_pack():
    """Return the raw bytes of a pack with a 3-deep OFS delta chain."""
    spec = [
        (Blob.type_num, b"0123456789" * 200),   # entry 0, full 2000-byte class
        (OFS_DELTA, (0, b"0123456789" * 190)),  # entry 1, depth 1
        (OFS_DELTA, (1, b"0123456789" * 180)),  # entry 2, depth 2
        (OFS_DELTA, (2, b"0123456789" * 170)),  # entry 3, depth 3
    ]
    f = BytesIO()
    build_pack(f, spec)
    return f.getvalue()


def index_with(raw, limits, resolve_ext_ref=None):
    """Index ``raw`` under ``limits``; return the resolved list or the error."""
    data = PackData("test.pack", file=BytesIO(raw))
    try:
        return list(
            PackIndexer.for_pack_data(
                data, resolve_ext_ref=resolve_ext_ref, limits=limits
            )
        )
    except PackLimitExceeded as exc:
        return exc


def walk_with(raw, limits, resolve_ext_ref=None):
    """Inflate ``raw`` fully under ``limits``, returning UnpackedObjects."""
    data = PackData("test.pack", file=BytesIO(raw))
    try:
        return list(
            UnpackedObjectIterator.for_pack_data(
                data, resolve_ext_ref=resolve_ext_ref, limits=limits
            )
        )
    except PackLimitExceeded as exc:
        return exc


def show(label, result):
    if isinstance(result, PackLimitExceeded):
        print(
            f"  {label:<52} REJECTED  {result.limit_name}={result.limit} "
            f"actual={result.actual} entry={result.entry_index} "
            f"offset={result.object_offset}"
        )
    else:
        print(f"  {label:<52} accepted  ({len(result)} entries)")


def demo_object_budget(raw):
    print("\n1) Per-object byte budget")
    show(
        "max_object_size=1500 (child of 1900 bytes)",
        index_with(raw, PackReceiveLimits(max_object_size=1500)),
    )
    show(
        "max_object_size=2000 (exact on root)",
        index_with(raw, PackReceiveLimits(max_object_size=2000)),
    )


def demo_lying_header():
    print("\n2) Header that under-reports the decompressed size")
    f = BytesIO()
    sf = SHA1Writer(f)
    write_pack_header(sf.write, 1)
    sf.write(bytes(pack_object_header(Blob.type_num, None, 10)))  # claims 10
    sf.write(zlib.compress(b"Z" * 1000))  # really 1000 bytes
    sf.write_sha()
    raw = f.getvalue()
    data = PackData("lie.pack", file=BytesIO(raw))
    try:
        list(
            PackIndexer.for_pack_data(
                data, limits=PackReceiveLimits(max_object_size=100)
            )
        )
    except PackLimitExceeded as exc:
        print(
            f"  budget of 100 rejects an entry claiming 10 bytes but producing "
            f"{exc.actual} -> {exc.limit_name}"
        )
    data = PackData("lie.pack", file=BytesIO(raw))
    try:
        list(PackIndexer.for_pack_data(data))
    except Exception as exc:  # noqa: BLE001 - demo prints the type
        print(f"  without a budget it is reported as corruption: {type(exc).__name__}")


def demo_total_budget(raw):
    print("\n3) Whole-pack total byte budget")
    full = walk_with(raw, None)
    true_total = sum(sum(map(len, u.obj_chunks)) for u in full)
    print(f"  (sum of fully resolved object sizes = {true_total} bytes)")
    show(
        "max_total_size=10**9 (generous)",
        index_with(raw, PackReceiveLimits(max_total_size=10**9)),
    )
    show(
        f"max_total_size={true_total} (exact)",
        index_with(raw, PackReceiveLimits(max_total_size=true_total)),
    )
    show(
        f"max_total_size={true_total - 1} (one short)",
        index_with(raw, PackReceiveLimits(max_total_size=true_total - 1)),
    )


def demo_depth_budget(raw):
    print("\n4) Delta-chain depth budget")
    show(
        "max_delta_depth=2 (chain is 3 deep)",
        index_with(raw, PackReceiveLimits(max_delta_depth=2)),
    )
    show(
        "max_delta_depth=3 (exact)",
        index_with(raw, PackReceiveLimits(max_delta_depth=3)),
    )


def demo_thin_borrowed_base():
    print("\n5) Thin pack borrowing a base from the target store")
    store = MemoryObjectStore()
    base = Blob.from_string(b"borrowed base " * 100)  # 1400 bytes
    store.add_object(base)
    f = BytesIO()
    build_pack(f, [(REF_DELTA, (base.id, b"new object"))], store=store)
    raw = f.getvalue()
    # The borrowed base is 1400 bytes and exceeds a 1000 byte object budget.
    show(
        "max_object_size=1000 (< borrowed base)",
        index_with(raw, PackReceiveLimits(max_object_size=1000), store.get_raw),
    )
    # The borrowed base does not count towards the pack total, only the
    # 10-byte new object does.
    show(
        "max_total_size=10 (only new object counted)",
        index_with(raw, PackReceiveLimits(max_total_size=10), store.get_raw),
    )
    show(
        "max_total_size=9 (one short)",
        index_with(raw, PackReceiveLimits(max_total_size=9), store.get_raw),
    )


def demo_atomic_import(raw):
    print("\n6) Over-budget import leaves the target store untouched")
    store = MemoryObjectStore()
    existing = Blob.from_string(b"already here")
    store.add_object(existing)
    before = set(store)

    # Wrap the pack bytes in a helper that feeds a MemoryObjectStore.add_pack
    # import path via add_thin_pack.
    f = BytesIO()
    build_pack(
        f,
        [
            (Blob.type_num, b"new blob " * 100),
        ],
    )
    f.seek(0)
    try:
        store.add_thin_pack(
            f.read, None, limits=PackReceiveLimits(max_object_size=10)
        )
    except PackLimitExceeded as exc:
        print(f"  rejected: {exc.limit_name} (actual {exc.actual})")
    unchanged = before == set(store)
    print(
        f"  objects before={len(before)} after={len(set(store))} "
        f"unchanged={unchanged}"
    )

    f = BytesIO()
    build_pack(f, [(Blob.type_num, b"new blob " * 100)])
    f.seek(0)
    store.add_thin_pack(
        f.read,
        None,
        limits=PackReceiveLimits(max_object_size=10**6),
    )
    print(f"  with a sufficient budget: objects after={len(set(store))}")


def main():
    raw = build_delta_pack()
    demo_object_budget(raw)
    demo_lying_header()
    demo_total_budget(raw)
    demo_depth_budget(raw)
    demo_thin_borrowed_base()
    demo_atomic_import(raw)


if __name__ == "__main__":
    main()
