# test_receive_review.py -- Tests for receive-side commit review
# Copyright (C) 2026 Jelmer Vernooij <jelmer@jelmer.uk>
#
# SPDX-License-Identifier: Apache-2.0 OR GPL-2.0-or-later
# Dulwich is dual-licensed under the Apache License, Version 2.0 and the GNU
# General Public License as published by the Free Software Foundation; version
# 2.0 or (at your option) any later version. You can redistribute it and/or
# modify it under the terms of either of these two licenses.
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for BaseRepo.set_receive_commit_review / update_received_ref."""

import shutil
import tempfile

from dulwich.objects import ZERO_SHA, Commit
from dulwich.repo import BaseRepo, MemoryRepo, Repo
from dulwich.tests.utils import build_commit_graph

from . import TestCase

RELEASE = b"refs/heads/release"
MASTER = b"refs/heads/master"


class ReceiveReviewMixin:
    """Shared tests, parameterized by the repository factory."""

    def make_repo(self, commit_spec) -> BaseRepo:
        raise NotImplementedError

    def assert_ref(self, repo, ref, sha) -> None:
        self.assertEqual(sha, repo.refs.read_ref(ref))

    def test_configure_and_disable(self) -> None:
        repo = self.make_repo([[1]])
        self.assertEqual({}, repo.get_receive_commit_reviewers())

        def approve(ref, commit):
            return True

        config = {RELEASE: approve}
        repo.set_receive_commit_review(config)
        # The mapping is copied; mutating the caller's dict must not change the
        # configuration of an in-progress operation.
        config[RELEASE] = lambda ref, commit: False
        reviewers = repo.get_receive_commit_reviewers()
        self.assertEqual([RELEASE], list(reviewers))
        self.assertIs(approve, reviewers[RELEASE])

        repo.set_receive_commit_review({})
        self.assertEqual({}, repo.get_receive_commit_reviewers())

    def test_create_branch_approved(self) -> None:
        repo = self.make_repo([[1], [2, 1], [3, 2]])
        c1, c2, c3 = self.commits
        seen = []

        def approve(ref, commit):
            self.assertEqual(RELEASE, ref)
            seen.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        status = repo.update_received_ref(RELEASE, ZERO_SHA, c3.id)
        self.assertEqual(b"ok", status)
        self.assert_ref(repo, RELEASE, c3.id)
        # New branch: no old history to subtract, so the whole chain is shown.
        self.assertEqual({c1.id, c2.id, c3.id}, set(seen))

    def test_create_branch_denied_keeps_ref_absent(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits

        def approve(ref, commit):
            # Reject the root commit.
            return commit.id != c1.id

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, ZERO_SHA, c2.id),
        )
        self.assertIsNone(repo.refs.read_ref(RELEASE))

    def test_fast_forward_only_reviews_new_commits(self) -> None:
        repo = self.make_repo([[1], [2, 1], [3, 2], [4, 3]])
        c1, c2, c3, c4 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)
        seen = []

        def approve(ref, commit):
            seen.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, c2.id, c4.id)
        )
        self.assert_ref(repo, RELEASE, c4.id)
        # The commits already reachable from the old head are subtracted.
        self.assertEqual([c3.id, c4.id], sorted(seen))

    def test_fast_forward_denied_leaves_old_head(self) -> None:
        repo = self.make_repo([[1], [2, 1], [3, 2]])
        c1, c2, c3 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)

        def approve(ref, commit):
            return commit.id != c3.id

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, c2.id, c3.id),
        )
        self.assert_ref(repo, RELEASE, c2.id)

    def test_rewind_is_rejected_without_calling_review(self) -> None:
        repo = self.make_repo([[1], [2, 1], [3, 2]])
        c1, c2, c3 = self.commits
        repo.refs.add_if_new(RELEASE, c3.id)
        calls = []

        def approve(ref, commit):
            calls.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, c3.id, c1.id),
        )
        self.assert_ref(repo, RELEASE, c3.id)
        # The diverging part of the old history reaches the root, and the
        # requested head is reachable from the old head: no new commit exists,
        # so review must have nothing to ask about.
        self.assertEqual([], calls)

    def test_diverged_update_is_rejected(self) -> None:
        # 1--2--4      (old head)
        #  \
        #   3          (requested new head)
        repo = self.make_repo([[1], [2, 1], [3, 1], [4, 2]])
        c1, c2, c3, c4 = self.commits
        repo.refs.add_if_new(RELEASE, c4.id)

        def approve(ref, commit):
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, c4.id, c3.id),
        )
        self.assert_ref(repo, RELEASE, c4.id)

    def test_delete_is_rejected(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)
        calls = []

        def approve(ref, commit):
            calls.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, c2.id, ZERO_SHA),
        )
        self.assert_ref(repo, RELEASE, c2.id)
        self.assertEqual([], calls)

    def test_stale_ref_on_create_and_update(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits

        def approve(ref, commit):
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        # The branch already exists but the client claims it does not.
        repo.refs.add_if_new(RELEASE, c1.id)
        self.assertEqual(
            b"stale-ref",
            repo.update_received_ref(RELEASE, ZERO_SHA, c2.id),
        )
        self.assert_ref(repo, RELEASE, c1.id)

        # The advertised old head no longer matches.
        self.assertEqual(
            b"stale-ref",
            repo.update_received_ref(RELEASE, c2.id, c2.id),
        )
        self.assert_ref(repo, RELEASE, c1.id)

    def test_approval_cannot_update_a_ref_that_moved(self) -> None:
        repo = self.make_repo([[1], [2, 1], [3, 2]])
        c1, c2, c3 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)

        def approve(ref, commit):
            # While waiting for the decision another push moves the ref.
            repo.refs.set_if_equals(RELEASE, c2.id, c1.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"stale-ref",
            repo.update_received_ref(RELEASE, c2.id, c3.id),
        )
        # The late approval must not overwrite the concurrent update.
        self.assert_ref(repo, RELEASE, c1.id)

    def test_each_commit_asked_at_most_once(self) -> None:
        # Merge history makes the new head reach c1 through two paths.
        repo = self.make_repo([[1], [2, 1], [3, 1], [4, 2, 3]])
        c1, c2, c3, c4 = self.commits
        repo.refs.add_if_new(MASTER, c1.id)
        counts = {}

        def approve(ref, commit):
            counts[commit.id] = counts.get(commit.id, 0) + 1
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, ZERO_SHA, c4.id)
        )
        self.assertEqual({c1.id: 1, c2.id: 1, c3.id: 1, c4.id: 1}, counts)

    def test_objects_already_in_store_are_still_reviewed(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits
        # The same objects are already reachable from another branch.
        repo.refs.add_if_new(MASTER, c2.id)
        seen = []

        def approve(ref, commit):
            seen.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, ZERO_SHA, c2.id)
        )
        self.assertEqual({c1.id, c2.id}, set(seen))

    def test_missing_commit_is_denied(self) -> None:
        repo = self.make_repo([[1]])
        missing = b"9" * 40

        def approve(ref, commit):
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, ZERO_SHA, missing),
        )
        self.assertIsNone(repo.refs.read_ref(RELEASE))

    def test_missing_new_commit_on_existing_branch_is_denied(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)
        missing = b"9" * 40

        def approve(ref, commit):
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, c2.id, missing),
        )
        # The advertised head must survive the failed update.
        self.assert_ref(repo, RELEASE, c2.id)

    def test_exception_in_callback_is_a_denial(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits

        def approve(ref, commit):
            raise RuntimeError("boom")

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"review-denied",
            repo.update_received_ref(RELEASE, ZERO_SHA, c2.id),
        )
        self.assertIsNone(repo.refs.read_ref(RELEASE))

    def test_other_branches_complete_while_review_is_pending(self) -> None:
        repo = self.make_repo([[1], [2, 1], [3, 2]])
        c1, c2, c3 = self.commits
        repo.refs.add_if_new(RELEASE, c1.id)
        # "other" is not in the review mapping, so it is unprotected.
        other = b"refs/heads/other"
        concurrent_status = []

        def blocking_approve(ref, commit):
            # While release review is in flight (the callback has been entered
            # but has not returned yet), an unrelated ref update must work.
            if repo.refs.read_ref(other) is None:
                concurrent_status.append(
                    repo.update_received_ref(other, ZERO_SHA, c2.id)
                )
            return True

        repo.set_receive_commit_review({RELEASE: blocking_approve})
        status = repo.update_received_ref(RELEASE, c1.id, c3.id)
        self.assertEqual(b"ok", status)
        self.assertEqual([b"ok"], concurrent_status)
        self.assertEqual(c2.id, repo.refs.read_ref(other))
        self.assertEqual(c3.id, repo.refs.read_ref(RELEASE))

    def test_merge_commit_reviews_whole_diamond(self) -> None:
        # 1--2--\
        #  \     4 (merge)
        #   3---/
        repo = self.make_repo([[1], [2, 1], [3, 1], [4, 2, 3]])
        c1, c2, c3, c4 = self.commits
        seen = []

        def approve(ref, commit):
            seen.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, ZERO_SHA, c4.id)
        )
        # Every commit along both parent edges is reviewed, c1 only once.
        self.assertEqual({c1.id, c2.id, c3.id, c4.id}, set(seen))
        self.assertEqual(4, len(seen))

    def test_fast_forward_into_merge_only_reviews_new_side(self) -> None:
        # Old head reaches 1 and 2; the new merge head additionally reaches 3.
        repo = self.make_repo([[1], [2, 1], [3, 1], [4, 2, 3]])
        c1, c2, c3, c4 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)
        seen = []

        def approve(ref, commit):
            seen.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, c2.id, c4.id)
        )
        self.assertEqual({c3.id, c4.id}, set(seen))

    def test_unconfigured_ref_keeps_plain_behaviour(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits
        # No review configured: a rewind and a delete are allowed as before.
        self.assertEqual(
            b"ok", repo.update_received_ref(MASTER, ZERO_SHA, c2.id)
        )
        self.assertEqual(
            b"ok", repo.update_received_ref(MASTER, c2.id, c1.id)
        )
        self.assertEqual(
            b"ok", repo.update_received_ref(MASTER, c1.id, ZERO_SHA)
        )
        self.assertIsNone(repo.refs.read_ref(MASTER))

    def test_unconfigured_ref_reports_stale(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits
        repo.refs.add_if_new(MASTER, c2.id)
        self.assertEqual(
            b"stale-ref",
            repo.update_received_ref(MASTER, c1.id, c2.id),
        )

    def test_noop_update(self) -> None:
        repo = self.make_repo([[1], [2, 1]])
        c1, c2 = self.commits
        repo.refs.add_if_new(RELEASE, c2.id)
        calls = []

        def approve(ref, commit):
            calls.append(commit.id)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, c2.id, c2.id)
        )
        self.assertEqual([], calls)
        # Stale no-op.
        self.assertEqual(
            b"stale-ref",
            repo.update_received_ref(RELEASE, c1.id, c1.id),
        )


class MemoryReceiveReviewTests(ReceiveReviewMixin, TestCase):
    def make_repo(self, commit_spec):
        self.repo = MemoryRepo()
        self.commits = build_commit_graph(self.repo.object_store, commit_spec)
        return self.repo

    def test_callback_receives_commit_objects(self) -> None:
        repo = self.make_repo([[1]])
        (c1,) = self.commits
        kinds = []

        def approve(ref, commit):
            kinds.append(commit)
            return True

        repo.set_receive_commit_review({RELEASE: approve})
        self.assertEqual(
            b"ok", repo.update_received_ref(RELEASE, ZERO_SHA, c1.id)
        )
        self.assertIsInstance(kinds[0], Commit)


class DiskReceiveReviewTests(ReceiveReviewMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.path)

    def make_repo(self, commit_spec):
        self.repo = Repo.init_bare(self.path)
        self.commits = build_commit_graph(self.repo.object_store, commit_spec)
        return self.repo
