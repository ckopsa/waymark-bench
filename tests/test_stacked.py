"""The tests of a stacked landing: a branch prepared from another open
branch lands against that branch, not land.target (Bench.landing_target);
once that parent merges, it lands on land.target with only its own commits
and its pull request moves there."""

import unittest
import urllib.parse

from . import util
from .test_landing import BITBUCKET_PR, GITHUB_PR, BitbucketCase


class TestStackedLanding(BitbucketCase):

    def parent(self, path="docs/p.txt", text="parent\n"):
        """Pushes an open parent branch, one commit ahead of main."""
        self.other = util.clone(self.root, self.clone_url)
        util.push_change(self.other, "parent", path, text, message="the parent")

    def child(self, base="parent"):
        self.ok("prepare", branch="work", base=base)
        path = self.bench.wt_dir("demo", "work")
        self.change(path, name="docs/w.txt", text="work\n")
        return path

    def github(self, stages=()):
        self.make({"stages": list(stages),
                   "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}

    def test_an_open_parent_is_the_target_on_github(self):
        self.github()
        self.parent()
        self.child()
        answer = self.ok("submit", branch="work", message="mine", max_lines=400)
        # only the child's own line counts, not the parent's
        self.assertEqual((answer["lines_added"], answer["lines_removed"]), (1, 0))
        landing = answer["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "parent")
        posted = [body for method, path, body in self.calls if method == "POST"]
        self.assertEqual(posted[0]["base"], "parent")
        found = [path for method, path, body in self.calls if method == "GET"]
        self.assertIn("base=parent", found[0])
        self.assertEqual(util.git(["rev-parse", "HEAD^"], cwd=self.bench.wt_dir("demo", "work")).strip(),
                         self.remote_head("parent"))
        status = self.ok("status", branch="work")
        self.assertEqual((status["target"], status["target_is_parent"]), ("parent", True))
        feedback = self.ok("feedback", branch="work")
        self.assertEqual((feedback["target"], feedback["target_is_parent"]), ("parent", True))

    def test_an_open_parent_is_the_destination_on_bitbucket(self):
        self.bitbucket()
        self.answers = {"/pullrequests?": ("GET", {"values": []}),
                        "/pullrequests": ("POST", BITBUCKET_PR),
                        "/commit/": ("POST", {})}
        self.parent()
        self.child()
        answer = self.ok("submit", branch="work", message="mine", max_lines=400)
        self.assertEqual(answer["lines_added"], 1)
        self.assertEqual(answer["landing"]["target"], "parent")
        posted = [body for method, path, body in self.calls
                  if method == "POST" and path.startswith("/pullrequests")]
        self.assertEqual(posted[0]["destination"], {"branch": {"name": "parent"}})
        found = [path for method, path, body in self.calls if method == "GET"]
        self.assertIn("parent", found[0])

    def test_a_parent_that_moved_is_rebased_onto(self):
        self.make({"stages": [{"name": "env", "command": "echo target=$BENCH_TARGET"}]})
        self.parent()
        path = self.child()
        util.push_change(self.other, "parent", "docs/q.txt", "more\n", message="the parent moved")
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertTrue(landing["rebased"])
        self.assertEqual(util.git(["rev-parse", "HEAD^"], cwd=path).strip(),
                         self.remote_head("parent"))
        self.assertIn("target=parent", landing["steps"][1]["output"])

    def test_a_parent_conflict_fails_the_rebase_and_names_the_paths(self):
        self.make({"stages": []})
        self.parent()
        self.ok("prepare", branch="work", base="parent")
        path = self.bench.wt_dir("demo", "work")
        self.change(path, name="docs/p.txt", text="mine\n")
        util.push_change(self.other, "parent", "docs/p.txt", "theirs\n", message="the parent moved")
        answer = self.refused("submit", branch="work", message="mine")
        self.assertEqual(answer["step"], "rebase")
        self.assertIn("parent", answer["reason"])
        self.assertIn("docs/p.txt", answer["reason"])

    def test_a_parent_already_in_the_target_falls_back(self):
        self.make({"stages": []})
        self.parent()
        self.child()
        util.git(["checkout", "main"], cwd=self.other)
        util.git(["merge", "--ff-only", "parent"], cwd=self.other)
        util.git(["push", "origin", "main"], cwd=self.other)
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "main")
        status = self.ok("status", branch="work")
        self.assertEqual((status["target"], status["target_is_parent"]), ("main", False))

    def test_a_parent_deleted_unmerged_fails_the_landing(self):
        self.make({"stages": []})
        self.parent()
        self.child()
        util.git(["push", "origin", "--delete", "parent"], cwd=self.other)
        answer = self.refused("submit", branch="work", message="mine")
        self.assertEqual(answer["step"], "rebase")
        self.assertIn("parent", answer["reason"])
        self.assertIn("without merging", answer["reason"])

    def test_a_default_base_is_unchanged(self):
        self.github()
        self.parent()
        self.child(base="main")
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["target"], "main")
        posted = [body for method, path, body in self.calls if method == "POST"]
        self.assertEqual(posted[0]["base"], "main")
        self.assertFalse(self.ok("status", branch="work")["target_is_parent"])

    def test_no_recorded_base_is_unchanged(self):
        self.make({"stages": []})
        self.parent()
        self.child()
        meta = self.bench.meta_read("demo")
        meta.pop("work")
        self.bench.meta_write("demo", meta)
        self.assertEqual(self.bench.landing_target(self.bench.repo("demo"), "work"), "main")
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "main")


