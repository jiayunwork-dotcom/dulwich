#!/usr/bin/env python3
"""End-to-end demonstration of Dulwich history redaction export.

The script creates a complete local SHA-1 repository in a temporary directory,
including duplicate copies of one sensitive blob, a merge commit, a commit that
becomes empty after redaction, a lightweight tag and nested annotated tags.
It then exports a bare, redacted repository through both the Python API and the
command line and verifies the object closure.

Run from a source checkout with::

    PYTHONPATH=/path/to/dulwich python3 examples/redact_history_demo.py

After ``pip install .`` the PYTHONPATH assignment is unnecessary.  The demo
uses only local files and makes no network requests.
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

# Allow running directly from a source checkout without installation.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dulwich import porcelain  # noqa: E402
from dulwich.objects import Blob, Commit, Tag, Tree  # noqa: E402
from dulwich.redact import reachable_object_ids  # noqa: E402
from dulwich.repo import Repo  # noqa: E402


def add_blob(store, data: bytes) -> bytes:
    obj = Blob.from_string(data)
    store.add_object(obj)
    return obj.id


def add_tree(store, entries) -> bytes:
    obj = Tree()
    for name, mode, sha in entries:
        obj.add(name, mode, sha)
    store.add_object(obj)
    return obj.id


def add_commit(store, tree_id, parents, subject, timestamp) -> bytes:
    obj = Commit()
    obj.tree = tree_id
    obj.parents = list(parents)
    identity = b"Demo User <demo@example.invalid>"
    obj.author = identity
    obj.committer = identity
    obj.author_time = timestamp
    obj.commit_time = timestamp
    obj.author_timezone = 0
    obj.commit_timezone = 0
    obj.message = subject + b"\n"
    store.add_object(obj)
    return obj.id


def add_tag(store, name, cls, target, message, timestamp) -> bytes:
    obj = Tag()
    obj.name = name
    obj.object = (cls, target)
    obj.tagger = b"Release Bot <release@example.invalid>"
    obj.tag_time = timestamp
    obj.tag_timezone = 0
    obj.message = message
    store.add_object(obj)
    return obj.id


def flatten_files(store, tree_id, prefix=b""):
    files = {}
    for entry in store[tree_id].iteritems():
        path = prefix + entry.path
        if stat.S_ISDIR(entry.mode):
            files.update(flatten_files(store, entry.sha, path + b"/"))
        else:
            files[path] = (entry.mode, entry.sha)
    return files


def build_demo_repository(path: str):
    os.mkdir(path)
    repo = Repo.init(path)
    store = repo.object_store

    secret = add_blob(store, b"password=correct horse battery staple\n")
    public1 = add_blob(store, b"public version 1\n")
    public2 = add_blob(store, b"public version 2\n")
    runnable = add_blob(store, b"#!/bin/sh\necho public\n")
    link_blob = add_blob(store, b"public.txt")
    feature_blob = add_blob(store, b"feature\n")
    side_blob = add_blob(store, b"unrelated branch-only blob\n")

    secret_dir = add_tree(
        store, [(b"copied-secret", stat.S_IFREG | 0o644, secret)]
    )
    empty_dir = add_tree(store, [])

    tree1 = add_tree(
        store,
        [
            (b"public.txt", stat.S_IFREG | 0o644, public1),
            (b"secret.txt", stat.S_IFREG | 0o600, secret),
            (b"run.sh", stat.S_IFREG | 0o755, runnable),
            (b"public-link", stat.S_IFLNK, link_blob),
            (b"config", stat.S_IFDIR, secret_dir),
        ],
    )
    c1 = add_commit(store, tree1, [], b"initial", 1_700_000_000)

    tree2 = add_tree(
        store,
        [
            (b"public.txt", stat.S_IFREG | 0o644, public1),
            (b"secret.txt", stat.S_IFREG | 0o600, secret),
            (b"same-secret-other-name", stat.S_IFREG | 0o644, secret),
            (b"run.sh", stat.S_IFREG | 0o755, runnable),
            (b"public-link", stat.S_IFLNK, link_blob),
            (b"feature.txt", stat.S_IFREG | 0o644, feature_blob),
            (b"config", stat.S_IFDIR, secret_dir),
        ],
    )
    c2 = add_commit(store, tree2, [c1], b"feature with another copy", 1_700_000_100)

    tree3 = add_tree(
        store,
        [
            (b"public.txt", stat.S_IFREG | 0o644, public2),
            (b"secret.txt", stat.S_IFREG | 0o600, secret),
            (b"run.sh", stat.S_IFREG | 0o755, runnable),
            (b"public-link", stat.S_IFLNK, link_blob),
            (b"config", stat.S_IFDIR, secret_dir),
        ],
    )
    c3 = add_commit(store, tree3, [c1], b"public update", 1_700_000_200)

    merge_tree = add_tree(
        store,
        [
            (b"public.txt", stat.S_IFREG | 0o644, public2),
            (b"secret.txt", stat.S_IFREG | 0o600, secret),
            (b"same-secret-other-name", stat.S_IFREG | 0o644, secret),
            (b"run.sh", stat.S_IFREG | 0o755, runnable),
            (b"public-link", stat.S_IFLNK, link_blob),
            (b"feature.txt", stat.S_IFREG | 0o644, feature_blob),
            (b"config", stat.S_IFDIR, secret_dir),
        ],
    )
    c4 = add_commit(store, merge_tree, [c3, c2], b"merge feature", 1_700_000_300)

    clean_tree = add_tree(
        store,
        [
            (b"public.txt", stat.S_IFREG | 0o644, public2),
            (b"run.sh", stat.S_IFREG | 0o755, runnable),
            (b"public-link", stat.S_IFLNK, link_blob),
            (b"feature.txt", stat.S_IFREG | 0o644, feature_blob),
            (b"config", stat.S_IFDIR, empty_dir),
        ],
    )
    c5 = add_commit(store, clean_tree, [c4], b"delete secret from tip", 1_700_000_400)

    side_tree = add_tree(
        store,
        [
            (b"public.txt", stat.S_IFREG | 0o644, public1),
            (b"side-only.txt", stat.S_IFREG | 0o644, side_blob),
        ],
    )
    cside = add_commit(store, side_tree, [c1], b"unrelated side branch", 1_700_000_500)

    inner_tag = add_tag(store, b"v1.0-annotated", Commit, c2, b"inner tag\n", 1_700_000_600)
    outer_tag = add_tag(store, b"v2.0-nested", Tag, inner_tag, b"outer tag\n", 1_700_000_700)

    refs = {
        b"refs/heads/main": c5,
        b"refs/heads/unrelated": cside,
        b"refs/tags/v1.0-light": c2,
        b"refs/tags/v1.0": inner_tag,
        b"refs/tags/v2.0-nested": outer_tag,
    }
    for name, oid in refs.items():
        repo.refs[name] = oid
    repo.refs.set_symbolic_ref(b"HEAD", b"refs/heads/main")
    repo.close()

    return {
        "secret": secret,
        "commits": [c1, c2, c3, c4, c5],
        "side_commit": cside,
        "side_blob": side_blob,
        "inner_tag": inner_tag,
        "outer_tag": outer_tag,
        "refs": [
            b"refs/heads/main",
            b"refs/tags/v1.0-light",
            b"refs/tags/v1.0",
            b"refs/tags/v2.0-nested",
        ],
    }


def assert_delivery(source_path, output_path, info):
    source = Repo(source_path)
    target = Repo(output_path)
    try:
        report = target.redaction_report if hasattr(target, "redaction_report") else None
        # Reopen loses the transient report; use a fresh API return in main for
        # map checks.  Here verify the persisted repository directly.
        ref_ids = [target.refs[name] for name in info["refs"]]
        reachable = reachable_object_ids(target.object_store, ref_ids)
        stored = set(target.object_store)
        assert stored == reachable, (stored ^ reachable)
        assert info["secret"] not in stored
        assert info["side_commit"] not in stored
        assert info["side_blob"] not in stored
        assert b"refs/heads/unrelated" not in target.refs

        # Every file in every delivered commit must avoid the sensitive blob.
        for ref in info["refs"]:
            oid = target.refs[ref]
            obj = target.object_store[oid]
            if isinstance(obj, Tag):
                # Peel annotated/nested tags.
                while isinstance(obj, Tag):
                    _cls, oid = obj.object
                    obj = target.object_store[oid]
            commit = obj
            files = flatten_files(target.object_store, commit.tree)
            assert info["secret"] not in {sha for _mode, sha in files.values()}

        print(f"  verified {len(stored)} objects exactly match delivered refs")
        print("  no sensitive blob, side-branch object, or unrelated ref remains")
    finally:
        source.close()
        target.close()


def run_cli_clone(source, output, secret):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable,
        "-m",
        "dulwich",
        "clone",
        "--bare",
        "--redact-blob",
        secret.decode("ascii"),
        "--redact-ref",
        "main",
        source,
        output,
    ]
    subprocess.run(cmd, check=True, env=env, cwd=str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--workdir",
        help="Directory for generated repositories (default: temporary directory).",
    )
    args = parser.parse_args()

    if args.workdir:
        workdir = os.path.abspath(args.workdir)
        if os.path.exists(workdir):
            shutil.rmtree(workdir)
        os.makedirs(workdir)
        cleanup = False
    else:
        workdir = tempfile.mkdtemp(prefix="dulwich-redaction-demo-")
        cleanup = True

    try:
        source = os.path.join(workdir, "source")
        print(f"1. Generating local SHA-1 history in {source}")
        info = build_demo_repository(source)
        print(f"   sensitive blob id: {info['secret'].decode()}")

        loose_out = os.path.join(workdir, "delivery-loose.git")
        print(f"2. Porcelain export (loose source) -> {loose_out}")
        repo = porcelain.redact_history(
            source, info["refs"], [info["secret"]], loose_out
        )
        report = repo.redaction_report
        print(f"   rewrote {len(report.commit_map)} commits, "
              f"{len(report.tag_map)} annotated tags")
        for old_id, new_id in report.commit_map.items():
            old = repo.object_store[new_id]  # new commit is present
            print(f"   {old_id.decode()[:8]} -> {new_id.decode()[:8]}  "
                  f"{old.message.decode().strip()}")
        repo.close()
        assert_delivery(source, loose_out, info)

        print("3. Repacking source and exporting the same packed history")
        packed_source = os.path.join(workdir, "source-packed")
        shutil.copytree(source, packed_source)
        packed_repo = Repo(packed_source)
        try:
            packed_repo.object_store.repack()
            assert packed_repo.object_store.packs
        finally:
            packed_repo.close()
        packed_out = os.path.join(workdir, "delivery-packed.git")
        packed_export = porcelain.redact_history(
            packed_source, info["refs"], [info["secret"]], packed_out
        )
        assert packed_export.redaction_report.commit_map == report.commit_map
        packed_export.close()
        assert_delivery(packed_source, packed_out, info)
        print("  loose and packed inputs produced identical rewritten ids")

        cli_out = os.path.join(workdir, "delivery-cli.git")
        print(f"4. CLI clone export -> {cli_out}")
        run_cli_clone(source, cli_out, info["secret"])
        assert_delivery(source, cli_out, {**info, "refs": [b"refs/heads/main"]})
        print("  python -m dulwich clone --redact-blob ... succeeded")

        print("\nDemo passed. Inspect with:")
        print(f"  git --git-dir={loose_out} log --graph --oneline --all")
        print(f"  git --git-dir={loose_out} fsck --full --strict")
        print(f"Working files are in {workdir}")
    finally:
        if cleanup:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
