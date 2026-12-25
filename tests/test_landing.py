"""The tests of the landing: the steps, the rebase, the push, the pull
request, the feedback and the call form of the entry point.

The forge is a fake: the tests replace forge.http with a function that
answers canned JSON, and record what the rig asked.
"""

import base64
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout

from bench import __main__ as entry
from bench import config as config_module
from bench import forge, mcp, tools
from bench.tools import Bench

from . import util


def land_config(root, clone_url, land, name="demo"):
    data_dir = os.path.join(root, "data")
    os.makedirs(data_dir, exist_ok=True)
    return config_module.from_dict({
        "data_dir": data_dir,
        "repos": {name: {"clone_url": clone_url, "default_branch": "main",
                         "deny": ["*.pem", ".env*"], "land": land}},
    })


STAGES = [
    {"name": "setup", "command": "echo setup done"},
    {"name": "test", "command": "echo tests pass"},
]


class LandingCase(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bench-land-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.clone_url = util.make_origin(self.root)
        self.calls = []
        self.answers = {}
        self.original_http = forge.http
        forge.http = self.fake_http
        self.addCleanup(setattr, forge, "http", self.original_http)
        os.environ["BENCH_GITHUB_TOKEN"] = "fake-token"
        self.addCleanup(os.environ.pop, "BENCH_GITHUB_TOKEN", None)

    def make(self, land):
        self.bench = Bench(land_config(self.root, self.clone_url, land))
        return self.bench

    def fake_http(self, method, url, headers, body=None):
        path = url.split("/repos/o/r", 1)[-1].split("/repositories/w/s", 1)[-1]
        self.calls.append((method, path, body))
        self.assertNotIn("fake-token", json.dumps(body or {}))
        for key, answer in self.answers.items():
            if path.startswith(key) and (isinstance(answer, tuple) and answer[0] == method
                                         or not isinstance(answer, tuple)):
                payload = answer[1] if isinstance(answer, tuple) else answer
                if isinstance(payload, int):  # a refusal: the forge answers this status
                    return payload, '{"message":"refused"}'
                if isinstance(payload, str):
                    return 200, payload
                return 200, json.dumps(payload)
        return 404, "{}"

    def call(self, name, **args):
        # a submit answers at once by default; these tests read the
        # finished landing, so they ask for the wait the old default gave
        if name == "submit":
            args.setdefault("wait", 600)
        args.setdefault("repo", "demo")
        return tools.call(self.bench, name, args)

    def ok(self, name, **args):
        answer, refused = self.call(name, **args)
        self.assertFalse(refused, answer)
        return answer

    def refused(self, name, **args):
        answer, refused = self.call(name, **args)
        self.assertTrue(refused, answer)
        return answer

    def prepared(self, branch="work"):
        self.ok("prepare", branch=branch)
        return self.bench.wt_dir("demo", branch)

    def change(self, path, name="docs/a.txt", text="alpha\ndelta\ncharlie\n"):
        util.write(os.path.join(path, name), text)

    def remote_head(self, branch):
        bare = self.bench.bare_dir("demo")
        util.git(["fetch", "origin"], cwd=bare)
        return util.git(["rev-parse", "refs/remotes/origin/" + branch], cwd=bare).strip()

    def names(self, landing):
        return [(s["name"], s["state"]) for s in landing["steps"]]


class TestLandingSteps(LandingCase):

    def test_submit_lands_through_the_steps_and_pushes(self):
        self.make({"stages": STAGES})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        landing = answer["landing"]
        self.assertEqual(landing["state"], "landed")
        self.assertTrue(answer["pushed"])
        self.assertTrue(answer["committed"])
        self.assertEqual(self.names(landing), [
            ("rebase", "passed"), ("setup", "passed"), ("test", "passed"),
            ("push", "passed"), ("pull_request", "skipped")])
        self.assertIn("tests pass", landing["steps"][2]["output"])
        self.assertEqual(landing["steps"][2]["exit_code"], 0)
        self.assertEqual(self.remote_head("work"), answer["commit"])
        self.assertEqual(landing["head"], answer["commit"])
        self.assertFalse(landing["running"])

    def test_the_record_keeps_who_landed_it_and_what_it_answers(self):
        # the engine mirrors the record and wakes the next seat on its
        # outcome; that seat finds its work from these three fields
        self.make({"stages": STAGES})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line",
                         seat="migration-engineer", sitting="s-1", **{"for": "verdict-9"})
        with open(self.bench.landings.get(self.bench.repo("demo"), "work").path()) as handle:
            record = json.load(handle)
        self.assertEqual(answer["landing"]["seat"], "migration-engineer")
        self.assertEqual((record["seat"], record["sitting"], record["for"]),
                         ("migration-engineer", "s-1", "verdict-9"))

    def test_a_step_with_commit_commits_what_it_changed(self):
        self.make({"stages": [
            {"name": "format", "command": "printf 'formatted\\n' >> docs/a.txt", "commit": "auto-format"},
        ]})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line",
                         trailers=["Seat: clerk-1"])
        landing = answer["landing"]
        self.assertEqual(landing["state"], "landed")
        formatted = landing["steps"][1]
        self.assertEqual(formatted["name"], "format")
        self.assertIsNotNone(formatted["commit"])
        self.assertNotEqual(formatted["commit"], answer["commit"])
        self.assertEqual(self.remote_head("work"), formatted["commit"])
        message = util.git(["log", "-1", "--format=%B", formatted["commit"]], cwd=path)
        self.assertIn("auto-format", message)
        self.assertIn("Seat: clerk-1", message)
        self.assertEqual(landing["head"], formatted["commit"])

    def test_a_failed_step_refuses_with_its_output_and_locations(self):
        self.make({"stages": [
            {"name": "test", "command": "echo 'src/app.py:3: assertion failed'; echo boom; exit 4"},
            {"name": "never", "command": "echo never"},
        ]})
        path = self.prepared()
        self.change(path)
        answer = self.refused("submit", branch="work", message="break it")
        self.assertEqual(answer["refused"], "landing_failed")
        self.assertEqual(answer["step"], "test")
        landing = answer["landing"]
        self.assertEqual(landing["state"], "failed")
        self.assertEqual(landing["failed_step"], "test")
        self.assertIn("exit code 4", landing["reason"])
        test = landing["steps"][1]
        self.assertEqual(test["exit_code"], 4)
        self.assertIn("boom", test["output"])
        self.assertEqual(self.names(landing), [("rebase", "passed"), ("test", "failed")])
        self.assertFalse(landing["pushed"])
        # The commit is on the branch, not on the remote.
        bare = self.bench.bare_dir("demo")
        util.git(["fetch", "origin"], cwd=bare)
        self.assertNotIn("work", util.git(["branch", "-r"], cwd=bare))
        # The feedback tool gives the failure as one finding, with the location.
        feedback = self.ok("feedback", branch="work")
        finding = feedback["findings"][0]
        self.assertEqual(finding["source"], "landing")
        self.assertEqual(finding["step"], "test")
        self.assertEqual(finding["locations"], [{"path": "src/app.py", "line": 3}])
        self.assertIn("forge: no pull_request block", feedback["unavailable"][0])

    def test_a_step_that_times_out_is_killed(self):
        self.make({"stages": [{"name": "slow", "command": "sleep 30", "timeout": 1}]})
        path = self.prepared()
        self.change(path)
        answer = self.refused("submit", branch="work", message="slow")
        self.assertEqual(answer["refused"], "landing_failed")
        self.assertIn("timed out", answer["reason"])
        self.assertEqual(answer["landing"]["steps"][1]["exit_code"], -1)

    def test_the_step_environment_carries_the_configured_names(self):
        self.make({"env": {"BENCH_TEST_HOME": "~/somewhere"},
                   "stages": [{"name": "env", "command": "echo $BENCH_TEST_HOME $BENCH_BRANCH $BENCH_TARGET"}]})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="env")
        output = answer["landing"]["steps"][1]["output"]
        self.assertIn(os.path.expanduser("~/somewhere"), output)
        self.assertIn("work main", output)


class TestRepositoryHooks(LandingCase):

    def shared_hooks_path(self):
        code = util.subprocess.run(
            ["git", "config", "--get", "core.hooksPath"], cwd=self.bench.bare_dir("demo"),
            capture_output=True, text=True)
        return code.stdout.strip() if code.returncode == 0 else None

    def test_a_failing_hook_in_the_shared_config_does_not_stop_a_commit(self):
        self.make({"stages": STAGES})
        path = self.prepared()
        hooks = os.path.join(self.root, "hooks")
        util.write(os.path.join(hooks, "pre-commit"), "#!/bin/sh\necho lint failed\nexit 1\n")
        os.chmod(os.path.join(hooks, "pre-commit"), 0o755)
        util.git(["config", "core.hooksPath", hooks], cwd=self.bench.bare_dir("demo"))
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        self.assertTrue(answer["committed"])
        self.assertEqual(answer["landing"]["state"], "landed")
        self.assertEqual(self.remote_head("work"), answer["commit"])

    def test_a_step_that_sets_a_hooks_path_leaves_it_unset(self):
        self.make({"stages": [
            {"name": "setup", "command": "git config core.hooksPath .husky"},
            {"name": "test", "command": "echo tests pass"},
        ]})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        self.assertEqual(answer["landing"]["state"], "landed")
        self.assertIsNone(self.shared_hooks_path())