def bitbucket_find(target):
    """The start of the path of a Bitbucket lookup of work's pull request."""
    return "/pullrequests?" + urllib.parse.urlencode(
        {"q": 'source.branch.name="work" AND destination.branch.name="%s"' % target})


class TestParentMerged(BitbucketCase):
    """Part 2: after the parent merges, the branch lands on land.target with
    only its own commits, and its pull request moves there."""

    def setUp(self):
        BitbucketCase.setUp(self)
        self.other = util.clone(self.root, self.clone_url)

    def prepared_on(self, branch, base, name):
        self.ok("prepare", branch=branch, base=base)
        path = self.bench.wt_dir("demo", branch)
        self.change(path, name=name, text=branch + "\n")
        return path

    def land_on_main(self, branch, how="squash", delete=True):
        """Lands a branch on main on the remote, as a forge would."""
        util.git(["fetch", "origin"], cwd=self.other)
        util.git(["checkout", "-B", "main", "origin/main"], cwd=self.other)
        if how == "squash":
            util.git(["merge", "--squash", "origin/" + branch], cwd=self.other)
            util.git(["commit", "-m", branch + ", squashed"], cwd=self.other)
        else:
            util.git(["merge", "--no-ff", "--no-edit", "origin/" + branch], cwd=self.other)
        util.git(["push", "origin", "main"], cwd=self.other)
        if delete:
            util.git(["push", "origin", "--delete", branch], cwd=self.other)

    def own(self, path):
        """The commits of a worktree over the remote's main."""
        self.remote_head("main")
        return int(util.git(["rev-list", "--count", "refs/remotes/origin/main..HEAD"],
                            cwd=path).strip())

    def test_a_parent_merged_by_a_merge_commit_moves_the_pull_request_on_github(self):
        self.make({"stages": [], "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})
        util.push_change(self.other, "parent", "docs/p.txt", "parent\n", message="the parent")
        path = self.prepared_on("work", "parent", "docs/w.txt")
        self.land_on_main("parent", how="merge")
        self.answers = {"/pulls?head=o%3Awork&base=main": ("GET", []),
                        "/pulls?head=o%3Awork&base=parent": ("GET", [dict(GITHUB_PR, base={"ref": "parent"})]),
                        "/pulls/7": ("PATCH", GITHUB_PR)}
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "main")
        pr = landing["pull_request"]
        self.assertEqual((pr["number"], pr["target"], pr["moved_from"], pr["created"]),
                         (7, "main", "parent", False))
        self.assertIn(("PATCH", "/pulls/7", {"base": "main"}), self.calls)
        self.assertEqual([c for c in self.calls if c[0] == "POST" and c[1] == "/pulls"], [])
        self.assertEqual(self.own(path), 1)

    def moved_on_bitbucket(self, **current):
        """Submits a branch whose squashed parent merged, the open pull
        request reading `current`; gives the answer, the worktree and the
        body of the one PUT."""
        self.bitbucket()
        util.push_change(self.other, "parent", "docs/p.txt", "parent\n", message="the parent")
        path = self.prepared_on("work", "parent", "docs/w.txt")
        self.land_on_main("parent", how="squash", delete=False)
        on_parent = dict(BITBUCKET_PR, destination={"branch": {"name": "parent"}})
        self.answers = {bitbucket_find("main"): ("GET", {"values": []}),
                        bitbucket_find("parent"): ("GET", {"values": [on_parent]}),
                        "/pullrequests/7": ("PUT", BITBUCKET_PR),
                        "/pullrequests/": ("GET", dict(on_parent, **current)),
                        "/commit/": ("POST", {})}
        answer = self.ok("submit", branch="work", message="mine", max_lines=400)
        put = [body for method, p, body in self.calls if method == "PUT"]
        self.assertEqual(len(put), 1)
        return answer, path, put[0]

    def test_a_move_on_bitbucket_resends_the_reviewers_and_description(self):
        _, _, body = self.moved_on_bitbucket(
            description="why", close_source_branch=False,
            reviewers=[{"uuid": "{a}", "display_name": "A"}, {"uuid": "{b}"}])
        self.assertEqual(body, {"title": "t", "description": "why",
                                "reviewers": [{"uuid": "{a}"}, {"uuid": "{b}"}],
                                "close_source_branch": False,
                                "destination": {"branch": {"name": "main"}}})

    def test_a_move_on_bitbucket_with_no_reviewers_sends_none(self):
        _, _, body = self.moved_on_bitbucket(description="why", reviewers=[],
                                             close_source_branch=True)
        self.assertEqual(body, {"title": "t", "description": "why", "reviewers": [],
                                "close_source_branch": True,
                                "destination": {"branch": {"name": "main"}}})

    def test_a_parent_squashed_moves_the_pull_request_on_bitbucket(self):
        answer, path, _ = self.moved_on_bitbucket()
        # only the branch's own line counts, not the squashed parent's
        self.assertEqual(answer["lines_added"], 1)
        landing = answer["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "main")
        self.assertEqual((landing["pull_request"]["number"], landing["pull_request"]["moved_from"]),
                         (7, "parent"))
        put = [body for method, p, body in self.calls if method == "PUT"]
        self.assertEqual(put[0]["destination"], {"branch": {"name": "main"}})
        self.assertEqual([c for c in self.calls if c[0] == "POST" and c[1] == "/pullrequests"], [])
        self.assertEqual(self.own(path), 1)

    def test_a_pull_request_the_forge_already_moved_is_kept(self):
        self.make({"stages": [], "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})
        util.push_change(self.other, "parent", "docs/p.txt", "parent\n", message="the parent")
        self.prepared_on("work", "parent", "docs/w.txt")
        self.land_on_main("parent")
        self.answers = {"/pulls?head=o%3Awork&base=main": ("GET", [GITHUB_PR])}
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["pull_request"]["number"], 7)
        self.assertEqual([c for c in self.calls if c[0] in ("PATCH", "POST")], [])

    def test_a_parent_rebased_while_open_replays_only_the_branch(self):
        self.make({"stages": []})
        util.push_change(self.other, "parent", "docs/p.txt", "parent\n", message="the parent")
        path = self.prepared_on("work", "parent", "docs/w.txt")
        util.git(["checkout", "-B", "main", "origin/main"], cwd=self.other)
        util.push_change(self.other, "main", "docs/m.txt", "main\n", message="main moved")
        # the parent is rebased onto main and reworded, so its old commit
        # would conflict if it were replayed
        util.git(["checkout", "parent"], cwd=self.other)
        util.git(["rebase", "main"], cwd=self.other)
        util.write(self.other + "/docs/p.txt", "parent, again\n")
        util.git(["commit", "-a", "--amend", "--no-edit"], cwd=self.other)
        util.git(["push", "--force", "origin", "parent"], cwd=self.other)
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "parent")
        self.assertEqual(util.git(["rev-parse", "HEAD^"], cwd=path).strip(),
                         self.remote_head("parent"))
        self.assertEqual(self.bench.meta_read("demo")["work"]["fork"], self.remote_head("parent"))

    def test_a_chain_of_three_lands_in_order(self):
        self.make({"stages": []})
        util.push_change(self.other, "parent", "docs/p.txt", "parent\n", message="the parent")
        work = self.prepared_on("work", "parent", "docs/w.txt")
        self.assertEqual(self.ok("submit", branch="work", message="w")["landing"]["target"], "parent")
        third = self.prepared_on("third", "work", "docs/t.txt")
        self.assertEqual(self.ok("submit", branch="third", message="t")["landing"]["target"], "work")

        self.land_on_main("parent")
        self.change(work, name="docs/w2.txt", text="w2\n")
        landing = self.ok("submit", branch="work", message="w2")["landing"]
        self.assertEqual((landing["state"], landing["target"]), ("landed", "main"), landing)
        self.assertEqual(self.own(work), 2)

        self.land_on_main("work")
        self.change(third, name="docs/t2.txt", text="t2\n")
        landing = self.ok("submit", branch="third", message="t2")["landing"]
        self.assertEqual((landing["state"], landing["target"]), ("landed", "main"), landing)
        self.assertEqual(self.own(third), 2)

    def test_no_recorded_fork_falls_back_to_the_merge_base(self):
        self.make({"stages": []})
        util.push_change(self.other, "parent", "docs/p.txt", "parent\n", message="the parent")
        path = self.prepared_on("work", "parent", "docs/w.txt")
        meta = self.bench.meta_read("demo")
        meta["work"].pop("fork")
        self.bench.meta_write("demo", meta)
        self.assertEqual(self.bench.fork_point(self.bench.repo("demo"), "work", path),
                         self.remote_head("parent"))
        self.land_on_main("parent", delete=False)
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual((landing["state"], landing["target"]), ("landed", "main"), landing)
        self.assertEqual(self.own(path), 1)


if __name__ == "__main__":
    unittest.main()
