"""The tests of a stacked landing: a branch prepared from another open
branch lands against that branch, not land.target (Bench.landing_target)."""

import unittest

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

    def test_a_parent_gone_from_the_remote_falls_back(self):
        self.make({"stages": []})
        self.parent()
        self.child()
        util.git(["push", "origin", "--delete", "parent"], cwd=self.other)
        landing = self.ok("submit", branch="work", message="mine")["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(landing["target"], "main")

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


if __name__ == "__main__":
    unittest.main()