class TestLandingRebase(LandingCase):

    def test_the_landing_rebases_onto_the_moved_target(self):
        self.make({"stages": []})
        path = self.prepared()
        other = util.clone(self.root, self.clone_url)
        util.push_change(other, "main", "docs/b.txt", "bravo\n", message="main moved")
        self.change(path)
        answer = self.ok("submit", branch="work", message="mine")
        landing = answer["landing"]
        self.assertEqual(landing["state"], "landed")
        self.assertTrue(landing["rebased"])
        self.assertNotEqual(landing["head"], answer["commit"])
        parent = util.git(["rev-parse", "HEAD^"], cwd=path).strip()
        self.assertEqual(parent, self.remote_head("main"))
        self.assertEqual(self.remote_head("work"), landing["head"])
        self.assertTrue(os.path.isfile(os.path.join(path, "docs/b.txt")))

    def test_a_rebase_conflict_fails_and_leaves_the_worktree_clean(self):
        self.make({"stages": []})
        path = self.prepared()
        other = util.clone(self.root, self.clone_url)
        util.push_change(other, "main", "docs/a.txt", "theirs\n", message="main moved")
        self.change(path, text="mine\n")
        answer = self.refused("submit", branch="work", message="mine")
        self.assertEqual(answer["refused"], "landing_failed")
        self.assertEqual(answer["step"], "rebase")
        self.assertIn("docs/a.txt", answer["reason"])
        status = self.ok("status", branch="work")
        self.assertEqual(status["dirty"], 0)
        self.assertEqual(status["landing"]["state"], "failed")
        with open(os.path.join(path, "docs/a.txt")) as handle:
            self.assertEqual(handle.read(), "mine\n")

    def test_a_branch_with_a_merge_keeps_it_and_merges_the_moved_target(self):
        self.make({"stages": []})
        path = self.prepared()
        other = util.clone(self.root, self.clone_url)
        util.push_change(other, "main", "docs/a.txt", "theirs\n", message="main moved")
        self.change(path, text="mine\n")
        util.git(["commit", "-am", "mine"], cwd=path)
        util.git(["fetch", "origin"], cwd=self.bench.bare_dir("demo"))
        # The seat merges the target in and resolves the conflict itself.
        with self.assertRaises(Exception):
            util.git(["merge", "origin/main"], cwd=path)
        util.write(os.path.join(path, "docs/a.txt"), "mine\ntheirs\n")
        util.git(["commit", "-am", "resolve"], cwd=path)
        resolved = util.git(["rev-parse", "HEAD"], cwd=path).strip()
        util.push_change(other, "main", "docs/b.txt", "bravo\n", message="main moved again")
        self.change(path, name="docs/c.txt", text="charlie\n")
        answer = self.ok("submit", branch="work", message="more")
        landing = answer["landing"]
        self.assertEqual(landing["state"], "landed", landing)
        self.assertEqual(self.remote_head("work"), landing["head"])
        util.git(["merge-base", "--is-ancestor", resolved, "HEAD"], cwd=path)
        util.git(["merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=path)
        with open(os.path.join(path, "docs/a.txt")) as handle:
            self.assertEqual(handle.read(), "mine\ntheirs\n")
        self.assertTrue(os.path.isfile(os.path.join(path, "docs/b.txt")))

    def test_a_second_landing_pushes_with_a_lease(self):
        self.make({"stages": []})
        path = self.prepared()
        other = util.clone(self.root, self.clone_url)
        self.change(path)
        first = self.ok("submit", branch="work", message="one")
        util.push_change(other, "main", "docs/b.txt", "bravo\n", message="main moved")
        self.change(path, text="alpha\necho\ncharlie\n")
        second = self.ok("submit", branch="work", message="two")
        self.assertTrue(second["landing"]["rebased"])
        self.assertEqual(self.remote_head("work"), second["landing"]["head"])
        self.assertNotEqual(first["landing"]["head"], second["landing"]["head"])
        log = util.git(["log", "--format=%s", "origin/main..HEAD"], cwd=path).split()
        self.assertEqual(log, ["two", "one"])

    def test_without_rebase_the_landing_pushes_the_branch_as_it_is(self):
        self.make({"rebase": False, "stages": []})
        path = self.prepared()
        other = util.clone(self.root, self.clone_url)
        util.push_change(other, "main", "docs/b.txt", "bravo\n", message="main moved")
        self.change(path)
        answer = self.ok("submit", branch="work", message="mine")
        self.assertEqual(answer["landing"]["steps"][0]["name"], "push")
        self.assertFalse(answer["landing"]["rebased"])
        self.assertFalse(os.path.isfile(os.path.join(path, "docs/b.txt")))


class TestLandingGuards(LandingCase):

    def test_submit_answers_at_once_unless_it_is_asked_to_wait(self):
        # a waymark engine gives up on a call after 30 seconds and marks the
        # server dark, so a bare submit must not hold the call for the suite
        self.make({"stages": [{"name": "slow", "command": "sleep 2"}]})
        path = self.prepared()
        self.change(path)
        answer, refused = tools.call(self.bench, "submit",
                                     {"repo": "demo", "branch": "work", "message": "slow"})
        self.assertFalse(refused, answer)
        self.assertEqual(answer["landing"]["state"], "running")
        self.assertTrue(answer["landing"]["running"])
        self.bench.landings.get(self.bench.repo("demo"), "work").wait(30)
        self.assertEqual(self.ok("status", branch="work")["landing"]["state"], "landed")

    def test_a_running_landing_refuses_edit_and_is_followed_by_status(self):
        self.make({"stages": [{"name": "slow", "command": "sleep 2"}]})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="slow", wait=0)
        self.assertEqual(answer["landing"]["state"], "running")
        self.assertTrue(answer["landing"]["running"])
        refused = self.refused("edit", branch="work", path="docs/a.txt", old="alpha", new="x")
        self.assertEqual(refused["refused"], "landing_running")
        self.assertEqual(self.refused("pull", branch="work", **{"from": "base"})["refused"],
                         "landing_running")
        self.assertEqual(self.refused("discard", branch="work")["refused"], "landing_running")
        self.assertEqual(self.refused("submit", branch="work", message="x")["refused"],
                         "landing_running")
        # Reads go on.
        self.ok("read", branch="work", path="docs/a.txt")
        self.bench.landings.get(self.bench.repo("demo"), "work").wait(30)
        status = self.ok("status", branch="work")
        self.assertEqual(status["landing"]["state"], "landed")
        self.assertEqual(status["ahead"], 1)

    def test_status_with_wait_answers_when_the_landing_ends(self):
        self.make({"stages": [{"name": "slow", "command": "sleep 2"}]})
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="slow", wait=0)
        self.assertTrue(answer["landing"]["running"])
        quick = self.ok("status", branch="work")
        self.assertTrue(quick["landing"]["running"])
        started = time.monotonic()
        waited = self.ok("status", branch="work", wait=20)
        self.assertLess(time.monotonic() - started, 15)
        self.assertFalse(waited["landing"]["running"])
        self.assertEqual(waited["landing"]["state"], "landed")

    def test_a_clean_worktree_may_land_again_after_a_failure_but_not_after_a_landing(self):
        marker = os.path.join(self.root, "pass")
        self.make({"stages": [{"name": "test", "command": "test -f %s" % marker}]})
        path = self.prepared()
        self.change(path)
        failed = self.refused("submit", branch="work", message="one")
        self.assertEqual(failed["refused"], "landing_failed")
        util.write(marker, "now it passes\n")
        retried = self.ok("submit", branch="work", message="retry")
        self.assertFalse(retried["committed"])
        self.assertEqual(retried["commit"], failed["commit"])
        self.assertEqual(retried["landing"]["state"], "landed")
        again = self.refused("submit", branch="work", message="again")
        self.assertEqual(again["refused"], "nothing_to_commit")

    def test_each_attempt_keeps_a_file_the_next_submit_does_not_touch(self):
        # the branch's file is overwritten by the retry; the engine reads
        # the attempts, so a finished one must never change again
        marker = os.path.join(self.root, "pass")
        self.make({"stages": [{"name": "test", "command": "test -f %s" % marker}]})
        path = self.prepared()
        self.change(path)
        self.refused("submit", branch="work", message="one")
        attempts = os.path.join(self.bench.repo_dir("demo"), "attempts", "work")
        [first] = os.listdir(attempts)
        with open(os.path.join(attempts, first)) as handle:
            failed = handle.read()
        util.write(marker, "now it passes\n")
        self.ok("submit", branch="work", message="retry")
        self.assertEqual(len(os.listdir(attempts)), 2)
        with open(os.path.join(attempts, first)) as handle:
            self.assertEqual(handle.read(), failed)
        self.assertEqual(json.loads(failed)["state"], "failed")

    def test_the_target_branch_is_refused(self):
        self.make({"target": "release", "stages": []})
        util.push_change(util.clone(self.root, self.clone_url), "release", "r.txt", "r\n")
        path = self.prepared("release")
        self.change(path)
        self.assertEqual(self.refused("submit", branch="release", message="x")["refused"],
                         "default_branch")

    def test_a_landing_cut_by_a_restart_reads_as_failed(self):
        self.make({"stages": []})
        path = self.prepared()
        repo = self.bench.repo("demo")
        item = self.bench.landings.get(repo, "work", create=True)
        item.state.update({"state": "running", "started": "2026-01-01T00:00:00Z",
                           "steps": [{"name": "test", "state": "running", "output": ""}]})
        item.save()
        fresh = Bench(self.bench.config)
        loaded = fresh.landings.get(repo, "work")
        self.assertEqual(loaded.state["state"], "failed")
        self.assertEqual(loaded.state["failed_step"], "test")
        self.assertIn("restarted", loaded.state["reason"])
        self.change(path)
        self.bench = fresh
        self.assertEqual(self.ok("submit", branch="work", message="after")["landing"]["state"],
                         "landed")

    def test_discard_with_drop_forgets_the_landing(self):
        self.make({"stages": []})
        path = self.prepared()
        self.change(path)
        self.ok("submit", branch="work", message="one")
        self.ok("discard", branch="work", drop_branch=True)
        self.assertIsNone(self.bench.landings.get(self.bench.repo("demo"), "work"))
        self.ok("prepare", branch="work")
        self.assertIsNone(self.ok("status", branch="work")["landing"])


class TestLandingConfig(unittest.TestCase):

    def test_a_reserved_or_repeated_stage_name_is_refused(self):
        for stages in ([{"name": "push", "command": "x"}],
                       [{"name": "a", "command": "x"}, {"name": "a", "command": "y"}],
                       [{"name": "a"}], [{"name": "bad name", "command": "x"}]):
            with self.assertRaises(config_module.ConfigError):
                config_module.from_dict({"data_dir": "/tmp/x", "repos": {
                    "r": {"clone_url": "u", "land": {"stages": stages}}}})

    def test_the_land_block_defaults(self):
        config = config_module.from_dict({"data_dir": "/tmp/x", "repos": {
            "r": {"clone_url": "git@bitbucket.org:w/s.git", "default_branch": "dev",
                  "land": {"pull_request": True, "env": {"H": "~/h"}}}}})
        land = config.repo("r").land
        self.assertEqual(land.target, "dev")
        self.assertTrue(land.rebase)
        self.assertEqual(land.stages, [])
        self.assertEqual(land.pull_request, {})
        self.assertEqual(land.env["H"], os.path.expanduser("~/h"))
        self.assertEqual(forge.detect("git@bitbucket.org:w/s.git"), ("bitbucket", "w", "s"))
        self.assertEqual(forge.detect("https://github.com/o/r"), ("github", "o", "r"))
        self.assertIsNone(forge.detect("file:///tmp/origin.git"))
        self.assertIsNone(config_module.from_dict({"data_dir": "/tmp/x", "repos": {
            "r": {"clone_url": "u", "land": False}}}).repo("r").land)


GITHUB_PR = {"number": 7, "html_url": "https://github.com/o/r/pull/7", "state": "open",
             "title": "change one line", "head": {"ref": "work", "sha": "abc123"},
             "base": {"ref": "main"}, "node_id": "PR_node_7"}
GRAPHQL = "https://api.github.com/graphql"
AUTO_MERGE_ON = {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"number": 7}}}}


OPEN_PR = dict(GITHUB_PR, mergeable=True, draft=False, merged=False)


def check_runs(*runs):
    return {"check_runs": [{"name": name, "status": status, "conclusion": conclusion}
                           for name, status, conclusion in runs]}


