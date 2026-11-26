# History redaction export

Dulwich 0.22.8 includes an optional local-clone/export mode that rewrites
history while removing every tree entry that points at one of the supplied
sensitive blob IDs.

The supported input is a complete, static, SHA-1 local repository: unsigned
commits and tags, no submodules, and annotated tags ultimately point to
commits. Both loose-object and pack-backed source stores are supported.

## Command line

Clone only the references intended for delivery (in redaction mode the
default is a bare deliverable; pass `--no-bare` if you also want a checkout):

```sh
dulwich clone \
  --redact-blob 0123456789abcdef0123456789abcdef01234567 \
  --redact-ref main \
  --redact-ref v1.0 \
  /path/to/source \
  /path/to/new-bare.git
```

Repeat `--redact-blob` for multiple sensitive blob IDs. `--redact-ref` may be
a branch, lightweight tag, or annotated/nested-annotated tag. If no ref is
given, all local `refs/heads/*` and `refs/tags/*` are delivered.

There is also a dedicated export command. Its four positional form follows
the repository, reference, blob ID, output-directory order:

```sh
dulwich redact /path/to/source main BLOB_ID /path/to/output.git
```

Equivalent explicit options are:

```sh
dulwich redact \
  --source /path/to/source \
  --ref main \
  --blob BLOB_ID \
  --output /path/to/output.git
```

Aliases include `dulwich redact-history`, `dulwich filter-history`, and
`dulwich strip-blobs`.

## Python / porcelain API

```python
from dulwich.porcelain import clone, redact_history

# Description-oriented positional order:
repo = redact_history(
    "/path/to/source",
    ["main", "v1.0", "v2.0-nested"],
    ["0123456789abcdef0123456789abcdef01234567"],
    "/path/that/does/not/exist.git",
)

# Existing clone API:
repo = clone(
    "/path/to/source",
    "/path/that/does/not/exist.git",
    bare=True,
    redact_blob_ids=[b"0123..."],
    redact_refs=["main", "v1.0"],
)
```

`Repo.clone(..., redact_blob_ids=..., redact_refs=...)` is also supported.

The porcelain-compatible `export_redacted_history(source, output_dir,
blob_ids, refs=...)` order is available, and the same function also accepts
the description order `(source, refs, blob_ids, output_dir)`.

## Semantics and object-store guarantee

* Every commit reachable from the selected references is visited.
* Every tree is traversed recursively. Any entry whose SHA is in the sensitive
  blob-ID set is omitted, regardless of its path or how many copies exist.
* Other names, modes, and blob bytes are unchanged; unchanged blobs are copied
  verbatim.
* Every selected original commit has a mapped rewritten commit. Commits that
  become empty after redaction are retained. Parent order and merge parent
  lists are mapped edge-for-edge.
* Branch and lightweight-tag references use the mapped commit. Annotated tags,
  including chains of nested annotated tags, are rewritten with the same
  tagger, time, name, and message and point to the mapped target object.
* The target is a newly initialised directory. No source pack or object
  directory is copied wholesale.

Shared commits, trees, and tags are memoised by their original SHA. The commit
graph is gathered iteratively and processed parent-before-child; trees are
processed bottom-up. Thus a shared tree or commit is rewritten once even when
it occurs in many branches or merges. Unchanged blobs are also copied once.
This avoids repeated work proportional to the number of ref paths that mention
the same object.

Objects are written to the target when their rewritten form is first created,
before the commit/tag/ref that depends on them. At the end, Dulwich enumerates
the physical target object store and compares it with an independent graph
traversal from the written delivery references. It also checks that:

* every reachable object is physically present;
* there are no extra physical objects;
* no sensitive blob ID is present;
* no old commit/tree/tag ID that was replaced by a different rewritten ID is
  present.

This exact-set check would fail for an implementation that first copied the
whole source object database and only moved references.

## Tests and demo

From a source checkout:

```sh
PYTHONPATH="$PWD" python3 -m unittest tests.test_history_redaction -v
PYTHONPATH="$PWD" python3 examples/redact_history_demo.py
```

The demo creates its own complete local history, including duplicate sensitive
paths, a merge, an empty-after-redaction commit, an unrelated branch,
lightweight and nested annotated tags, then exports both loose and packed
variants and invokes the CLI.

With pytest installed:

```sh
pytest -q tests/test_history_redaction.py
```

## Offline use after dependency preparation

On a networked preparation machine:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip wheel
# PURE=1 avoids the optional Rust extensions; the pure-Python implementation
# supports all redaction functionality.
PURE=1 pip wheel -w wheelhouse . pytest
```

Copy the repository and `wheelhouse/` to the disconnected machine, then as a
normal user:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install --no-index --find-links wheelhouse dulwich pytest
pytest -q tests/test_history_redaction.py
python examples/redact_history_demo.py
dulwich redact --help
```

The export itself only reads the local source repository and writes the local
output directory; it does not fetch from the network.
