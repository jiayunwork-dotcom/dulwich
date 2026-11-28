Pack receive budgets
=====================

Git packs are small on the wire but can expand to a very large amount of
object data, especially through multi-level deltas and thin packs that borrow
base objects from the target repository. When accepting packs from untrusted
sources it is useful to bound how much data the receiver is willing to expand.

Dulwich exposes an optional :class:`dulwich.pack.PackReceiveLimits` budget:

.. code-block:: python

    from dulwich.pack import PackReceiveLimits

    limits = PackReceiveLimits(
        max_object_size=64 * 1024 * 1024,   # per entry / resolved object
        max_total_size=512 * 1024 * 1024,   # whole pack
        max_delta_depth=50,                 # delta chain length
    )
    client.fetch(url, target, limits=limits)

All three limits are optional and inclusive: a pack that uses exactly the
limit is accepted; anything above it is rejected. Leaving ``limits`` out (or
passing ``None``) preserves the previous behaviour exactly.

Semantics
---------

``max_object_size``
    Bounds the number of bytes produced when inflating a single pack entry,
    *and* the size of a single fully delta-resolved object. Thin-pack bases
    borrowed from the target object store are also checked. The bound is
    enforced against bytes actually produced, so a bogus (too small) size in
    the pack entry header cannot be used to sneak past it.

``max_total_size``
    Bounds the sum of the sizes of every fully resolved object contributed by
    the pack. Each pack entry counts once, even if it resolves to an object
    that already exists in the store; objects borrowed from outside the pack
    are *not* counted.

``max_delta_depth``
    Bounds the delta chain depth. Entries stored as complete objects and
    external bases have depth 0; every ``OFS_DELTA``/``REF_DELTA`` link adds
    one. Forward references (a delta that refers to a base occurring later in
    the pack) and shared bases (several deltas based on the same object) are
    followed and counted.

A violated limit raises :class:`dulwich.pack.PackLimitExceeded`, which carries
the offending ``limit_name``, the configured ``limit``, the measured
``actual`` value and the pack location (``entry_index`` and ``object_offset``).
Malformed data is *not* reported this way; it continues to raise the usual
``zlib.error`` / ``ChecksumMismatch`` / ``ApplyDeltaError`` / ``UnresolvedDeltas``
exceptions, so callers can distinguish "budget exhausted" from "corrupt pack".

Where the budget is enforced
----------------------------

The budget is applied by the shared decoding machinery, so every import path
uses the same decision:

* :meth:`dulwich.pack.PackData.iter_unpacked` and
  :class:`dulwich.pack.PackStreamReader` (used while copying a thin pack off
  the wire) apply the per-entry inflation bound as bytes are produced.
* :class:`dulwich.pack.DeltaChainIterator` (and therefore
  :class:`dulwich.pack.PackIndexer` and :class:`dulwich.pack.PackInflater`)
  applies the object-size, total-size and delta-depth bounds while resolving
  deltas.
* :meth:`dulwich.object_store.DiskObjectStore.add_thin_pack`,
  :meth:`dulwich.object_store.DiskObjectStore.add_pack`,
  :meth:`dulwich.object_store.MemoryObjectStore.add_thin_pack`,
  :meth:`dulwich.object_store.MemoryObjectStore.add_pack_data`,
  :meth:`dulwich.repo.BaseRepo.fetch` and
  :meth:`dulwich.client.GitClient.fetch` accept and forward the same budget.

Atomicity
---------

When an import is rejected (or fails for any other reason such as a
truncated stream or bad checksum), the target is left as it was before the
call: no new objects become visible, references and the shallow file are
unchanged, and the temporary pack file is removed. This holds for serial
calls with a normally writable disk.

Memory and I/O characteristics
------------------------------

The budget itself is O(1) memory: it adds byte counters and a depth counter,
never buffering whole objects. Resolution reuses the existing delta-chain
algorithm, which inflates each pack entry exactly once during the initial
scan and once while following a chain, and keeps in memory only the objects on
the chain currently being resolved (peak memory proportional to the longest
delta chain's resolved content, plus the width of pending children at a base).
Nothing extra is spilled to disk: a received pack is still staged in a single
temporary file (for ``DiskObjectStore``) and read back with seeks; the budget
only adds a counter check per produced chunk. Duplicate objects are accounted
per pack entry because each entry is resolved exactly once, and borrowed bases
are checked but never added to the running total.