class TestHouseMerge(LandingCase):

    def setUp(self):
        LandingCase.setUp(self)
        self.house("main")

    def house(self, target):
        self.make({"target": target, "stages": [], "pull_request": {
            "provider": "github", "owner": "o", "repo": "r", "auto_merge": True,
            "merge_by": "house"}})

    def forge_with(self, pr=OPEN_PR, runs=None, statuses=None):
        self.answers = {
            "/pulls/7/merge": ("PUT", {"sha": "merge999", "merged": True}),
            "/pulls/7": ("GET", pr),
            "/commits/abc123/check-runs": ("GET", runs or check_runs()),
            "/commits/abc123/status": ("GET", {"statuses": statuses or []}),
        }

    def merge(self, **args):
        args.setdefault("number", 7)
        args.setdefault("head_sha", "abc123")
        args.setdefault("required_checks", ["tests"])
        return self.call("merge", **args)

    def green(self, **args):
        answer, refused = self.merge(**args)
        self.assertFalse(refused, answer)
        return answer

    def refusal(self, **args):
        answer, refused = self.merge(**args)
        self.assertTrue(refused, answer)
        self.assertEqual(self.merges(), [])
        return answer

    def merges(self):
        return [body for method, path, body in self.calls if method == "PUT"]

    def test_a_running_check_is_waiting(self):
        self.forge_with(runs=check_runs(("tests", "in_progress", None)))
        answer = self.green()
        self.assertEqual(answer["state"], "waiting")
        self.assertEqual(answer["pending"], ["tests"])
        self.assertEqual(self.merges(), [])

    def test_a_missing_check_is_waiting(self):
        self.forge_with(runs=check_runs(("lint", "completed", "success")))
        answer = self.green()
        self.assertEqual(answer["state"], "waiting")
        self.assertEqual(answer["pending"], ["tests"])
        self.assertEqual(self.merges(), [])

    def test_a_failed_check_run_is_red(self):
        self.forge_with(runs=check_runs(("tests", "completed", "failure")))
        answer = self.green()
        self.assertEqual(answer["state"], "red")
        self.assertEqual(answer["failed"], ["tests"])
        self.assertEqual(self.merges(), [])

    def test_a_failed_advisory_check_is_red(self):
        self.forge_with(runs=check_runs(("tests", "completed", "success"),
                                        ("wiz", "completed", "failure")))
        answer = self.green(advisory_checks=["wiz"])
        self.assertEqual(answer["state"], "red")
        self.assertEqual(answer["failed"], ["wiz"])
        self.assertEqual(self.merges(), [])

    def test_a_pending_or_missing_advisory_check_merges(self):
        for runs in (check_runs(("tests", "completed", "success"), ("wiz", "in_progress", None)),
                     check_runs(("tests", "completed", "success"))):
            self.calls[:] = []
            self.forge_with(runs=runs)
            answer = self.green(advisory_checks=["wiz"])
            self.assertEqual(answer["state"], "merged")
            self.assertEqual(self.merges(), [{"sha": "abc123", "merge_method": "merge"}])

    def test_advisory_checks_that_are_not_a_list_of_names_are_refused(self):
        self.forge_with()
        answer = self.refusal(advisory_checks="wiz")
        self.assertEqual(answer["refused"], "input")
        self.assertEqual(answer["field"], "advisory_checks")

    def test_a_skipped_or_neutral_check_run_is_green_and_merges(self):
        for conclusion in ("skipped", "neutral"):
            self.calls[:] = []
            self.forge_with(runs=check_runs(("tests", "completed", "success"),
                                            ("ansible", "completed", conclusion)))
            answer = self.green(required_checks=["tests", "ansible"])
            self.assertEqual(answer["state"], "merged", conclusion)
            self.assertEqual(self.merges(), [{"sha": "abc123", "merge_method": "merge"}])

    def test_a_timed_out_check_run_is_red(self):
        self.forge_with(runs=check_runs(("tests", "completed", "timed_out")))
        answer = self.green()
        self.assertEqual(answer["state"], "red")
        self.assertEqual(answer["failed"], ["tests"])
        self.assertEqual(self.merges(), [])

    def test_an_interrupted_check_run_is_interrupted_and_not_merged(self):
        # the kit's build-state table (bench/kit): these three are not red
        for conclusion in ("cancelled", "action_required", "stale"):
            self.forge_with(runs=check_runs(("tests", "completed", conclusion)))
            answer = self.green()
            self.assertEqual(answer["state"], "interrupted", conclusion)
            self.assertEqual(answer["interrupted"], ["tests"])
            self.assertEqual(self.merges(), [])

    def test_a_failed_commit_status_is_red(self):
        self.forge_with(runs=check_runs(("tests", "completed", "success")),
                        statuses=[{"context": "gate", "state": "failure"}])
        answer = self.green(required_checks=["tests", "gate"])
        self.assertEqual(answer["state"], "red")
        self.assertEqual(answer["failed"], ["gate"])
        self.assertEqual(self.merges(), [])

    def test_all_green_merges_with_the_head_sha(self):
        self.forge_with(runs=check_runs(("tests", "completed", "success")),
                        statuses=[{"context": "gate", "state": "success"}])
        answer = self.green(required_checks=["tests", "gate"], method="squash")
        self.assertEqual(answer["state"], "merged")
        self.assertEqual(answer["sha"], "merge999")
        self.assertEqual(self.merges(), [{"sha": "abc123", "merge_method": "squash"}])

    def test_a_pull_request_against_a_work_branch_is_refused_naming_its_parent(self):
        self.forge_with(pr=dict(OPEN_PR, base={"ref": "parent"}),
                        runs=check_runs(("tests", "completed", "success")))
        self.answers["/pulls?"] = ("GET", [dict(GITHUB_PR, number=6, html_url="https://github.com/o/r/pull/6",
                                               head={"ref": "parent", "sha": "p1"})])
        answer = self.refusal()
        self.assertEqual(answer["refused"], "stacked")
        self.assertEqual((answer["parent_branch"], answer["target"]), ("parent", "main"))
        self.assertEqual(answer["parent_pull_request"],
                         {"number": 6, "url": "https://github.com/o/r/pull/6"})
        self.assertIn("#6", answer["reason"])

    def test_a_merged_pull_request_against_a_work_branch_is_not_counted_merged(self):
        self.forge_with(pr=dict(OPEN_PR, base={"ref": "parent"}, merged=True, state="closed"))
        answer = self.refusal()
        self.assertEqual((answer["refused"], answer["parent_pull_request"]), ("stacked", None))

    def test_a_pull_request_whose_base_cannot_be_read_is_refused(self):
        pr = dict(OPEN_PR)
        del pr["base"]
        self.forge_with(pr=pr, runs=check_runs(("tests", "completed", "success")))
        self.assertEqual(self.refusal()["refused"], "destination_unreadable")

    def test_a_merged_or_closed_pull_request_says_so(self):
        self.forge_with(pr=dict(OPEN_PR, merged=True, merge_commit_sha="m1", state="closed"))
        self.assertEqual(self.green()["state"], "merged")
        self.forge_with(pr=dict(OPEN_PR, state="closed"))
        self.assertEqual(self.green()["state"], "closed")
        self.assertEqual(self.merges(), [])

    def test_a_moved_head_is_refused(self):
        self.forge_with(pr=dict(OPEN_PR, head={"ref": "work", "sha": "def456"}),
                        runs=check_runs(("tests", "completed", "success")))
        self.assertEqual(self.refusal()["refused"], "head_moved")

    def test_a_draft_is_refused(self):
        self.forge_with(pr=dict(OPEN_PR, draft=True),
                        runs=check_runs(("tests", "completed", "success")))
        self.assertEqual(self.refusal()["refused"], "draft")

    def test_a_conflict_is_refused(self):
        self.forge_with(pr=dict(OPEN_PR, mergeable=False),
                        runs=check_runs(("tests", "completed", "success")))
        self.assertEqual(self.refusal()["refused"], "not_mergeable")

    def test_a_green_branch_behind_its_base_is_behind_and_not_merged(self):
        self.forge_with(pr=dict(OPEN_PR, mergeable_state="behind"),
                        runs=check_runs(("tests", "completed", "success")))
        answer = self.green()
        self.assertEqual(answer["state"], "behind")
        self.assertEqual(self.merges(), [])

    def unjudged(self, then=None):
        """A green head GitHub has not judged; after one pause it answers `then`."""
        self.forge_with(pr=dict(OPEN_PR, mergeable=None, mergeable_state="unknown"),
                        runs=check_runs(("tests", "completed", "success")))
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            if then:
                self.answers["/pulls/7"] = ("GET", then)
        self.addCleanup(setattr, forge, "_sleep", forge._sleep)
        forge._sleep = sleep

    def test_a_green_head_github_has_not_judged_is_read_again_and_is_behind(self):
        self.unjudged(then=dict(OPEN_PR, mergeable=None, mergeable_state="behind"))
        answer = self.green()
        self.assertEqual(answer["state"], "behind")
        self.assertEqual(self.slept, [forge.RETRY_SECONDS])
        self.assertEqual(self.merges(), [])

    def test_a_green_head_github_judges_clean_on_the_second_read_is_merged(self):
        self.unjudged(then=dict(OPEN_PR, mergeable_state="clean"))
        self.assertEqual(self.green()["state"], "merged")
        self.assertEqual(self.merges(), [{"sha": "abc123", "merge_method": "merge"}])

    def test_a_head_that_moved_before_the_second_read_is_refused(self):
        self.unjudged(then=dict(OPEN_PR, head={"ref": "work", "sha": "def456"}))
        self.assertEqual(self.refusal()["refused"], "head_moved")

    def test_a_green_head_github_never_judges_is_waiting_with_a_reason(self):
        self.unjudged()
        answer = self.green()
        self.assertEqual((answer["state"], answer["pending"]), ("waiting", []))
        self.assertIn("not yet computed", answer["reason"])
        self.assertEqual(self.slept, [forge.RETRY_SECONDS] * (forge.TRIES - 1))
        self.assertEqual(self.merges(), [])

    def test_a_green_head_behind_its_base_is_behind_while_github_computes(self):
        self.forge_with(pr=dict(OPEN_PR, mergeable=None, mergeable_state="unknown"),
                        runs=check_runs(("tests", "completed", "success")))
        self.answers["/compare/main...abc123"] = ("GET", {"behind_by": 2, "ahead_by": 1})
        answer = self.green()
        self.assertEqual(answer["state"], "behind")
        self.assertEqual(self.merges(), [])

    def test_a_green_current_head_waits_while_github_computes(self):
        self.forge_with(pr=dict(OPEN_PR, mergeable=None, mergeable_state="unknown"),
                        runs=check_runs(("tests", "completed", "success")))
        self.answers["/compare/main...abc123"] = ("GET", {"behind_by": 0, "ahead_by": 1})
        answer = self.green()
        self.assertEqual(answer["state"], "waiting")
        self.assertEqual(answer["pending"], [])
        self.assertEqual(self.merges(), [])

    def compares_against(self, base):
        return [path for method, path, body in self.calls
                if path.startswith("/compare/%s..." % base)]

    def test_a_green_head_on_a_master_base_compares_against_master_and_waits(self):
        self.house("master")
        master_pr = dict(OPEN_PR, base={"ref": "master"})
        self.forge_with(pr=dict(master_pr, mergeable=None, mergeable_state="unknown"),
                        runs=check_runs(("tests", "completed", "success")))
        self.answers["/compare/master...abc123"] = ("GET", {"behind_by": 0, "ahead_by": 1})
        answer = self.green()
        self.assertEqual((answer["state"], answer["waits_on"]), ("waiting", "github"))
        self.assertNotEqual(self.compares_against("master"), [])
        self.assertEqual(self.compares_against("main"), [])
        self.assertEqual(self.merges(), [])

    def test_a_clean_head_on_a_master_base_merges(self):
        self.house("master")
        self.forge_with(pr=dict(OPEN_PR, base={"ref": "master"}, mergeable_state="clean"),
                        runs=check_runs(("tests", "completed", "success")))
        self.answers["/compare/master...abc123"] = ("GET", {"behind_by": 0, "ahead_by": 1})
        self.assertEqual(self.green()["state"], "merged")
        self.assertEqual(self.compares_against("main"), [])
        self.assertEqual(self.merges(), [{"sha": "abc123", "merge_method": "merge"}])

    def test_waiting_says_whether_it_waits_on_checks_or_on_github(self):
        self.forge_with(runs=check_runs(("tests", "in_progress", None)))
        answer = self.green()
        self.assertEqual((answer["state"], answer["waits_on"]), ("waiting", "checks"))
        self.unjudged()
        answer = self.green()
        self.assertEqual((answer["state"], answer["waits_on"]), ("waiting", "github"))

    def update_branch(self, status, message):
        def answer(method, url, headers, body=None):
            self.calls.append((method, url.split("/repos/o/r", 1)[-1], body))
            return status, json.dumps({"message": message})
        forge.http = answer
        return self.call("update_branch", number=7, head_sha="abc123")

    def test_update_branch_names_the_head_and_answers_updated(self):
        answer, refused = self.update_branch(202, "Updating pull request branch.")
        self.assertFalse(refused, answer)
        self.assertEqual(answer["state"], "updated")
        self.assertEqual(self.calls, [("PUT", "/pulls/7/update-branch",
                                       {"expected_head_sha": "abc123"})])

    def test_update_branch_of_a_moved_head_is_head_moved(self):
        answer, refused = self.update_branch(
            422, "expected head sha didn't match current head ref.")
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "head_moved")

    def test_update_branch_with_a_conflict_is_not_mergeable(self):
        answer, refused = self.update_branch(422, "merge conflict between base and head")
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "not_mergeable")

    def test_update_branch_of_a_current_branch_is_current(self):
        answer, refused = self.update_branch(422, "There are no new commits on the base branch.")
        self.assertFalse(refused, answer)
        self.assertEqual(answer["state"], "current")

    def close(self, pr=OPEN_PR, **args):
        def answer(method, url, headers, body=None):
            path = url.split("/repos/o/r", 1)[-1]
            self.calls.append((method, path, body))
            if method == "GET" and path == "/pulls/7":
                return 200, json.dumps(pr)
            return (204, "") if method == "DELETE" else (200, "{}")
        forge.http = answer
        args.setdefault("number", 7)
        return self.call("close_pull_request", **args)

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def test_close_posts_the_comment_then_closes(self):
        answer, refused = self.close(head_sha="abc123", comment="Superseded by #8.")
        self.assertFalse(refused, answer)
        self.assertEqual((answer["state"], answer["number"]), ("closed", 7))
        self.assertEqual(self.writes(), [
            ("POST", "/issues/7/comments", {"body": "Superseded by #8."}),
            ("PATCH", "/pulls/7", {"state": "closed"})])

    def test_close_of_a_moved_head_is_head_moved_and_writes_nothing(self):
        answer, refused = self.close(head_sha="def456", comment="gone")
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "head_moved")
        self.assertEqual(self.writes(), [])

    def test_close_of_a_closed_pull_request_answers_closed_and_writes_nothing(self):
        answer, refused = self.close(pr=dict(OPEN_PR, state="closed"), comment="gone")
        self.assertFalse(refused, answer)
        self.assertEqual(answer["state"], "closed")
        self.assertEqual(self.writes(), [])

    def test_close_of_a_merged_pull_request_answers_merged_and_changes_nothing(self):
        merged = dict(OPEN_PR, state="closed", merged=True, merged_at="2026-11-17T00:00:00Z")
        answer, refused = self.close(pr=merged, comment="gone", delete_branch=True)
        self.assertFalse(refused, answer)
        self.assertEqual(answer["state"], "merged")
        self.assertEqual(self.writes(), [])

    def test_close_deletes_a_bench_branch_of_this_repository_when_asked(self):
        head = {"ref": "bench/t1", "sha": "abc123",
                "repo": {"full_name": "o/r", "default_branch": "main"}}
        answer, refused = self.close(pr=dict(OPEN_PR, head=head), delete_branch=True)
        self.assertFalse(refused, answer)
        self.assertTrue(answer["branch_deleted"])
        self.assertEqual(self.writes(), [("PATCH", "/pulls/7", {"state": "closed"}),
                                         ("DELETE", "/git/refs/heads/bench/t1", None)])

    def test_close_keeps_a_branch_outside_the_prefix_another_repository_or_a_default(self):
        for head in ({"ref": "work", "sha": "abc123", "repo": {"full_name": "o/r"}},
                     {"ref": "bench/t1", "sha": "abc123", "repo": {"full_name": "fork/r"}},
                     {"ref": "bench/main", "sha": "abc123",
                      "repo": {"full_name": "o/r", "default_branch": "bench/main"}}):
            self.calls = []
            answer, refused = self.close(pr=dict(OPEN_PR, head=head), delete_branch=True)
            self.assertFalse(refused, answer)
            self.assertFalse(answer["branch_deleted"], head)
            self.assertTrue(answer["kept_because"])
            self.assertEqual(self.writes(), [("PATCH", "/pulls/7", {"state": "closed"})])

    def test_close_refuses_a_bad_input_before_the_forge(self):
        for args, field in (({"number": 0}, "number"), ({"delete_branch": "yes"}, "delete_branch")):
            self.calls = []
            answer, refused = self.close(**args)
            self.assertTrue(refused, answer)
            self.assertEqual((answer["refused"], answer["field"]), ("input", field))
            self.assertEqual(self.calls, [])

    def test_empty_required_checks_is_refused_before_the_forge(self):
        self.forge_with(runs=check_runs(("tests", "completed", "success")))
        answer = self.refusal(required_checks=[])
        self.assertEqual(answer["refused"], "no_required_checks")
        self.assertEqual(self.calls, [])

    def refused_checks(self, conclusion, status="completed"):
        """A private repository: check-runs answers 403, and the gate job
        is read through the Actions API."""
        self.forge_with(runs=check_runs())
        self.answers.update({
            "/commits/abc123/check-runs": ("GET", 403),
            "/actions/runs?": ("GET", {"workflow_runs": [{"id": 51, "head_sha": "abc123"}]}),
            "/actions/runs/51/jobs": ("GET", {"jobs": [
                {"id": 61, "name": "gate", "status": status, "conclusion": conclusion}]}),
        })

    def test_refused_check_runs_are_read_through_actions(self):
        client = forge.GitHub("o", "r")
        self.refused_checks("success")
        self.assertEqual(client.check_states("abc123"), {"gate": "success"})
        self.refused_checks("failure")
        self.assertEqual(client.check_states("abc123"), {"gate": "failure"})
        self.refused_checks(None, status="in_progress")
        self.assertEqual(client.check_states("abc123"), {"gate": "pending"})
        asked = [path for _, path, _ in self.calls]
        self.assertIn("/actions/runs?head_sha=abc123&per_page=100", asked)

    def test_a_gate_green_only_through_actions_merges(self):
        self.refused_checks("success")
        answer = self.green(required_checks=["gate"])
        self.assertEqual(answer["state"], "merged")
        self.assertEqual(self.merges(), [{"sha": "abc123", "merge_method": "merge"}])

    def test_merge_by_house_opens_the_pull_request_without_auto_merge(self):
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        self.assertEqual(answer["landing"]["pull_request"]["number"], 7)
        self.assertIsNone(answer["landing"]["auto_merge"])
        self.assertEqual([body for method, path, body in self.calls if path == GRAPHQL], [])


BITBUCKET_PR = {"id": 7, "state": "OPEN", "title": "t", "links": {"html": {"href": "https://bb/pr/7"}},
                "source": {"branch": {"name": "work"}, "commit": {"hash": "abc123def456"}},
                "destination": {"branch": {"name": "main"}}}
BITBUCKET_HEAD = "abc123def4567890"


class BitbucketCase(LandingCase):

    def setUp(self):
        LandingCase.setUp(self)
        os.environ["BENCH_BITBUCKET_USER"] = "me"
        os.environ["BENCH_BITBUCKET_TOKEN"] = "app-password"
        self.addCleanup(os.environ.pop, "BENCH_BITBUCKET_USER", None)
        self.addCleanup(os.environ.pop, "BENCH_BITBUCKET_TOKEN", None)

    def bitbucket(self, stages=(), **block):
        return self.make({"stages": list(stages), "pull_request": dict(
            {"provider": "bitbucket", "workspace": "w", "repo": "s"}, **block)})


class TestBitbucketStatuses(BitbucketCase):

    def posted(self):
        return [(path, body) for method, path, body in self.calls
                if method == "POST" and path.endswith("/statuses/build")]

    def test_a_landing_posts_each_stage_on_the_pushed_head(self):
        self.bitbucket(STAGES)
        path = self.prepared()
        self.answers = {"/pullrequests?": ("GET", {"values": []}),
                        "/pullrequests": ("POST", BITBUCKET_PR),
                        "/commit/": ("POST", {})}
        self.change(path)
        landing = self.ok("submit", branch="work", message="change one line")["landing"]
        self.assertEqual(landing["state"], "landed")
        head = self.remote_head("work")
        self.assertEqual(self.posted(), [
            ("/commit/%s/statuses/build" % head, {"key": "bench/setup", "state": "SUCCESSFUL",
                                                  "name": "setup", "url": "https://bb/pr/7"}),
            ("/commit/%s/statuses/build" % head, {"key": "bench/test", "state": "SUCCESSFUL",
                                                  "name": "test", "url": "https://bb/pr/7"})])
        self.assertEqual([s["error"] for s in landing["statuses"]], [None, None])

    def test_a_refused_status_post_does_not_fail_the_landing(self):
        self.bitbucket(STAGES)
        path = self.prepared()
        self.answers = {"/pullrequests?": ("GET", {"values": []}),
                        "/pullrequests": ("POST", BITBUCKET_PR),
                        "/commit/": ("POST", 500)}
        self.change(path)
        landing = self.ok("submit", branch="work", message="change one line")["landing"]
        self.assertEqual(landing["state"], "landed")
        self.assertEqual(len(self.posted()), 2)
        self.assertTrue(all("500" in s["error"] for s in landing["statuses"]))

    def test_a_github_landing_posts_no_status(self):
        self.make({"stages": STAGES, "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        landing = self.ok("submit", branch="work", message="change one line")["landing"]
        self.assertEqual(landing["state"], "landed")
        self.assertEqual([c for c in self.calls if "/statuses" in c[1]], [])
        self.assertNotIn("statuses", landing)


def bitbucket_statuses(*items, next_page=None):
    page = {"values": [{"key": key, "state": state} for key, state in items]}
    if next_page:
        page["next"] = next_page
    return page


class TestBitbucketMerge(BitbucketCase):

    def setUp(self):
        BitbucketCase.setUp(self)
        self.bitbucket(close_source_branch=False)

    def forge_with(self, pr=BITBUCKET_PR, statuses=None, merged=None, second=None):
        self.answers = {
            "/pullrequests/7/merge": ("POST", merged if merged is not None
                                      else {"merge_commit": {"hash": "m999"}}),
            "/pullrequests/7": ("GET", pr),
            "/commit/%s/statuses?page=2" % BITBUCKET_HEAD: ("GET", second or bitbucket_statuses()),
            "/commit/%s/statuses" % BITBUCKET_HEAD: ("GET", statuses or bitbucket_statuses()),
        }

    def merge(self, **args):
        args.setdefault("number", 7)
        args.setdefault("head_sha", BITBUCKET_HEAD)
        args.setdefault("required_checks", ["bench/test"])
        return self.call("merge", **args)

    def green(self, **args):
        answer, refused = self.merge(**args)
        self.assertFalse(refused, answer)
        return answer

    def merges(self):
        return [body for method, path, body in self.calls if path.endswith("/merge")]

    def test_all_green_merges_with_the_strategy_and_close_source(self):
        page2 = "https://api.bitbucket.org/2.0/repositories/w/s/commit/%s/statuses?page=2" % BITBUCKET_HEAD
        self.forge_with(statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL"), next_page=page2),
                        second=bitbucket_statuses(("bench/setup", "SUCCESSFUL")))
        answer = self.green(required_checks=["bench/test", "bench/setup"], method="squash")
        self.assertEqual((answer["state"], answer["sha"]), ("merged", "m999"))
        self.assertEqual(self.merges(), [{"merge_strategy": "squash", "close_source_branch": False}])

    def test_a_pull_request_against_a_work_branch_is_refused_naming_its_parent(self):
        self.forge_with(pr=dict(BITBUCKET_PR, destination={"branch": {"name": "parent"}}),
                        statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL")))
        self.answers["/pullrequests?"] = ("GET", {"values": [dict(
            BITBUCKET_PR, id=6, links={"html": {"href": "https://bb/pr/6"}},
            source={"branch": {"name": "parent"}, "commit": {"hash": "p1"}})]})
        answer, refused = self.merge()
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "stacked")
        self.assertEqual(answer["parent_branch"], "parent")
        self.assertEqual(answer["parent_pull_request"], {"number": 6, "url": "https://bb/pr/6"})
        self.assertEqual(self.merges(), [])

    def test_a_pull_request_whose_destination_cannot_be_read_is_refused(self):
        pr = dict(BITBUCKET_PR)
        del pr["destination"]
        self.forge_with(pr=pr, statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL")))
        answer, refused = self.merge()
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "destination_unreadable")
        self.assertEqual(self.merges(), [])

    def test_a_missing_or_running_status_is_waiting(self):
        self.forge_with(statuses=bitbucket_statuses(("bench/setup", "INPROGRESS")))
        answer = self.green(required_checks=["bench/test", "bench/setup"])
        self.assertEqual(answer["state"], "waiting")
        self.assertEqual(answer["pending"], ["bench/test", "bench/setup"])
        self.assertEqual(self.merges(), [])

    def test_a_failed_status_is_red_and_a_stopped_one_is_interrupted(self):
        # the kit's build-state table (bench/kit): STOPPED is interrupted, not red
        self.forge_with(statuses=bitbucket_statuses(("bench/test", "FAILED"), ("lint", "STOPPED")))
        answer = self.green(required_checks=["bench/test", "lint"])
        self.assertEqual(answer["state"], "red")
        self.assertEqual(answer["failed"], ["bench/test"])
        self.assertEqual(self.merges(), [])
        self.forge_with(statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL"), ("lint", "STOPPED")))
        answer = self.green(required_checks=["bench/test", "lint"])
        self.assertEqual(answer["state"], "interrupted")
        self.assertEqual(answer["interrupted"], ["lint"])
        self.assertEqual(self.merges(), [])

    def test_a_failed_advisory_status_is_red(self):
        self.forge_with(statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL"), ("wiz", "FAILED")))
        answer = self.green(advisory_checks=["wiz"])
        self.assertEqual(answer["state"], "red")
        self.assertEqual(answer["failed"], ["wiz"])
        self.assertEqual(self.merges(), [])

    def test_a_pending_or_missing_advisory_status_merges(self):
        for statuses in (bitbucket_statuses(("bench/test", "SUCCESSFUL"), ("wiz", "INPROGRESS")),
                         bitbucket_statuses(("bench/test", "SUCCESSFUL"))):
            self.calls[:] = []
            self.forge_with(statuses=statuses)
            answer = self.green(advisory_checks=["wiz"])
            self.assertEqual(answer["state"], "merged")
            self.assertEqual(len(self.merges()), 1)

    def test_a_moved_head_is_refused(self):
        self.forge_with(pr=dict(BITBUCKET_PR, source={"commit": {"hash": "fff000"}}),
                        statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL")))
        answer, refused = self.merge()
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "head_moved")
        self.assertEqual(self.merges(), [])

    def test_a_declined_or_merged_pull_request_says_so(self):
        self.forge_with(pr=dict(BITBUCKET_PR, state="DECLINED"))
        self.assertEqual(self.green()["state"], "closed")
        self.forge_with(pr=dict(BITBUCKET_PR, state="MERGED", merge_commit={"hash": "m1"}))
        answer = self.green()
        self.assertEqual((answer["state"], answer["sha"]), ("merged", "m1"))
        self.assertEqual(self.merges(), [])

    def test_a_refused_merge_is_merge_refused(self):
        self.forge_with(statuses=bitbucket_statuses(("bench/test", "SUCCESSFUL")), merged=400)
        answer, refused = self.merge()
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "merge_refused")
        self.assertIn("400", answer["reason"])

    def test_no_credential_is_refused_forge(self):
        os.environ.pop("BENCH_BITBUCKET_USER")
        os.environ.pop("BENCH_BITBUCKET_TOKEN")
        # on macOS the client falls back to the keychain: it holds nothing here
        original = forge._keychain_bitbucket
        forge._keychain_bitbucket = lambda: None
        self.addCleanup(setattr, forge, "_keychain_bitbucket", original)
        self.forge_with()
        answer, refused = self.merge()
        self.assertTrue(refused, answer)
        self.assertEqual(answer["refused"], "forge")
        self.assertEqual(self.calls, [])


class TestPullRequestAndFeedback(LandingCase):

    def github(self):
        return self.make({"stages": [], "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})

    def github_auto_merge(self):
        return self.make({"stages": [], "pull_request": {
            "provider": "github", "owner": "o", "repo": "r", "auto_merge": True}})

    def graphql_calls(self):
        return [body for method, path, body in self.calls if path == GRAPHQL]

    def test_the_landing_opens_the_pull_request_one_time(self):
        self.github()
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line",
                         description="the body")
        pr = answer["landing"]["pull_request"]
        self.assertTrue(pr["created"])
        self.assertEqual(pr["url"], "https://github.com/o/r/pull/7")
        self.assertEqual(pr["number"], 7)
        posted = [body for method, path, body in self.calls if method == "POST"]
        self.assertEqual(posted, [{"title": "change one line", "body": "the body",
                                   "head": "work", "base": "main"}])
        # The second landing finds the pull request and does not open another.
        self.answers = {"/pulls?": ("GET", [GITHUB_PR])}
        self.calls = []
        self.change(path, text="alpha\necho\ncharlie\n")
        again = self.ok("submit", branch="work", message="two")
        self.assertFalse(again["landing"]["pull_request"]["created"])
        self.assertEqual([m for m, _, _ in self.calls], ["GET"])

    def test_auto_merge_turns_auto_merge_on_for_the_pull_request(self):
        self.github_auto_merge()
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR),
                        GRAPHQL: ("POST", AUTO_MERGE_ON)}
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        landing = answer["landing"]
        self.assertEqual(landing["steps"][-1]["state"], "passed")
        self.assertEqual(landing["pull_request"]["number"], 7)
        self.assertEqual(landing["auto_merge"], {"enabled": True, "refused": None})
        asked = self.graphql_calls()
        self.assertEqual(len(asked), 1)
        self.assertIn("enablePullRequestAutoMerge", asked[0]["query"])
        self.assertEqual(asked[0]["variables"], {"id": "PR_node_7"})

    def test_a_refused_auto_merge_is_a_finding_and_keeps_the_pull_request(self):
        self.github_auto_merge()
        path = self.prepared()
        refusal = {"errors": [{"message": "Pull request Auto merge is not allowed "
                                          "for this repository"}]}
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR),
                        GRAPHQL: ("POST", refusal)}
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        landing = answer["landing"]
        self.assertEqual(landing["steps"][-1]["state"], "passed")
        self.assertEqual(landing["pull_request"]["number"], 7)
        self.assertFalse(landing["auto_merge"]["enabled"])
        self.assertIn("not allowed", landing["auto_merge"]["refused"])
        self.answers = {"/pulls?": ("GET", [GITHUB_PR])}
        feedback = self.ok("feedback", branch="work")
        self.assertEqual(feedback["pull_request"]["number"], 7)
        found = [f for f in feedback["findings"] if f["source"] == "auto_merge"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["severity"], "warning")
        self.assertIn("not allowed", found[0]["message"])
        self.assertEqual(found[0]["url"], "https://github.com/o/r/pull/7")

    def test_no_auto_merge_in_the_block_asks_the_forge_for_none(self):
        self.github()
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        answer = self.ok("submit", branch="work", message="change one line")
        self.assertEqual(answer["landing"]["pull_request"]["number"], 7)
        self.assertIsNone(answer["landing"]["auto_merge"])
        self.assertEqual(self.graphql_calls(), [])

    def test_pull_request_false_lands_without_one(self):
        self.github()
        path = self.prepared()
        self.change(path)
        answer = self.ok("submit", branch="work", message="quiet", pull_request=False)
        self.assertEqual(answer["landing"]["steps"][-1]["state"], "skipped")
        self.assertEqual(self.calls, [])

    def test_a_forge_refusal_fails_the_pull_request_step(self):
        self.github()
        path = self.prepared()
        self.change(path)
        forge.http = lambda method, url, headers, body=None: (403, '{"message":"no"}')
        answer = self.refused("submit", branch="work", message="x")
        self.assertEqual(answer["step"], "pull_request")
        self.assertIn("refused the credential", answer["reason"])
        self.assertTrue(answer["landing"]["pushed"])

    def test_a_spent_rate_limit_leaves_the_landing_waiting(self):
        self.github()
        path = self.prepared()
        self.change(path)
        spent = forge.Text('{"message":"API rate limit exceeded for user ID 1."}')
        spent.headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1790888400"}
        forge.http = lambda method, url, headers, body=None: (403, spent)
        answer = self.ok("submit", branch="work", message="x")
        landing = answer["landing"]
        self.assertEqual(landing["state"], "waiting")
        self.assertIsNone(landing["failed_step"])
        self.assertEqual(landing["steps"][-1]["state"], "waiting")
        self.assertIn("github's rate limit is spent until 2026-10-01T21:00:00Z", landing["reason"])
        self.assertNotIn("refused the credential", landing["reason"])
        self.assertEqual(landing["retry_at"], "2026-10-01T21:00:00Z")
        self.assertTrue(landing["pushed"])
        # After the reset, a submit of the same commit opens the pull request.
        forge.http = self.fake_http
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        again = self.ok("submit", branch="work", message="x")
        self.assertEqual(again["landing"]["state"], "landed")
        self.assertIsNone(again["landing"]["retry_at"])
        self.assertEqual(again["landing"]["pull_request"]["number"], 7)

    def test_feedback_turns_the_github_answers_into_findings(self):
        self.github()
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        self.ok("submit", branch="work", message="change one line")
        self.answers = {
            "/pulls?": ("GET", [GITHUB_PR]),
            "/actions/runs?": {"workflow_runs": [
                {"id": 11, "run_number": 3, "status": "completed", "conclusion": "failure",
                 "head_sha": "abc123", "html_url": "https://github.com/o/r/actions/runs/11",
                 "name": "tests"}]},
            "/actions/runs/11/jobs": {"jobs": [
                {"id": 21, "name": "unit", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "pytest", "conclusion": "failure"}]}]},
            "/actions/jobs/21/logs": "collected 3 items\nFAILED tests/test_app.py:12: boom\n",
            "/commits/abc123/check-runs": {"check_runs": [
                {"name": "sonar", "status": "completed", "conclusion": "failure",
                 "output": {"title": "Quality gate failed"}, "html_url": "https://sonar/x"}]},
            "/issues/7/comments": [{"id": 1, "user": {"login": "reviewer"}, "body": "please rename",
                                    "created_at": "2026-09-18T00:00:00Z", "html_url": "c1"}],
            "/pulls/7/comments": [{"id": 2, "user": {"login": "reviewer"}, "body": "wrong here",
                                   "path": "docs/a.txt", "line": 2, "created_at": "2026-09-18T00:01:00Z",
                                   "html_url": "c2"}],
        }
        feedback = self.ok("feedback", branch="work")
        self.assertEqual(feedback["pull_request"]["number"], 7)
        self.assertEqual(feedback["unavailable"], [])
        sources = [(f["source"], f["severity"]) for f in feedback["findings"]]
        self.assertEqual(sources, [("pipeline", "error"), ("status", "error"),
                                   ("review", "comment"), ("review", "comment")])
        pipeline = feedback["findings"][0]
        self.assertEqual(pipeline["step"], "unit")
        self.assertEqual(pipeline["locations"], [{"path": "tests/test_app.py", "line": 12}])
        self.assertEqual(feedback["findings"][1]["message"], "Quality gate failed")
        inline = feedback["findings"][3]
        self.assertEqual((inline["path"], inline["line"], inline["author"]), ("docs/a.txt", 2, "reviewer"))
        self.assertEqual(feedback["pipelines"][0]["steps"][0]["failed_steps"], ["pytest"])

    def test_feedback_turns_the_bitbucket_answers_into_findings(self):
        self.make({"stages": [], "pull_request": {"provider": "bitbucket", "workspace": "w", "repo": "s"}})
        os.environ["BENCH_BITBUCKET_USER"] = "me"
        os.environ["BENCH_BITBUCKET_TOKEN"] = "app-password"
        self.addCleanup(os.environ.pop, "BENCH_BITBUCKET_USER", None)
        self.addCleanup(os.environ.pop, "BENCH_BITBUCKET_TOKEN", None)
        path = self.prepared()
        pr = {"id": 547, "state": "OPEN", "title": "t", "links": {"html": {"href": "https://bb/pr/547"}},
              "source": {"branch": {"name": "work"}, "commit": {"hash": "def456"}},
              "destination": {"branch": {"name": "main"}},
              "participants": [{"user": {"display_name": "Ada"}, "approved": False,
                                "state": "changes_requested"}],
              "task_count": 1}
        self.answers = {
            "/pullrequests?": ("GET", {"values": [pr]}),
            "/pipelines/?": {"values": [
                {"uuid": "{p1}", "build_number": 9, "state": {"name": "COMPLETED", "result": {"name": "FAILED"}},
                 "target": {"ref_name": "work", "type": "pipeline_ref_target", "commit": {"hash": "def456"}},
                 "created_on": "2026-09-18T00:00:00Z"},
                {"uuid": "{p0}", "build_number": 8, "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                 "target": {"ref_name": "other"}}]},
            "/pipelines/{p1}/steps/?": {"values": [
                {"uuid": "{s1}", "name": "Install dependencies, lint, build and run tests",
                 "state": {"name": "COMPLETED", "result": {"name": "FAILED"}}, "duration_in_seconds": 300}]},
            "/pipelines/{p1}/steps/{s1}/log": "ruff check src\nsrc/app.py:3:1: E999 bad\n",
            "/commit/def456/statuses": {"values": [
                {"key": "sonar", "name": "SonarCloud", "state": "FAILED", "description": "Quality gate failed",
                 "url": "https://sonar/x"}]},
            "/pullrequests/547/comments": {"values": [
                {"id": 1, "user": {"display_name": "Ada"}, "content": {"raw": "rename this"},
                 "inline": {"path": "src/app.py", "to": 3}, "created_on": "2026-09-18T00:00:00Z",
                 "links": {"html": {"href": "c1"}}},
                {"id": 2, "deleted": True, "content": {"raw": "gone"}}]},
        }
        self.change(path)
        self.ok("submit", branch="work", message="x", pull_request=False)
        feedback = self.ok("feedback", branch="work")
        self.assertEqual(feedback["unavailable"], [])
        self.assertEqual(feedback["pull_request"]["changes_requested"], ["Ada"])
        sources = [f["source"] for f in feedback["findings"]]
        self.assertEqual(sources, ["review", "pipeline", "status", "review"])
        self.assertEqual(feedback["findings"][0]["message"], "changes requested by Ada")
        self.assertEqual(feedback["findings"][1]["locations"], [{"path": "src/app.py", "line": 3}])
        self.assertEqual(feedback["findings"][1]["url"], "https://bitbucket.org/w/s/pipelines/results/9")
        self.assertEqual(len(feedback["pipelines"]), 1)
        self.assertEqual(len(feedback["comments"]), 1)
        self.assertNotIn("app-password", json.dumps(feedback))

    def test_feedback_names_what_it_cannot_reach(self):
        self.github()
        path = self.prepared()
        self.change(path)
        self.ok("submit", branch="work", message="x", pull_request=False)
        forge.http = lambda method, url, headers, body=None: (500, "down")
        feedback = self.ok("feedback", branch="work")
        self.assertIsNone(feedback["pull_request"])
        self.assertTrue(any(item.startswith("pull_request:") for item in feedback["unavailable"]))
        self.assertTrue(any(item.startswith("pipelines:") for item in feedback["unavailable"]))
        self.assertEqual(feedback["findings"], [])

    def two_workflows(self, extra):
        """Submits, then answers two runs on the head: image (newest, green) and tests (red)."""
        self.github()
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        self.ok("submit", branch="work", message="change one line")
        self.answers = {
            "/pulls?": ("GET", [GITHUB_PR]),
            "/actions/runs?": {"workflow_runs": [
                {"id": 423, "run_number": 5, "status": "completed", "conclusion": "success",
                 "head_sha": "abc123", "html_url": "https://github.com/o/r/actions/runs/423",
                 "name": "image"},
                {"id": 614, "run_number": 9, "status": "completed", "conclusion": "failure",
                 "head_sha": "abc123", "html_url": "https://github.com/o/r/actions/runs/614",
                 "name": "tests"}]},
            "/actions/runs/614/jobs": {"jobs": [
                {"id": 31, "name": "test-factory", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "clojure -M:test", "conclusion": "failure"}]}]},
            "/issues/7/comments": [],
            "/pulls/7/comments": [],
        }
        self.answers.update(extra)
        self.calls = []
        return self.ok("feedback", branch="work")

    def test_feedback_reads_the_red_pipeline_when_a_newer_one_is_green(self):
        log = ("\nFAIL in (factory-test) (factory_test.clj:12)\nexpected: 1\n  actual: 2\n"
               "\nRan 40 tests containing 90 assertions.\n1 failures, 0 errors.\n")
        feedback = self.two_workflows({
            "/actions/jobs/31/logs": log,
            "/commits/abc123/check-runs": {"check_runs": [
                {"name": "image", "status": "completed", "conclusion": "success",
                 "html_url": "https://github.com/o/r/actions/runs/423/job/30"},
                {"name": "test-factory", "status": "completed", "conclusion": "failure",
                 "html_url": "https://github.com/o/r/actions/runs/614/job/31"}]},
        })
        self.assertEqual(feedback["unavailable"], [])
        pipeline = [f for f in feedback["findings"] if f["source"] == "pipeline"]
        self.assertEqual(len(pipeline), 1)
        self.assertEqual(pipeline[0]["step"], "test-factory")
        self.assertEqual(pipeline[0]["url"], "https://github.com/o/r/actions/runs/614")
        self.assertIn("FAIL in (factory-test)", pipeline[0]["message"])
        status = [f for f in feedback["findings"] if f["source"] == "status"]
        self.assertEqual(len(status), 1)
        self.assertEqual(status[0]["log_in"], {"source": "pipeline", "step": "test-factory",
                                               "url": "https://github.com/o/r/actions/runs/614"})
        asked = [path for _, path, _ in self.calls]
        self.assertNotIn("/actions/runs/423/jobs?per_page=50", asked)
        self.assertTrue(any(path.startswith("/actions/runs/614/jobs") for path in asked))

    def test_a_failed_status_with_no_fetchable_log_is_unavailable(self):
        # No answer for /actions/jobs/31/logs: the forge gives 404.
        feedback = self.two_workflows({
            "/commits/abc123/check-runs": {"check_runs": [
                {"name": "test-factory", "status": "completed", "conclusion": "failure",
                 "html_url": "https://github.com/o/r/actions/runs/614/job/31"},
                {"name": "gate", "status": "completed", "conclusion": "failure",
                 "html_url": "https://github.com/o/r/actions/runs/700/job/77"}]},
        })
        unavailable = feedback["unavailable"]
        self.assertTrue(any(item.startswith("log: tests test-factory: github has no") for item in unavailable),
                        unavailable)
        self.assertTrue(any(item.startswith("log: gate:") for item in unavailable), unavailable)
        status = [f for f in feedback["findings"] if f["source"] == "status"]
        self.assertEqual([f["name"] for f in status], ["test-factory", "gate"])
        self.assertNotIn("log_in", status[0])

    def test_feedback_on_a_private_repository_reads_the_jobs_through_actions(self):
        # check-runs refuses the fine-grained token; the Actions jobs stand in.
        feedback = self.two_workflows({
            "/actions/jobs/31/logs": "FAIL in (factory-test) (factory_test.clj:12)\n",
            "/commits/abc123/check-runs": ("GET", 403),
            "/actions/runs/423/jobs": {"jobs": [
                {"id": 30, "name": "image", "status": "completed", "conclusion": "success",
                 "html_url": "https://github.com/o/r/actions/runs/423/job/30"}]},
        })
        self.assertEqual(feedback["unavailable"], [])
        self.assertEqual([s["name"] for s in feedback["statuses"]], ["image", "test-factory"])
        status = [f for f in feedback["findings"] if f["source"] == "status"]
        self.assertEqual([f["name"] for f in status], ["test-factory"])
        self.assertEqual(status[0]["log_in"]["step"], "test-factory")
        pipeline = [f for f in feedback["findings"] if f["source"] == "pipeline"]
        self.assertIn("FAIL in (factory-test)", pipeline[0]["message"])

    def submitted(self):
        """Submits one change on a GitHub repository. Gives the pushed head."""
        self.github()
        path = self.prepared()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        self.change(path)
        return self.ok("submit", branch="work", message="change one line")["commit"]

    def one_run(self, head, jobs):
        """Answers one failed run of workflow tests on head, with these jobs."""
        self.answers = {
            "/pulls?": ("GET", [GITHUB_PR]),
            "/actions/runs/11/rerun-failed-jobs": ("POST", {}),
            "/actions/runs/11/jobs": ("GET", {"jobs": jobs}),
            "/actions/runs?": ("GET", {"workflow_runs": [
                {"id": 11, "run_number": 3, "status": "completed", "conclusion": "failure",
                 "head_sha": head, "html_url": "https://github.com/o/r/actions/runs/11",
                 "name": "tests"}]}),
            "/commits/%s/check-runs" % head: ("GET", {"check_runs": [
                {"name": job["name"], "status": "completed", "conclusion": job["conclusion"],
                 "html_url": "https://github.com/o/r/actions/runs/11/job/%s" % job["id"]}
                for job in jobs]}),
            "/issues/7/comments": ("GET", []),
            "/pulls/7/comments": ("GET", []),
        }
        self.calls = []

    def reruns(self):
        return [path for method, path, _ in self.calls if method == "POST"]

    DEAD_JOBS = [
        {"id": 21, "name": "unit", "status": "completed", "conclusion": "failure",
         "steps": [{"name": "Set up job", "conclusion": "success"},
                   {"name": "Run actions/checkout@v4", "conclusion": "failure"},
                   {"name": "Run tests", "conclusion": "skipped"}]},
        {"id": 22, "name": "lint", "status": "completed", "conclusion": "cancelled",
         "steps": [{"name": "Set up job", "conclusion": "success"},
                   {"name": "Run ruff", "conclusion": "cancelled"}]}]
    RED_JOBS = [
        {"id": 21, "name": "unit", "status": "completed", "conclusion": "failure",
         "steps": [{"name": "Set up job", "conclusion": "success"},
                   {"name": "Run tests", "conclusion": "failure"}]},
        {"id": 22, "name": "lint", "status": "completed", "conclusion": "cancelled",
         "steps": []}]

    def test_rerun_starts_an_interrupted_run_once_per_head(self):
        head = self.submitted()
        self.one_run(head, self.DEAD_JOBS)
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["run_id"], 11)
        self.assertEqual(answer["head"], head)
        self.assertEqual(answer["runs"][0]["jobs"], ["unit", "lint"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])
        again = self.refused("rerun", branch="work")
        self.assertEqual(again["refused"], "already_rerun")
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_refuses_a_run_with_a_red_test_step(self):
        head = self.submitted()
        self.one_run(head, self.RED_JOBS)
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["unit"])
        self.assertEqual(self.reruns(), [])

    # the containers did not start, and the crash report ran on no checkout
    UNSTARTED_JOBS = [
        {"id": 21, "name": "test-queue (shard 1)", "status": "completed", "conclusion": "failure",
         "steps": [{"name": "Set up job", "conclusion": "success"},
                   {"name": "Initialize containers", "conclusion": "failure"},
                   {"name": "Run actions/checkout@v4", "conclusion": "skipped"},
                   {"name": "Run tests", "conclusion": "skipped"},
                   {"name": "JVM crash report", "conclusion": "failure"},
                   {"name": "Stop containers", "conclusion": "success"},
                   {"name": "Complete job", "conclusion": "success"}]}]
    # the tests ran and went red, and the crash report after them failed too
    RED_REPORT_JOBS = [
        {"id": 21, "name": "test-queue (shard 1)", "status": "completed", "conclusion": "failure",
         "steps": [{"name": "Set up job", "conclusion": "success"},
                   {"name": "Initialize containers", "conclusion": "success"},
                   {"name": "Run actions/checkout@v4", "conclusion": "success"},
                   {"name": "Run tests", "conclusion": "failure"},
                   {"name": "JVM crash report", "conclusion": "failure"}]}]

    def test_rerun_starts_a_job_that_failed_before_its_test_step(self):
        head = self.submitted()
        self.one_run(head, self.UNSTARTED_JOBS)
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["run_id"], 11)
        self.assertEqual(answer["runs"][0]["jobs"], ["test-queue (shard 1)"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_with_run_id_answers_the_same_for_a_job_that_failed_before_its_test_step(self):
        head = self.submitted()
        self.one_run(head, self.UNSTARTED_JOBS)
        answer = self.ok("rerun", branch="work", run_id=11)
        self.assertEqual(answer["run_id"], 11)
        self.assertEqual(answer["runs"][0]["jobs"], ["test-queue (shard 1)"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_refuses_a_red_test_step_with_a_failed_crash_report_after_it(self):
        head = self.submitted()
        self.one_run(head, self.RED_REPORT_JOBS)
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["test-queue (shard 1)"])
        self.assertEqual(self.reruns(), [])

    GATE = {"id": 23, "name": "gate", "status": "completed", "conclusion": "failure",
            "steps": [{"name": "Set up job", "conclusion": "success"},
                      {"name": "Every suite passed", "conclusion": "failure"}]}
    CUT_JOBS = [
        {"id": 21, "name": "unit", "status": "completed", "conclusion": "success", "steps": []},
        {"id": 22, "name": "lint", "status": "completed", "conclusion": "cancelled", "steps": []}]
    WORKFLOW = ("jobs:\n  unit:\n    steps: []\n  lint:\n    steps: []\n"
                "  gate:\n    needs: [unit, lint]\n    if: always()\n    steps: []\n")

    def gated_run(self, head, jobs, workflow=None):
        """Answers one failed run on head: these jobs, and a gate job that needs them."""
        self.one_run(head, jobs + [self.GATE])
        self.answers["/contents/.github/workflows/tests.yml"] = ("GET", {
            "content": base64.b64encode((workflow or self.WORKFLOW).encode()).decode()})
        self.answers["/actions/runs/11"] = ("GET", {
            "id": 11, "head_sha": head, "path": ".github/workflows/tests.yml"})

    def test_rerun_starts_a_run_red_only_by_cancelled_suites(self):
        head = self.submitted()
        self.gated_run(head, self.CUT_JOBS)
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["lint", "gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])
        again = self.refused("rerun", branch="work")
        self.assertEqual(again["refused"], "already_rerun")

    def test_rerun_refuses_a_red_test_beside_a_cancelled_sibling_and_its_gate(self):
        head = self.submitted()
        self.gated_run(head, self.RED_JOBS)
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["unit", "gate"])
        self.assertEqual(self.reruns(), [])

    def test_rerun_starts_a_gate_over_a_cancelled_job_of_a_reusable_workflow(self):
        head = self.submitted()
        self.gated_run(head, [
            {"id": 21, "name": "suites / unit", "status": "completed", "conclusion": "success", "steps": []},
            {"id": 22, "name": "suites / lint", "status": "completed", "conclusion": "cancelled", "steps": []}],
            workflow=("jobs:\n  suites:\n    uses: ./.github/workflows/suites.yml\n"
                      "  gate:\n    needs: suites\n    if: always()\n    steps: []\n"))
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["suites / lint", "gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    SUITES = ("jobs:\n  unit:\n    steps: []\n  lint:\n    steps: []\n"
              "  gate:\n    needs: [unit, lint]\n    if: always()\n    steps: []\n")

    def called_gate_run(self, head, unit, leg="", lint="cancelled", more=()):
        """Answers one failed run on head whose gate is a job of the reusable workflow it calls.
        With leg, the caller is a matrix job, and GitHub names its jobs `suites (x) / job`."""
        self.one_run(head, [
            {"id": 21, "name": "suites%s / unit" % leg, "status": "completed", "conclusion": unit,
             "steps": [{"name": "Run tests", "conclusion": unit}]},
            {"id": 22, "name": "suites%s / lint" % leg, "status": "completed", "conclusion": lint, "steps": []},
            dict(self.GATE, name="suites%s / gate" % leg)] + list(more))
        self.answers["/contents/.github/workflows/tests.yml"] = ("GET", {"content": base64.b64encode(
            b"jobs:\n  suites:\n    uses: ./.github/workflows/suites.yml\n").decode()})
        self.answers["/contents/.github/workflows/suites.yml"] = ("GET", {
            "content": base64.b64encode(self.SUITES.encode()).decode()})
        self.answers["/actions/runs/11"] = ("GET", {
            "id": 11, "head_sha": head, "path": ".github/workflows/tests.yml"})

    def test_rerun_starts_a_gate_inside_a_reusable_workflow_over_a_cancelled_sibling(self):
        head = self.submitted()
        self.called_gate_run(head, "success")
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["suites / lint", "suites / gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_refuses_a_red_test_inside_a_reusable_workflow_beside_its_gate(self):
        head = self.submitted()
        self.called_gate_run(head, "failure")
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["suites / unit", "suites / gate"])
        self.assertEqual(self.reruns(), [])

    def test_rerun_starts_a_gate_inside_a_reusable_workflow_whose_caller_is_a_matrix_job(self):
        head = self.submitted()
        self.called_gate_run(head, "success", leg=" (x)")
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["suites (x) / lint", "suites (x) / gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_refuses_a_matrix_leg_gate_red_beside_a_cancelled_job_of_another_leg(self):
        head = self.submitted()
        self.called_gate_run(head, "success", leg=" (x)", lint="success", more=[
            {"id": 25, "name": "suites (y) / lint", "status": "completed", "conclusion": "cancelled", "steps": []}])
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["suites (x) / gate"])
        self.assertEqual(self.reruns(), [])

    def test_rerun_starts_a_gate_two_reusable_workflows_deep_over_a_cancelled_sibling(self):
        head = self.submitted()
        self.one_run(head, [
            {"id": 21, "name": "outer / inner / unit", "status": "completed", "conclusion": "success",
             "steps": [{"name": "Run tests", "conclusion": "success"}]},
            {"id": 22, "name": "outer / inner / lint", "status": "completed", "conclusion": "cancelled", "steps": []},
            dict(self.GATE, name="outer / inner / gate")])
        self.answers["/contents/.github/workflows/tests.yml"] = ("GET", {"content": base64.b64encode(
            b"jobs:\n  outer:\n    uses: ./.github/workflows/outer.yml\n").decode()})
        self.answers["/contents/.github/workflows/outer.yml"] = ("GET", {"content": base64.b64encode(
            b"jobs:\n  inner:\n    uses: ./.github/workflows/suites.yml\n").decode()})
        self.answers["/contents/.github/workflows/suites.yml"] = ("GET", {
            "content": base64.b64encode(self.SUITES.encode()).decode()})
        self.answers["/actions/runs/11"] = ("GET", {
            "id": 11, "head_sha": head, "path": ".github/workflows/tests.yml"})
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["outer / inner / lint", "outer / inner / gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def inner_leg_gate_run(self, head, lint="cancelled", more=(), leg="outer / inner (x)"):
        """Answers one failed run on head whose gate is two reusable workflows deep, and whose
        inner caller is a matrix job: GitHub names its jobs `outer / inner (x) / job`, or
        `outer (a) / inner (b) / job` when the outer caller is one too."""
        self.one_run(head, [
            {"id": 21, "name": leg + " / unit", "status": "completed", "conclusion": "success",
             "steps": [{"name": "Run tests", "conclusion": "success"}]},
            {"id": 22, "name": leg + " / lint", "status": "completed", "conclusion": lint, "steps": []},
            dict(self.GATE, name=leg + " / gate")] + list(more))
        self.answers["/contents/.github/workflows/tests.yml"] = ("GET", {"content": base64.b64encode(
            b"jobs:\n  outer:\n    uses: ./.github/workflows/outer.yml\n").decode()})
        self.answers["/contents/.github/workflows/outer.yml"] = ("GET", {"content": base64.b64encode(
            b"jobs:\n  inner:\n    uses: ./.github/workflows/suites.yml\n").decode()})
        self.answers["/contents/.github/workflows/suites.yml"] = ("GET", {
            "content": base64.b64encode(self.SUITES.encode()).decode()})
        self.answers["/actions/runs/11"] = ("GET", {
            "id": 11, "head_sha": head, "path": ".github/workflows/tests.yml"})

    def test_rerun_starts_a_gate_whose_inner_caller_is_a_matrix_job_over_a_cancelled_sibling(self):
        head = self.submitted()
        self.inner_leg_gate_run(head)
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["outer / inner (x) / lint", "outer / inner (x) / gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_refuses_an_inner_leg_gate_red_beside_a_cancelled_job_of_another_leg(self):
        head = self.submitted()
        self.inner_leg_gate_run(head, lint="success", more=[
            {"id": 25, "name": "outer / inner (y) / lint", "status": "completed", "conclusion": "cancelled",
             "steps": []}])
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["outer / inner (x) / gate"])
        self.assertEqual(self.reruns(), [])

    def test_rerun_starts_a_gate_whose_callers_are_matrix_jobs_at_two_levels_over_a_cancelled_sibling(self):
        head = self.submitted()
        self.inner_leg_gate_run(head, leg="outer (a) / inner (b)")
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["outer (a) / inner (b) / lint", "outer (a) / inner (b) / gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_refuses_a_two_level_leg_gate_red_beside_a_cancelled_job_of_another_inner_leg(self):
        head = self.submitted()
        self.inner_leg_gate_run(head, lint="success", leg="outer (a) / inner (b)", more=[
            {"id": 25, "name": "outer (a) / inner (c) / lint", "status": "completed", "conclusion": "cancelled",
             "steps": []}])
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "red")
        self.assertEqual(answer["jobs"], ["outer (a) / inner (b) / gate"])
        self.assertEqual(self.reruns(), [])

    def test_rerun_starts_a_gate_over_a_gate_that_github_lists_first(self):
        head = self.submitted()
        self.gated_run(head, [dict(self.GATE, id=24, name="all")] + self.CUT_JOBS,
                       workflow=self.WORKFLOW + "  all:\n    needs: gate\n    if: always()\n    steps: []\n")
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["all", "lint", "gate"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_feedback_names_the_cancellation_of_a_run_red_only_by_cancelled_suites(self):
        self.submitted()
        self.gated_run("abc123", self.CUT_JOBS)
        feedback = self.ok("feedback", branch="work")
        sources = [(f["source"], f["severity"]) for f in feedback["findings"]]
        self.assertEqual(sources, [("pipeline", "interrupted"), ("status", "interrupted")])
        message = feedback["findings"][0]["message"]
        self.assertTrue(message.startswith("ci: interrupted: lint cancelled"), message)
        self.assertIn("no log: call rerun and the bench reruns it", message)
        self.assertIn("gate is red only because they did not finish", message)
        self.assertEqual(feedback["findings"][0]["jobs"], ["lint", "gate"])
        self.assertFalse(any("/logs" in path for _, path, _ in self.calls))

    def test_rerun_refused_by_github_names_the_missing_actions_write(self):
        head = self.submitted()
        self.one_run(head, self.DEAD_JOBS)
        self.answers["/actions/runs/11/rerun-failed-jobs"] = ("POST", 403)
        answer = self.refused("rerun", branch="work")
        self.assertEqual(answer["refused"], "token_lacks_actions_write")
        self.assertIn("Actions: read and write", answer["reason"])

    def test_rerun_refuses_a_head_that_is_not_pushed_or_not_interrupted(self):
        self.github()
        self.prepared()
        self.assertEqual(self.refused("rerun", branch="work")["refused"], "not_pushed")
        head = self.submitted()
        self.one_run(head, [{"id": 21, "name": "unit", "status": "completed",
                             "conclusion": "success", "steps": []}])
        self.assertEqual(self.refused("rerun", branch="work")["refused"], "nothing_interrupted")
        self.assertEqual(self.reruns(), [])

    def test_rerun_of_a_run_on_the_own_head_is_accepted_once(self):
        head = self.submitted()
        self.one_run(head, self.RED_JOBS)
        answer = self.ok("rerun", branch="work", run_id=11)
        self.assertEqual(answer["run_id"], 11)
        self.assertEqual(answer["head"], head)
        self.assertEqual(answer["runs"][0]["jobs"], ["unit", "lint"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])
        again = self.refused("rerun", branch="work", run_id=11)
        self.assertEqual(again["refused"], "already_rerun")
        self.assertIn("a second failure is real", again["reason"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_rerun_of_a_run_on_another_head_is_refused(self):
        self.submitted()
        self.one_run("0" * 40, self.DEAD_JOBS)
        answer = self.refused("rerun", branch="work", run_id=11)
        self.assertEqual(answer["refused"], "not_own_head")
        self.assertEqual(self.reruns(), [])

    def test_rerun_of_the_head_counts_for_its_runs(self):
        head = self.submitted()
        self.one_run(head, self.DEAD_JOBS)
        self.ok("rerun", branch="work")
        again = self.refused("rerun", branch="work", run_id=11)
        self.assertEqual(again["refused"], "already_rerun")
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_feedback_marks_an_interrupted_run_and_a_red_one_as_red(self):
        self.submitted()
        self.one_run("abc123", self.DEAD_JOBS)
        feedback = self.ok("feedback", branch="work")
        sources = [(f["source"], f["severity"]) for f in feedback["findings"]]
        # the cancelled lint job is no failed status; the unit job's is
        self.assertEqual(sources, [("pipeline", "interrupted"), ("status", "interrupted")])
        self.assertTrue(feedback["findings"][0]["message"].startswith("ci: interrupted"))
        self.assertEqual(feedback["findings"][0]["jobs"], ["unit", "lint"])
        self.assertFalse(any("/logs" in path for _, path, _ in self.calls))
        self.one_run("abc123", self.RED_JOBS)
        feedback = self.ok("feedback", branch="work")
        severities = [f["severity"] for f in feedback["findings"]]
        self.assertIn("error", severities)
        self.assertNotIn("interrupted", severities)

    def fetch_log(self, rows):
        stamp = "2026-10-18T10:00:01.0000000Z "
        self.answers["/actions/jobs/21/logs"] = "".join(stamp + row + "\n" for row in rows)

    MAVEN_403 = (
        "##[group]Run clojure -M:test", "##[endgroup]",
        "Error building classpath. Could not transfer artifact org.clojure:tools.cli:jar:1.1.230 "
        "from/to central (https://repo1.maven.org/maven2/): status code: 403, reason phrase: Forbidden (403)",
        "##[error]Process completed with exit code 1.")
    REGISTRY_429 = (
        "##[group]Run docker build .", "##[endgroup]",
        "ERROR: failed to solve: node:20: unexpected status from HEAD request to "
        "https://registry-1.docker.io/v2/library/node/manifests/20: 429 Too Many Requests",
        "toomanyrequests: You have reached your pull rate limit.",
        "##[error]Process completed with exit code 1.")

    def assert_fetch_is_rerun(self, rows):
        head = self.submitted()
        self.one_run("abc123", self.RED_JOBS[:1])
        self.fetch_log(rows)
        feedback = self.ok("feedback", branch="work")
        sources = [(f["source"], f["severity"]) for f in feedback["findings"]]
        self.assertEqual(sources, [("pipeline", "interrupted"), ("status", "interrupted")])
        for finding in feedback["findings"]:
            self.assertTrue(finding["message"].startswith("ci: interrupted: dependency fetch"),
                            finding["message"])
        self.one_run(head, self.RED_JOBS[:1])
        self.fetch_log(rows)
        answer = self.ok("rerun", branch="work")
        self.assertEqual(answer["runs"][0]["jobs"], ["unit"])
        self.assertEqual(self.reruns(), ["/actions/runs/11/rerun-failed-jobs"])

    def test_a_maven_403_building_the_classpath_is_rerun_as_interrupted(self):
        self.assert_fetch_is_rerun(self.MAVEN_403)

    def test_a_registry_429_in_the_build_is_rerun_as_interrupted(self):
        self.assert_fetch_is_rerun(self.REGISTRY_429)

    def test_a_failing_test_beside_a_fetch_error_stays_a_red_test_step(self):
        rows = self.MAVEN_403[:3] + ("FAIL in (factory-test) (factory_test.clj:12)",
                                     "Ran 4 tests containing 9 assertions.", "1 failures, 0 errors.")
        head = self.submitted()
        self.one_run("abc123", self.RED_JOBS[:1])
        self.fetch_log(rows)
        feedback = self.ok("feedback", branch="work")
        severities = [f["severity"] for f in feedback["findings"]]
        self.assertIn("error", severities)
        self.assertNotIn("interrupted", severities)
        self.one_run(head, self.RED_JOBS[:1])
        self.fetch_log(rows)
        self.assertEqual(self.refused("rerun", branch="work")["refused"], "red")
        self.assertEqual(self.reruns(), [])

    def test_the_log_tail_keeps_the_test_report(self):
        head = "FAIL in (factory-test) (factory_test.clj:12)\nexpected: 1\n  actual: 2\n"
        noise = "".join("compiling namespace %d of the build\n" % i for i in range(400))
        text = "setup\n" + head + noise + "Ran 40 tests containing 90 assertions.\n1 failures, 0 errors.\n"
        cut = tools.log_tail(text, 1024)
        self.assertLessEqual(len(cut.encode("utf-8")), 1024)
        for marker in ("FAIL in (factory-test)", "expected: 1", "actual: 2", "Ran 40 tests", "1 failures"):
            self.assertIn(marker, cut)
        self.assertIn("...", cut)
        self.assertEqual(tools.log_tail("short\n", 1024), "short\n")
        plain = "x\n" * 2000
        self.assertEqual(tools.log_tail(plain, 256), tools.landing_module.tail(plain, 256))

    def test_the_log_tail_finds_the_failure_in_a_colored_kaocha_log(self):
        report = (
            "\x1b[31mERROR\x1b[m in waymark10.law-scenarios-test/the-tier-is-declared-never-sniffed (types.clj:13)\n"
            "Uncaught exception, not in assertion.\n"
            "clojure.lang.ExceptionInfo: the tier was sniffed {:tier :gold}\n"
            " at waymark10.types$tier.invokeStatic (types.clj:13)\n"
            " at waymark10.law_scenarios_test$fn__4211.invoke (law_scenarios_test.clj:88)\n")
        progress = "".join("\x1b[32m.\x1b[m waymark10.shard-test/case-%d passed\n" % i for i in range(300))
        summary = "\x1b[31m171 tests, 983 assertions, 1 errors, 0 failures.\x1b[m\n"
        noise = "".join("Stop and remove container: postgres-%04d service cleanup\n" % i for i in range(120))
        text = "setup\n" + report + progress + summary + noise
        self.assertGreater(len(noise.encode("utf-8")), 4096)
        cut = tools.log_tail(text, 4096)
        self.assertLessEqual(len(cut.encode("utf-8")), 4096)
        self.assertNotIn("\x1b", cut)
        for marker in ("ERROR in waymark10.law-scenarios-test/the-tier-is-declared-never-sniffed",
                       "Uncaught exception", "ExceptionInfo: the tier was sniffed",
                       "171 tests, 983 assertions, 1 errors, 0 failures."):
            self.assertIn(marker, cut)
        self.assertEqual(tools.log_tail("\x1b[31mshort\x1b[m\n", 1024), "short\n")

    def test_the_log_tail_of_a_failed_lint_step_is_its_findings_not_the_cleanup(self):
        stamp = "2026-09-30T10:00:01.0000000Z "
        step = "".join(stamp + line + "\n" for line in (
            "##[group]Run actionlint", "actionlint", "##[endgroup]",
            ".github/workflows/image.yml:12:9: shellcheck reported issue SC2086 [shellcheck]",
            "##[error]Process completed with exit code 1."))
        cleanup = "".join(stamp + "Post job cleanup: removing file %d\n" % i for i in range(200))
        cut = tools.log_tail("setup\n" + step + cleanup, 1024)
        self.assertIn(".github/workflows/image.yml:12:9: shellcheck reported issue SC2086", cut)
        self.assertTrue(cut.endswith("##[error]Process completed with exit code 1."))
        self.assertNotIn("Post job cleanup", cut)


class TestLog(LandingCase):
    """The log tool reads one job's log a small answer at a time."""

    JOB = "test10 (shard 8)"

    def setUp(self):
        super().setUp()
        self.make({"stages": [], "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})
        self.prepared()
        stamp = "2026-09-28T10:00:00.1234567Z "
        rows = (["setup",
                 "\x1b[31mERROR\x1b[m in waymark10.law-scenarios-test/the-tier-is-declared-never-sniffed (types.clj:13)",
                 "Uncaught exception, not in assertion.",
                 "clojure.lang.ExceptionInfo: the tier was sniffed {:tier :gold}",
                 " at waymark10.types$tier.invokeStatic (types.clj:13)"]
                + ["\x1b[32m.\x1b[m waymark10.shard-test/case-%d passed" % i for i in range(300)]
                + ["\x1b[31m171 tests, 983 assertions, 1 errors, 0 failures.\x1b[m", "x" * 1000]
                + ["Stop and remove container: postgres-%04d service cleanup" % i for i in range(120)])
        self.answers = {
            "/pulls?": ("GET", [GITHUB_PR]),
            "/actions/runs?": {"workflow_runs": [
                {"id": 11, "run_number": 3, "status": "completed", "conclusion": "failure",
                 "head_sha": "abc123", "html_url": "https://github.com/o/r/actions/runs/11",
                 "name": "tests"}]},
            "/actions/runs/11/jobs": {"jobs": [
                {"id": 21, "name": self.JOB, "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "kaocha", "conclusion": "failure"}]},
                {"id": 22, "name": "lint", "status": "completed", "conclusion": "success",
                 "steps": [{"name": "lint", "conclusion": "success"}]}]},
            "/actions/jobs/21/logs": "".join(stamp + row + "\n" for row in rows),
        }

    def fetches(self):
        return len([path for method, path, body in self.calls if path.startswith("/actions/jobs/21/logs")])

    def texts(self, answer, key):
        return [item["text"] for item in answer[key]]

    def test_without_a_job_the_log_lists_the_jobs(self):
        answer = self.ok("log", branch="work")
        jobs = {job["job"]: job for job in answer["jobs"]}
        self.assertEqual(jobs[self.JOB]["result"], "failure")
        self.assertEqual(jobs[self.JOB]["lines"], 427)
        self.assertIsNone(jobs["lint"]["lines"])

    def test_a_run_id_names_the_run_whose_jobs_the_log_reads(self):
        answer = self.ok("log", branch="work", run_id=11)
        self.assertEqual([job["job"] for job in answer["jobs"]], [self.JOB, "lint"])
        marked = self.ok("log", branch="work", run_id=11, job=self.JOB, mode="markers")
        self.assertEqual(marked["job"], self.JOB)
        refused = self.refused("log", branch="work", run_id=12)
        self.assertEqual(refused["refused"], "run")
        self.assertEqual(refused["runs"], [11])

    def test_the_base_branch_lists_the_jobs_of_its_newest_runs(self):
        answer = self.ok("log", branch="main")
        self.assertEqual([job["job"] for job in answer["jobs"]], [self.JOB, "lint"])
        self.assertTrue(any(path.startswith("/actions/runs?") and "branch=main" in path
                            for method, path, body in self.calls))

    def test_runs_lists_the_newest_runs_of_a_workflow_with_their_jobs(self):
        def run(run_id, name, conclusion):
            return {"id": run_id, "run_number": run_id, "status": "completed",
                    "conclusion": conclusion, "head_sha": "sha%d" % run_id, "name": name,
                    "html_url": "https://github.com/o/r/actions/runs/%d" % run_id}

        self.answers["/actions/runs?"] = {"workflow_runs": [
            run(15, "tests", "success"), run(14, "image", "failure"),
            run(13, "tests", "success"), run(12, "tests", "failure")]}
        for run_id, conclusion in ((15, "success"), (13, "success"), (12, "failure")):
            self.answers["/actions/runs/%d/jobs" % run_id] = {"jobs": [
                {"id": run_id * 10, "name": "ui-access", "status": "completed",
                 "conclusion": conclusion, "steps": []}]}
        answer = self.ok("log", branch="main", workflow="tests", runs=2)
        self.assertEqual([item["run_id"] for item in answer["runs"]], [15, 13])
        self.assertEqual(answer["runs"][0]["jobs"], [{"job": "ui-access", "result": "success"}])
        self.assertEqual(answer["green_in_a_row"], 2)
        answer = self.ok("log", branch="main", workflow="tests", runs=10)
        self.assertEqual([item["run_id"] for item in answer["runs"]], [15, 13, 12])
        self.assertEqual(answer["runs"][2]["jobs"], [{"job": "ui-access", "result": "failure"}])
        self.assertEqual(answer["green_in_a_row"], 2)
        self.assertFalse(answer["truncated"])
        self.assertEqual(self.fetches(), 0)
        refused = self.refused("log", branch="main", workflow="nope", runs=3)
        self.assertEqual(refused["refused"], "workflow")
        self.assertEqual(refused["workflows"], ["image", "tests"])
        self.assertEqual(self.refused("log", branch="main", runs=3, job=self.JOB)["field"], "job")

    def test_runs_says_truncated_when_the_full_page_holds_fewer_of_the_workflow(self):
        def run(run_id, name):
            return {"id": run_id, "run_number": run_id, "status": "completed",
                    "conclusion": "success", "head_sha": "sha%d" % run_id, "name": name,
                    "html_url": "https://github.com/o/r/actions/runs/%d" % run_id}

        self.answers["/actions/runs?"] = {"workflow_runs": (
            [run(200 - n, "image") for n in range(99)] + [run(101, "tests")])}
        self.answers["/actions/runs/101/jobs"] = {"jobs": [
            {"id": 1010, "name": "ui-access", "status": "completed",
             "conclusion": "success", "steps": []}]}
        answer = self.ok("log", branch="main", workflow="tests", runs=2)
        self.assertEqual([item["run_id"] for item in answer["runs"]], [101])
        self.assertTrue(answer["truncated"])
        self.assertFalse(self.ok("log", branch="main", workflow="tests", runs=1)["truncated"])
        self.answers["/actions/runs/200/jobs"] = self.answers["/actions/runs/101/jobs"]
        self.assertFalse(self.ok("log", branch="main", runs=1)["truncated"])

    def test_markers_find_the_failure_without_colors_or_timestamps(self):
        answer = self.ok("log", branch="work", job=self.JOB, mode="markers")
        texts = self.texts(answer, "matches")
        text = "\n".join(texts)
        for marker in ("ERROR in waymark10.law-scenarios-test/the-tier-is-declared-never-sniffed",
                       "Uncaught exception", "ExceptionInfo: the tier was sniffed",
                       "171 tests, 983 assertions, 1 errors, 0 failures."):
            self.assertIn(marker, text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("2026-09-28T", text)
        self.assertEqual(answer["total"], 427)
        self.assertTrue(all(len(line) <= 200 + 12 for line in texts))

    def test_every_line_is_cut_at_the_width(self):
        answer = self.ok("log", branch="work", job=self.JOB, mode="range", offset=300, limit=20, width=80)
        texts = self.texts(answer, "lines")
        self.assertTrue(all(len(line) <= 80 + 12 for line in texts))
        self.assertIn("x" * 80 + "… (+920)", texts)

    def test_grep_names_the_lines_that_range_then_reads(self):
        answer = self.ok("log", branch="work", job=self.JOB, mode="grep", pattern="ERROR in", context=0)
        self.assertEqual(answer["count"], 1)
        self.assertFalse(answer["truncated"])
        hits = [item["line"] for item in answer["matches"] if item.get("hit")]
        self.assertEqual(hits, [2])
        page = self.ok("log", branch="work", job=self.JOB, mode="range", offset=hits[0], limit=3)
        self.assertEqual([item["line"] for item in page["lines"]], [2, 3, 4])
        self.assertTrue(page["lines"][0]["text"].startswith("ERROR in waymark10"))
        self.refused("log", branch="work", job="nope", mode="range")
        self.refused("log", branch="work", job=self.JOB, mode="grep", pattern="(")

    def test_a_pattern_without_a_mode_greps(self):
        answer = self.ok("log", branch="work", job=self.JOB, pattern="ERROR in", context=0)
        self.assertEqual(answer["mode"], "grep")
        self.assertEqual(answer["count"], 1)
        self.assertEqual([item["line"] for item in answer["matches"] if item.get("hit")], [2])

    def test_a_pattern_with_another_mode_is_refused_and_names_grep(self):
        for mode in ("markers", "range"):
            refused = self.refused("log", branch="work", job=self.JOB, mode=mode, pattern="ERROR in")
            self.assertEqual(refused["field"], "pattern")
            self.assertIn('mode: "grep"', refused["reason"])

    def quiet_log(self, rows):
        stamp = "2026-09-28T10:00:00.1234567Z "
        self.answers["/actions/jobs/21/logs"] = "".join(stamp + row + "\n" for row in rows)

    def test_a_failed_job_with_no_marker_answers_its_tail_with_a_note(self):
        self.quiet_log(["drive step %d" % i for i in range(100)] + ["the replay's sheets: 3 and 4"])
        answer = self.ok("log", branch="work", job=self.JOB)
        self.assertEqual(answer["mode"], "markers")
        self.assertEqual(answer["count"], 0)
        self.assertNotIn("matches", answer)
        self.assertEqual([item["line"] for item in answer["lines"]], list(range(42, 102)))
        self.assertEqual(answer["lines"][-1]["text"], "the replay's sheets: 3 and 4")
        self.assertEqual(answer["offset"], 42)
        self.assertTrue(answer["eof"])
        self.assertIn('mode: "grep"', answer["note"])
        self.assertIn('mode: "range"', answer["note"])

    def test_the_tail_of_a_job_with_no_marker_ends_at_its_error_not_the_cleanup(self):
        self.quiet_log(["drive step %d" % i for i in range(100)]
                       + ["##[error]Process completed with exit code 1."]
                       + ["Post job cleanup: removing file %d" % i for i in range(80)])
        answer = self.ok("log", branch="work", job=self.JOB, mode="markers")
        texts = self.texts(answer, "lines")
        self.assertEqual([item["line"] for item in answer["lines"]], list(range(42, 102)))
        self.assertEqual(texts[-1], "##[error]Process completed with exit code 1.")
        self.assertEqual(texts[-2], "drive step 99")
        self.assertFalse(answer["eof"])
        self.assertNotIn("Post job cleanup", "\n".join(texts))

    def test_the_markers_know_a_drive_s_failure_lines(self):
        for line in ("Error: FAILED: the replay's sheets match",
                     'Error: timed out waiting for the sheet: {"rows":3}', "CONSOLE ERRORS:"):
            self.assertTrue(tools.LOG_MARKERS.search(line), line)
        for line in ("  ok the replay's sheets match", "ok 12 - the replay's sheets", self.DRIVE_SOURCE,
                     "not ok 12 - the replay's sheets", "✗ the replay's sheets",
                     "AssertionError [ERR_ASSERTION]: 3 !== 4",
                     "UI drive (replay): 12 checks passed, no console errors"):
            self.assertFalse(tools.LOG_MARKERS.search(line), line)

    # The end of a failed ui-access job, ckopsa/waymark run 37531466745, job
    # 112501698516, as the runner wrote it: only the checkout path is replaced,
    # by RUNNER_PATH. This failing check printed no values line.
    DRIVE_LOG = (
        "2026-10-06T21:13:36.7007982Z   ok Accept is offered, with no refusal said",
        "2026-10-06T21:13:37.3626290Z   ok Not now leaves no quest and shows no tracker",
        "2026-10-06T21:13:38.2823131Z RUNNER_PATH/ui-drive.mjs:175",
        '2026-10-06T21:13:38.2861402Z   if (!cond) throw new Error("FAILED: " + name);',
        "2026-10-06T21:13:38.2862471Z                    ^",
        "2026-10-06T21:13:38.2862935Z ",
        "2026-10-06T21:13:38.2863956Z Error: FAILED: Accept closes the sheet and shows the tracker",
        "2026-10-06T21:13:38.2865267Z     at ok (RUNNER_PATH/ui-drive.mjs:175:20)",
        "2026-10-06T21:13:38.2866750Z     at notYet (RUNNER_PATH/ui-drive.mjs:3813:5)",
        "2026-10-06T21:13:38.2868742Z     at async questPhoneStory (RUNNER_PATH/ui-drive.mjs:4123:3)",
        "2026-10-06T21:13:38.2870659Z     at async RUNNER_PATH/ui-drive.mjs:4132:34",
        "2026-10-06T21:13:38.2871259Z ",
        "2026-10-06T21:13:38.2871484Z Node.js v22.23.3",
    )
    # A values line of the same log, from before an earlier `ok`.
    DRIVE_VALUES = "2026-10-06T21:13:29.1379812Z   the connector's film's sheets: [{\"replay\":true,\"closed\":true, ... }]"
    DRIVE_SOURCE = '  if (!cond) throw new Error("FAILED: " + name);'
    DRIVE_ERROR = "Error: FAILED: Accept closes the sheet and shows the tracker"

    def drive_log(self, rows):
        self.answers["/actions/jobs/21/logs"] = "".join(row + "\n" for row in rows)

    def test_a_drive_s_failed_check_is_a_hit_with_its_values_above_it(self):
        self.drive_log(self.DRIVE_LOG)
        answer = self.ok("log", branch="work", job=self.JOB, mode="markers")
        hits = [item["text"] for item in answer["matches"] if item.get("hit")]
        self.assertEqual(hits, [self.DRIVE_ERROR])
        self.assertEqual(answer["count"], 1)
        self.assertEqual([text for text in hits if text.lstrip().startswith("ok ")], [])
        texts = self.texts(answer, "matches")
        self.assertIn("  ok Not now leaves no quest and shows no tracker", texts)
        self.assertEqual([text for text in texts if text[:4].isdigit()], [])

    def test_a_drive_s_values_line_right_before_the_source_line_is_shown(self):
        self.drive_log(self.DRIVE_LOG[:2] + (self.DRIVE_VALUES,) + self.DRIVE_LOG[2:])
        answer = self.ok("log", branch="work", job=self.JOB, mode="markers")
        hits = [item["text"] for item in answer["matches"] if item.get("hit")]
        self.assertEqual(hits, [self.DRIVE_ERROR])
        self.assertIn("  the connector's film's sheets: [{\"replay\":true,\"closed\":true, ... }]",
                      self.texts(answer, "matches"))

    def test_feedback_carries_the_values_line_beside_a_drive_s_failed_check(self):
        self.quiet_log(["  ok the page opens", "  ok the sheet loads", "  ok the replay starts",
                        "the replay's sheets: [3,4]",
                        "file:///work/waymark10/scripts/ui-drive.mjs:175",
                        '  if (!cond) throw new Error("FAILED: " + name);',
                        "                   ^", "",
                        "Error: FAILED: the replay's sheets match",
                        "    at ok (file:///work/waymark10/scripts/ui-drive.mjs:175:20)",
                        "##[error]Process completed with exit code 1."])
        feedback = self.ok("feedback", branch="work")
        pipeline = [f for f in feedback["findings"] if f["source"] == "pipeline"][0]
        self.assertIn("the replay's sheets: [3,4]", pipeline["message"])
        self.assertIn("Error: FAILED: the replay's sheets match", pipeline["message"])
        # The values line is the log's line 4, two above the throw's source line.
        self.assertIn(4, pipeline["lines"])
        self.assertIn(9, pipeline["lines"])
        self.assertEqual(pipeline["lines"], sorted(set(pipeline["lines"])))

    def test_the_log_is_fetched_once_an_hour(self):
        now = [0.0]
        self.addCleanup(setattr, tools, "_clock", tools._clock)
        tools._clock = lambda: now[0]
        self.ok("log", branch="work", job=self.JOB, mode="markers")
        self.ok("log", branch="work", job=self.JOB, mode="range")
        self.assertEqual(self.fetches(), 1)
        now[0] += 3601
        self.ok("log", branch="work", job=self.JOB, mode="range")
        self.assertEqual(self.fetches(), 2)

    def slow_forge(self, seconds):
        """Makes every forge call take seconds on the clock of the tools."""
        now = [0.0]
        self.addCleanup(setattr, tools, "_clock", tools._clock)
        tools._clock = lambda: now[0]
        served = forge.http
        self.addCleanup(setattr, forge, "http", served)

        def slow(method, url, headers, body=None):
            now[0] += seconds
            return served(method, url, headers, body)

        forge.http = slow

    def test_feedback_answers_in_part_when_the_forge_is_slow(self):
        self.slow_forge(tools.FEEDBACK_READS)
        feedback = self.ok("feedback", branch="work")
        self.assertIn("pipelines: " + tools.FEEDBACK_SPENT, feedback["unavailable"])
        self.assertEqual([f for f in feedback["findings"] if f["source"] == "pipeline"], [])

    def test_log_lists_the_jobs_without_counts_when_the_forge_is_slow(self):
        self.slow_forge(tools.FEEDBACK_WINDOW)
        answer = self.ok("log", branch="work")
        self.assertTrue(answer["jobs"])
        self.assertEqual([job["lines"] for job in answer["jobs"]], [None] * len(answer["jobs"]))
        self.assertEqual(self.fetches(), 0)

    def test_feedback_names_the_job_its_marked_lines_and_the_log_tool(self):
        feedback = self.ok("feedback", branch="work")
        pipeline = [f for f in feedback["findings"] if f["source"] == "pipeline"][0]
        self.assertEqual(pipeline["job"], self.JOB)
        self.assertEqual(pipeline["lines"][:2], [2, 3])
        self.assertIn(306, pipeline["lines"])
        self.assertTrue(pipeline["message"].endswith('read more with bench__log {job: "test10 (shard 8)"}'))
        self.ok("log", branch="work", job=self.JOB, mode="markers")
        self.assertEqual(self.fetches(), 1)


class TestCredential(LandingCase):
    """The rig checks its GitHub token against what it does with GitHub."""

    def setUp(self):
        super().setUp()
        self.scopes = ["repo"]
        self.original_scopes = forge.token_scopes
        forge.token_scopes = lambda url, headers: self.scopes
        self.addCleanup(setattr, forge, "token_scopes", self.original_scopes)
        self.make({"stages": [], "pull_request": {"provider": "github", "owner": "o", "repo": "r"}})
        self.answers = {"": ("GET", {"full_name": "o/r"})}

    def test_a_token_without_workflow_is_reported_missing_for_each_repo(self):
        checked = self.bench.check_credentials()
        self.assertEqual(checked["demo"]["missing"], ["workflows"])
        self.assertFalse(checked["demo"]["ok"])
        self.assertEqual(checked["demo"]["token"], "classic")
        answer, refused = tools.call(self.bench, "repos", {})
        self.assertFalse(refused, answer)
        credential = answer["repos"][0]["credential"]
        self.assertEqual((credential["ok"], credential["missing"]), (False, ["workflows"]))

    def test_a_complete_token_reports_ok(self):
        self.scopes = ["repo", "workflow"]
        credential = self.bench.check_credentials()["demo"]
        self.assertTrue(credential["ok"])
        self.assertEqual(credential["missing"], [])
        self.assertTrue(credential["checked"])

    def test_a_fine_grained_token_is_probed_and_leaves_the_writes_unverified(self):
        self.scopes = None
        credential = self.bench.check_credentials()["demo"]
        self.assertTrue(credential["ok"])
        self.assertEqual(credential["token"], "fine_grained")
        self.assertIn("workflows", credential["unverified"])
        self.assertIn("actions", credential["unverified"])
        paths = [path for _, path, _ in self.calls]
        self.assertTrue(any("/check-runs" in path for path in paths), paths)
        self.assertTrue(any(path.startswith("/commits/main/status") for path in paths), paths)

    def test_a_submit_touching_workflows_without_the_permission_is_refused_before_commit(self):
        self.bench.check_credentials()
        path = self.prepared()
        before = util.git(["rev-parse", "HEAD"], cwd=path).strip()
        self.change(path, name=".github/workflows/ci.yml", text="name: changed\n")
        answer = self.refused("submit", branch="work", message="change the workflow")
        self.assertEqual(answer["refused"], "missing_workflow_permission")
        self.assertEqual(answer["permission"], "workflows")
        self.assertEqual(answer["paths"], [".github/workflows/ci.yml"])
        self.assertEqual(util.git(["rev-parse", "HEAD"], cwd=path).strip(), before)
        self.assertEqual(util.git(["diff", "--cached", "--name-only"], cwd=path).strip(), "")
        # With the permission, the same change commits.
        self.scopes = ["repo", "workflow"]
        self.bench.check_credentials()
        self.answers = {"/pulls?": ("GET", []), "/pulls": ("POST", GITHUB_PR)}
        answer = self.ok("submit", branch="work", message="change the workflow")
        self.assertTrue(answer["committed"])


class TestCallForm(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bench-call-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.clone_url = util.make_origin(self.root)
        self.bench = Bench(util.make_config(self.root, self.clone_url))
        self.httpd = mcp.serve_http(self.bench, 0)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%s/mcp/" % self.httpd.server_address[1]

    def run_call(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = entry.main(["call"] + list(argv) + ["--url", self.url])
        return code, (json.loads(out.getvalue()) if out.getvalue().strip() else None)

    def test_call_drives_a_tool_and_exits_one_on_a_refusal(self):
        code, answer = self.run_call("prepare", "repo=demo", "branch=work")
        self.assertEqual(code, 0)
        self.assertTrue(answer["created"])
        code, answer = self.run_call("find", "repo=demo", "branch=work", "mode=tree", "depth=1")
        self.assertEqual(code, 0)
        self.assertEqual(answer["depth"], 1)
        code, answer = self.run_call("read", "repo=demo", "branch=work", "path=keys/server.pem")
        self.assertEqual(code, 1)
        self.assertEqual(answer["refused"], "denied")
        code, answer = self.run_call("edit", "repo=demo", "branch=work", "path=new.txt",
                                     "create=true", "new=hello")
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.bench.wt_dir("demo", "work"), "new.txt")))
