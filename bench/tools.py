"""The thirty-five tools of the bench.

Each tool is a function over a Bench object. Each function validates its
input, applies the caps, and gives a dictionary. A refusal is a Refusal
exception with a name and its data. No tool gives a stack trace.
"""

import calendar
import contextvars
import difflib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from . import config as config_module, forge, git, landing as landing_module, settings, symbols


DEFAULT_MAX_BYTES = 16384
CEILING_MAX_BYTES = 65536
DEFAULT_MAX_MATCHES = 200
# A read answers DEFAULT_LIMIT lines at most: a larger limit is cut to it, with READ_NOTE.
DEFAULT_LIMIT = 120
CEILING_LIMIT = 1000000
READ_NOTE = "for a definition use bench__read_symbol; for more, page with offset"
DEFAULT_DEPTH = 2
CEILING_DEPTH = 12
DEFAULT_HISTORY = 20
CEILING_HISTORY = 100
# submit starts the landing and answers at once unless it is asked to
# wait. A landing runs a repo's whole test suite, and the engine that
# brokers a seat's calls gives up on any call after 30 seconds and marks
# the server dark - so a default that waited cut every seat off the
# rig. The way to follow a landing is status or feedback. A wait asked
# for is cut to 28 seconds, under the gate's 30, as test_result's is.
DEFAULT_WAIT = 0
CEILING_WAIT = 28
# test answers at once with the run it dispatched, and test_result reads that
# run for a bounded wait. The engine's gate gives every tools/call 30 seconds,
# so the wait is the setting BENCH_TEST_WAIT (25 by default) and never past 28.
CEILING_TEST_WAIT = 28
TEST_POLL_SECONDS = 5
# The window of test_result's lookups is never shorter: a wait of 0 still reads the run.
TEST_LOOKUP_FLOOR = 5
# feedback and log answer inside the gate's 30 seconds too. Every forge lookup of
# feedback is made in FEEDBACK_WINDOW, and the pull request, the pipelines and
# their logs in FEEDBACK_READS of it, so the checks and the comments still have
# the rest. A lookup there is no time left for is named in unavailable.
FEEDBACK_WINDOW = 24
FEEDBACK_READS = 16
FEEDBACK_SPENT = "not read: the forge took the time feedback has inside the gate's 30 s"
# a run not done this long after the forge made it is refused test_overdue: a
# selection takes minutes, and a seat that asks past half an hour learns nothing new
TEST_RUN_CEILING = 1800
# test looks for the run it started about fifteen seconds: 8 reads, 2 s apart.
TEST_FIND_TRIES = 8
TEST_FIND_SECONDS = 2
# a dispatch's time is stamped this early, for the forge's clock
TEST_SKEW_SECONDS = 10
# the failing tests of a red run, in this many bytes at most
TEST_FAILURE_BYTES = 4096
TEST_LINE_CHARS = 300
# a failure keeps its header and the lines after it, in this many lines and characters
TEST_FAILURE_LINES = 20
TEST_FAILURE_CHARS = 2000
# clojure.test's FAIL in (test) (file:line), or kaocha's FAIL in ns/test (file:line)
FAILED_TEST = re.compile(r"(?:FAIL|ERROR) in (?:\(([^)]+)\)|([^\s(]+))")
TEST_PREFIX = "bench-test/"
# a Clojure test namespace (dotted, its last segment ending in -test), or ns/test-name
TEST_SELECT = re.compile(r"^(?:[A-Za-z_][\w-]*\.)+[A-Za-z_][\w-]*-test"
                         r"(?:/[A-Za-z_*+!?<>=-][\w*+!?<>='-]*)?$")
_sleep = time.sleep
_clock = time.monotonic
PROTECTED_PREFIXES = (".github/", ".claude/")
BRANCH_CHARS = re.compile(r"^[A-Za-z0-9._/-]+$")
# A repository name is the key in bench.json. The engine names a
# repository as the forge spells it, owner/name, and the clone then
# lives under <data_dir>/<owner>/<name>/. One slash at most, and no
# part that walks upward.
REPO_CHARS = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)?$")
GREP_LINE = re.compile(r"^(?P<path>.+?)[-:](?P<line>\d+)[-:](?P<text>.*)$")
# A GitHub Actions secret's name: letters, digits and _, not opening with a digit.
SECRET_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# A workflow is its file name under .github/workflows, or its numeric id.
WORKFLOW_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
# dispatch looks for the run it started at most ten seconds: 5 reads, 2 s apart.
DISPATCH_FIND_TRIES = 5
DISPATCH_FIND_SECONDS = 2
# A GitHub repository's name, and each half of a fork's owner/name source.
GITHUB_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}$")
# fork waits for GitHub to make the fork at most a minute: 30 reads, 2 s apart.
FORK_WAIT_TRIES = 30
FORK_WAIT_SECONDS = 2


class Refusal(Exception):
    """A refusal with a name and its data."""

    def __init__(self, name, **data):
        self.data = {"refused": name}
        self.data.update(data)
        Exception.__init__(self, name)


# ---------------------------------------------------------------- helpers


def _int(args, key, default, low, high):
    value = args.get(key, default)
    if value is None:
        value = default
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise Refusal("input", field=key, reason="a whole number is necessary")
    if value < low:
        value = low
    if value > high:
        value = high
    return value


def _text(args, key, required=False, default=None):
    value = args.get(key, default)
    if value is None or value == "":
        if required:
            raise Refusal("input", field=key, reason="a value is necessary")
        return default
    if not isinstance(value, str):
        raise Refusal("input", field=key, reason="a text is necessary")
    return value


def _globs(args, key):
    """Gives the list of globs, or None when the argument is not given."""
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise Refusal("input", field=key, reason="a list of globs is necessary")
    for item in value:
        if not isinstance(item, str):
            raise Refusal("input", field=key, reason="each glob is a text")
    return list(value)


def marks_of(args):
    """Gives the seat and the sitting of the call, when they are given."""
    marks = {}
    for key in ("seat", "sitting"):
        value = args.get(key)
        if isinstance(value, str) and value:
            marks[key] = value
    return marks


def log_call(name, args, refused=None):
    """Writes one short line for the call to the standard error."""
    fields = ["tool=%s" % name]
    for key in ("repo", "branch", "seat", "sitting"):
        value = args.get(key)
        if isinstance(value, str) and value:
            fields.append("%s=%s" % (key, value))
    if refused:
        fields.append("refused=%s" % refused)
    print("bench call " + " ".join(fields), file=sys.stderr)


def check_branch(name):
    """Validates a branch name. See R-3."""
    if not name or not isinstance(name, str):
        raise Refusal("branch", branch=name, reason="a branch name is necessary")
    if ".." in name or name.startswith("-") or name.startswith("/") or name.endswith("/"):
        raise Refusal("branch", branch=name, reason="the name has a part that is not permitted")
    if "//" in name or name.endswith(".lock") or "@{" in name or name == "@":
        raise Refusal("branch", branch=name, reason="the name has a part that is not permitted")
    if not BRANCH_CHARS.match(name):
        raise Refusal("branch", branch=name, reason="use only A-Z a-z 0-9 . _ / -")
    return name


def deny_pattern(path, patterns):
    """Gives the deny glob that matches the path, or None."""
    base = os.path.basename(path)
    for pattern in patterns or []:
        if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(base, pattern):
            return pattern
        if pattern.startswith("**/") and fnmatch.fnmatch(path, pattern[3:]):
            return pattern
    return None


def allow_pattern(path, patterns, directory=False):
    """Gives the allow glob that admits the path, or None.

    A directory is admitted when a glob descends into it.
    """
    pattern = deny_pattern(path, patterns)
    if pattern:
        return pattern
    if directory:
        for item in patterns or []:
            if item.startswith(path + "/"):
                return item
    return None


def clean_path(path):
    """Normalizes a repository path. Gives a path with / separators."""
    if path is None:
        raise Refusal("input", field="path", reason="a path is necessary")
    if not isinstance(path, str) or path == "":
        raise Refusal("input", field="path", reason="a path is necessary")
    text = path.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("/") or os.path.isabs(text):
        raise Refusal("denied", path=path, reason="the path is outside the worktree")
    return text.rstrip("/") or "."


def is_protected(path):
    return any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def cap_text(text, max_bytes):
    """Cuts a text to max_bytes. Gives (text, dropped)."""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= max_bytes:
        return text, 0
    return raw[:max_bytes].decode("utf-8", "ignore"), len(raw) - max_bytes


def cap_items(items, max_bytes, size_of):
    """Keeps items while the total size is below max_bytes."""
    kept = []
    used = 0
    dropped = 0
    over = False
    for item in items:
        size = size_of(item)
        if over or used + size > max_bytes:
            over = True
            dropped += size
            continue
        kept.append(item)
        used += size
    return kept, dropped


# ------------------------------------------------------------------ bench


class Bench:
    """The bench: the clones, the worktrees and the locks."""

    def __init__(self, config):
        self.config = config
        self._locks = {}
        self._guard = threading.Lock()
        # bench.json first, then the repositories that the engine enrolled.
        config.read_repos()
        self.landings = landing_module.Landings(self)
        # The last credential check of each repository, by name.
        self.credentials = {}
        # The cleaned lines of the job logs read in the last hour, by
        # (repository, run, job): (the time they came, the lines).
        self.logs = {}
        # The check steps that run in the background, by check_id.
        self.checks = {}
        # The setup steps that run or ended unread, by (repository, branch).
        self.setups = {}

    def check_credentials(self):
        """Checks the forge credential of every repository. The rig runs it
        at start."""
        for name in self.config.names():
            check_credential(self, self.config.repos[name])
        return dict(self.credentials)

    def no_landing(self, repo, branch):
        """Refuses while a landing of the branch runs."""
        if self.landings.running(repo, branch):
            raise Refusal("landing_running", repo=repo.name, branch=branch,
                          remedy="wait for the landing: call status, or feedback")

    def lock(self, name):
        """Gives the lock of one repository. One git operation at a time."""
        with self._guard:
            if name not in self._locks:
                self._locks[name] = threading.Lock()
            return self._locks[name]

    def repo(self, name):
        if not name or not isinstance(name, str) or not REPO_CHARS.match(name):
            raise Refusal("repo", repo=name, reason="the repository name is not permitted")
        if name not in self.config.repos:
            raise Refusal("repo", repo=name, reason="the repository is not on the bench",
                          known=self.config.names())
        return self.config.repos[name]

    def repo_dir(self, name):
        return os.path.join(self.config.data_dir, name)

    def bare_dir(self, name):
        return os.path.join(self.repo_dir(name), "bare.git")

    def bare_exists(self, name):
        """Tells if the bare clone of one repository is on the disk."""
        return os.path.isdir(os.path.join(self.bare_dir(name), "objects"))

    def wt_dir(self, name, branch):
        return os.path.join(self.repo_dir(name), "wt", *branch.split("/"))

    def meta_path(self, name):
        return os.path.join(self.repo_dir(name), "meta.json")

    def meta_read(self, name):
        try:
            with open(self.meta_path(name), "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {}

    def meta_write(self, name, data):
        os.makedirs(self.repo_dir(name), exist_ok=True)
        tmp = self.meta_path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(tmp, self.meta_path(name))

    def base_of(self, repo, branch):
        """Gives the base branch of a worktree."""
        meta = self.meta_read(repo.name).get(branch) or {}
        return meta.get("base") or repo.default_branch

    def landing_target(self, repo, branch):
        """Gives the branch a landing of this branch goes onto.

        A branch prepared from another open branch lands against that
        parent: the rebase, the submit's line count, the pull request's
        lookup and destination, BENCH_TARGET, status and feedback all use
        it, so a stacked pull request shows only its own lines. The parent
        counts while it is on the remote and its work is not yet in
        land.target (see merged_into). A branch based on the default branch,
        or with no recorded base, lands against land.target as before.

        When the parent has merged or is gone from the remote, the branch
        lands on land.target: the landing rebases it with --onto from its
        fork point, so only its own commits move, and its pull request
        against the parent is moved to land.target, not opened again.
        """
        target = repo.land.target if repo.land else repo.default_branch
        base = self.stacked_parent(repo, branch)
        if base is None or not self.bare_exists(repo.name):
            return target
        bare = self.bare_dir(repo.name)
        parent = "refs/remotes/origin/" + base
        if not git.ref_exists(parent, cwd=bare):
            return target
        onto = "refs/remotes/origin/" + target
        if git.ref_exists(onto, cwd=bare) and self.merged_into(bare, parent, onto):
            return target
        return base

    def stacked_parent(self, repo, branch):
        """Gives the recorded base of a branch when it is another branch than
        land.target and the default one: the parent it is stacked on. None
        otherwise."""
        target = repo.land.target if repo.land else repo.default_branch
        base = (self.meta_read(repo.name).get(branch) or {}).get("base")
        if not base or base in (target, repo.default_branch, branch):
            return None
        return base

    def fork_point(self, repo, branch, cwd):
        """Gives the commit a stacked branch's own commits sit on: the parent's
        head it was cut from, or last landed onto, as recorded. A worktree
        prepared before the record falls back to its merge base with the
        parent. None when the branch is not stacked or neither is known."""
        parent = self.stacked_parent(repo, branch)
        if parent is None:
            return None
        fork = (self.meta_read(repo.name).get(branch) or {}).get("fork")
        if fork and git.run(["merge-base", "--is-ancestor", fork, "HEAD"],
                            cwd=cwd, check=False)[0] == 0:
            return fork
        ref = "refs/remotes/origin/" + parent
        if not git.ref_exists(ref, cwd=cwd):
            return None
        code, text, _ = git.run(["merge-base", ref, "HEAD"], cwd=cwd, check=False)
        return (text.strip() or None) if code == 0 else None

    def record_fork(self, repo, branch, fork):
        """Records the fork point of a stacked branch (see fork_point)."""
        meta = self.meta_read(repo.name)
        meta.setdefault(branch, {})["fork"] = fork
        self.meta_write(repo.name, meta)

    def merged_into(self, cwd, commit, onto):
        """Tells if a commit's work is already in onto: it is an ancestor, or a
        merge of it into onto changes nothing, as when onto took it by a
        squash or a rebase."""
        if git.run(["merge-base", "--is-ancestor", commit, onto], cwd=cwd, check=False)[0] == 0:
            return True
        code, text, _ = git.run(["merge-tree", "--write-tree", onto, commit], cwd=cwd, check=False)
        if code != 0 or not text.strip():
            return False
        return text.split()[0] == git.rev_parse(onto + "^{tree}", cwd=cwd)

    def target_is_parent(self, repo, target):
        """Tells if a landing target is a parent branch, not land.target."""
        return target != (repo.land.target if repo.land else repo.default_branch)

    def ensure_bare(self, repo):
        """Makes the bare clone one time. Gives its path."""
        bare = self.bare_dir(repo.name)
        if self.bare_exists(repo.name):
            return bare
        os.makedirs(os.path.dirname(bare), exist_ok=True)
        git.run(["clone", "--bare", repo.clone_url, bare], timeout=600)
        git.run(["config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"], cwd=bare)
        git.run(["fetch", "--prune", "origin"], cwd=bare, timeout=600)
        return bare

    def fetch(self, repo):
        bare = self.ensure_bare(repo)
        git.run(["fetch", "--prune", "origin"], cwd=bare, timeout=600)
        self.follow_bases(repo, bare)
        return bare

    def follow_bases(self, repo, bare):
        """Fast-forwards each local base branch to origin/<base> after a fetch:
        dev, main, master, the repository's default branch and its landing
        target. A base that is not an ancestor of origin's is left, with a
        warning. A base a worktree has checked out is left to prepare, which
        moves the worktree with it. Gives the bases it moved."""
        bases = {"dev", "main", "master", repo.default_branch}
        if repo.land is not None:
            bases.add(repo.land.target)
        _, listed, _ = git.run(["worktree", "list", "--porcelain"], cwd=bare, check=False)
        checked_out = {line.split(" ", 1)[1] for line in listed.splitlines()
                       if line.startswith("branch ")}
        moved = []
        for base in sorted(bases):
            local, remote = "refs/heads/" + base, "refs/remotes/origin/" + base
            if not (git.ref_exists(local, cwd=bare) and git.ref_exists(remote, cwd=bare)):
                continue
            old, new = git.rev_parse(local, cwd=bare), git.rev_parse(remote, cwd=bare)
            if old == new or local in checked_out:
                continue
            code = git.run(["merge-base", "--is-ancestor", old, new], cwd=bare, check=False)[0]
            if code != 0:
                print("bench warning: repo=%s branch=%s is not an ancestor of origin/%s; "
                      "left as it is" % (repo.name, base, base), file=sys.stderr)
                continue
            git.run(["update-ref", local, new, old], cwd=bare)
            moved.append(base)
        return moved

    def worktree(self, repo, branch, must_exist=True):
        """Gives the path of a worktree."""
        path = self.wt_dir(repo.name, branch)
        if must_exist and not os.path.isdir(path):
            raise Refusal("no_worktree", repo=repo.name, branch=branch,
                          remedy="call prepare first")
        return path

    # ---------------------------------------------------------- path rules

    def resolve(self, repo, worktree, path, for_write=False, allow_protected=False, allow=None):
        """Gives the absolute path inside the worktree, or refuses.

        The deny globs come first. Then allow, when the call gives it:
        a path that no allow glob admits is refused.
        """
        rel = clean_path(path)
        if rel == ".":
            return worktree, "."
        if rel == ".git" or rel.startswith(".git/"):
            raise Refusal("denied", path=rel, reason="the git directory is not served")
        pattern = deny_pattern(rel, repo.deny)
        if pattern:
            raise Refusal("denied", path=rel, pattern=pattern)
        root = os.path.realpath(worktree)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            raise Refusal("denied", path=rel, reason="the path is outside the worktree")
        if allow is not None and not allow_pattern(rel, allow, os.path.isdir(full)):
            raise Refusal("denied", path=rel, allow=list(allow))
        if for_write and is_protected(rel) and not allow_protected:
            raise Refusal("protected", path=rel,
                          reason="a write under .github/ or .claude/ needs this seat's scope to name "
                                 "the path in its bench.edit filter")
        return full, rel


# ------------------------------------------------------------ git answers


def status_paths(worktree):
    """Gives the changed paths from git status --porcelain."""
    text = git.out(["status", "--porcelain", "-z"], cwd=worktree)
    parts = [item for item in text.split("\0") if item]
    paths = []
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        name = entry[3:]
        if code[0] in "RC":
            # A rename gives the old name as the next part.
            if index < len(parts):
                index += 1
        paths.append(name)
    return paths


def head_of(worktree):
    code, text, _ = git.run(["rev-parse", "HEAD"], cwd=worktree, check=False)
    if code != 0:
        return None
    return text.strip()


def lag_of(bare, worktree, branch, base_head):
    """Gives (behind, behind_remote): the commits the worktree lacks.

    behind counts against the base head, as status does. behind_remote
    counts against the remote branch, and is None when the branch is
    not on the remote. prepare moves only a worktree with no commits of
    its own, so these two are how a caller learns that it reads old code.
    """
    counts = git.line(["rev-list", "--left-right", "--count", "%s...HEAD" % base_head],
                      cwd=worktree)
    behind = int((counts.split() + ["0"])[0])
    remote = "refs/remotes/origin/" + branch
    if not git.ref_exists(remote, cwd=bare):
        return behind, None
    behind_remote = int(git.line(["rev-list", "--count", "HEAD.." + remote], cwd=worktree))
    return behind, behind_remote


def bring_up(bare, worktree, branch, base_head):
    """Fast-forwards a worktree with no commits of its own to the base head. Gives True when it moved.

    The branch has none of its own when its head is an ancestor of the base
    head, and so is origin/<branch> when the branch is on the remote: the
    move then loses nothing and rewrites nothing. A dirty worktree, or one
    with a merge in progress, is left alone.
    """
    if status_paths(worktree) or git.ref_exists("MERGE_HEAD", cwd=worktree):
        return False
    head = head_of(worktree)
    if head is None or head == base_head:
        return False
    if git.run(["merge-base", "--is-ancestor", "HEAD", base_head], cwd=worktree, check=False)[0] != 0:
        return False
    remote = "refs/remotes/origin/" + branch
    if git.ref_exists(remote, cwd=bare):
        code = git.run(["merge-base", "--is-ancestor", remote, base_head], cwd=bare, check=False)[0]
        if code != 0:
            return False
    git.run(["merge", "--ff-only", "-q", base_head], cwd=worktree, timeout=600)
    return True


MERGE_NOTE = ("a merge is in progress: remove the markers, then pull or submit, "
              "or pull with abort: true to abort it")


def lag_note(branch, base, behind, behind_remote, merging=False):
    """Names the pull that brings a lagging worktree forward, or gives "".

    A merge in progress comes first: no pull moves the worktree until it is
    finished or aborted.
    """
    if merging:
        return MERGE_NOTE
    def commits(count):
        return "%d commit%s" % (count, "" if count == 1 else "s")
    if behind_remote:
        return "the worktree is %s behind origin/%s: use pull from head" % (
            commits(behind_remote), branch)
    if behind:
        return "the worktree is %s behind the base %s: pull from base merges it in" % (
            commits(behind), base)
    return ""


def base_ref_of(bare, base):
    """Gives the ref that holds the base head."""
    if git.ref_exists("refs/remotes/origin/" + base, cwd=bare):
        return "refs/remotes/origin/" + base
    if git.ref_exists(base, cwd=bare):
        return base
    raise Refusal("no_base", base=base, reason="the base branch is not in the clone")


def unmerged_paths(worktree):
    """Gives the paths a merge left unmerged in the worktree."""
    return [name for name in
            git.out(["diff", "--name-only", "--diff-filter=U"], cwd=worktree).splitlines()
            if name]


def marked_paths(worktree, paths):
    """Gives the paths that still hold a conflict marker."""
    marked = []
    for name in paths:
        try:
            with open(os.path.join(worktree, name), encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            continue
        if any(line.startswith(("<<<<<<<", ">>>>>>>")) for line in lines):
            marked.append(name)
    return marked


def conflict_ranges(worktree, paths):
    """Gives each path with the line ranges of its conflict markers, <<<<<<< to >>>>>>>."""
    found = []
    for name in paths:
        try:
            with open(os.path.join(worktree, name), encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            continue
        ranges, start = [], None
        for number, line in enumerate(lines, 1):
            if line.startswith("<<<<<<<"):
                start = number
            elif line.startswith(">>>>>>>") and start is not None:
                ranges.append({"start": start, "end": number})
                start = None
        if ranges:
            found.append({"path": name, "ranges": ranges})
    return found


def finish_merge(worktree):
    """Commits a merge in progress whose markers are gone. Gives the marked paths."""
    marked = marked_paths(worktree, unmerged_paths(worktree))
    if marked:
        return marked
    git.run(["add", "-A", "--", "."], cwd=worktree)
    code, text, err = git.run(["commit", "--no-edit"], cwd=worktree, check=False)
    if code != 0:
        raise Refusal("commit_failed", reason=git.failure(err, text))
    return []


def undo_merge(worktree, before):
    """Puts a worktree back as it was before a merge that failed. Gives the paths it reset.

    It aborts the merge, then resets each path the merge left changed. A path
    that was dirty before the merge (in before) is left as it is.
    """
    git.run(["merge", "--abort"], cwd=worktree, check=False)
    wrote = [name for name in status_paths(worktree) if name not in before]
    for name in wrote:
        if git.run(["cat-file", "-e", "HEAD:" + name], cwd=worktree, check=False)[0] == 0:
            git.run(["checkout", "HEAD", "--", name], cwd=worktree, check=False)
            continue
        git.run(["rm", "--cached", "-q", "-r", "--ignore-unmatch", "--", name],
                cwd=worktree, check=False)
        full = os.path.join(worktree, name)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full, ignore_errors=True)
        elif os.path.lexists(full):
            os.remove(full)
    return wrote


def _ledger_path(worktree):
    """The worktree's file of the paths the edit tools wrote since the last submit."""
    return os.path.join(worktree, git.line(["rev-parse", "--git-path", "bench-written"],
                                           cwd=worktree))


def written_paths(worktree):
    """Gives the paths the edit tools wrote since the last submit, as a set."""
    try:
        with open(_ledger_path(worktree), "r", encoding="utf-8") as handle:
            return set(line for line in handle.read().split("\n") if line)
    except FileNotFoundError:
        return set()


def note_written(worktree, paths):
    """Adds paths to the worktree's ledger of what the edit tools wrote."""
    known = written_paths(worktree)
    fresh = sorted(set(name for name in paths if name and name not in known))
    if fresh:
        with open(_ledger_path(worktree), "a", encoding="utf-8") as handle:
            handle.write("".join(name + "\n" for name in fresh))


def clear_written(worktree):
    """Empties the ledger: a commit holds what the edit tools wrote."""
    try:
        os.remove(_ledger_path(worktree))
    except FileNotFoundError:
        pass


def _is_written(name, written):
    """True when the edit tools wrote name, or a path under it for an untracked directory."""
    if name in written:
        return True
    return name.endswith("/") and any(path.startswith(name) for path in written)


def drop_stray(repo, bare, worktree, branch):
    """Resets the stray paths of a worktree whose head is already pushed. Gives the paths it dropped.

    The head is pushed when it is origin/<branch> or an ancestor of it, so
    an uncommitted path the edit tools did not write is no seat's work: a
    failed pull left it. A path in the ledger of written paths is kept. It
    drops nothing when the branch is not on the remote, when the branch has
    commits the remote does not, or while a merge is in progress. An
    untracked path that matches a deny glob is kept.
    """
    dirty = status_paths(worktree)
    if not dirty or git.ref_exists("MERGE_HEAD", cwd=worktree):
        return []
    remote = "refs/remotes/origin/" + branch
    if not git.ref_exists(remote, cwd=bare):
        return []
    code = git.run(["merge-base", "--is-ancestor", "HEAD", remote], cwd=worktree, check=False)[0]
    if code != 0:
        return []
    written = written_paths(worktree)
    stray = [name for name in dirty if not _is_written(name, written)]
    if not stray:
        return []
    listed = git.out(["ls-tree", "-r", "-z", "--name-only", "HEAD", "--"] + stray, cwd=worktree)
    in_head = set(name for name in listed.split("\0") if name)
    if in_head:
        git.run(["checkout", "HEAD", "--"] + sorted(in_head), cwd=worktree)
    added = [name for name in stray if name not in in_head]
    if added:
        git.run(["rm", "-r", "-q", "--cached", "--ignore-unmatch", "--"] + added,
                cwd=worktree, check=False)
        keep = [arg for pattern in repo.deny for arg in ("-e", pattern)]
        git.run(["clean", "-fd"] + keep + ["--"] + added, cwd=worktree)
    left = set(status_paths(worktree))
    return [name for name in stray if name not in left]


# ------------------------------------------------------------------ tools


def prepare(bench, args):
    """Makes the clone, fetches, and makes the worktree. Idempotent."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    base = _text(args, "base", default=repo.default_branch)
    check_branch(base)
    with bench.lock(repo.name):
        bare = bench.fetch(repo)
        path = bench.wt_dir(repo.name, branch)
        created, fork = False, None
        if not os.path.isdir(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if git.ref_exists("refs/heads/" + branch, cwd=bare):
                git.run(["worktree", "add", "--force", path, branch], cwd=bare, timeout=600)
            elif git.ref_exists("refs/remotes/origin/" + branch, cwd=bare):
                git.run(["worktree", "add", "--force", "-b", branch, path,
                         "refs/remotes/origin/" + branch], cwd=bare, timeout=600)
            else:
                start = base_ref_of(bare, base)
                git.run(["worktree", "add", "--force", "-b", branch, path, start],
                        cwd=bare, timeout=600)
                # the fork point: the base's head this branch was cut from
                fork = git.rev_parse(start, cwd=bare)
            created = True
            meta = bench.meta_read(repo.name)
            meta[branch] = {"base": base, "fork": fork} if fork else {"base": base}
            bench.meta_write(repo.name, meta)
        else:
            base = bench.base_of(repo, branch)
        dropped = [] if created else drop_stray(repo, bare, path, branch)
        base_head = git.rev_parse(base_ref_of(bare, base), cwd=bare)
        fast_forwarded = False if created else bring_up(bare, path, branch, base_head)
        behind, behind_remote = lag_of(bare, path, branch, base_head)
        merging = git.ref_exists("MERGE_HEAD", cwd=path)
    # outside the lock: npm ci takes a minute, and the repository's other
    # worktrees need not wait for it
    setup = None
    if repo.setup is not None:
        setup = setup_answer(bench, repo, branch, path, base)
    with bench.lock(repo.name):
        dirty = status_paths(path)
        return {
            "repo": repo.name,
            "branch": branch,
            "base": base,
            "head": head_of(path),
            "base_head": base_head,
            "dirty": len(dirty),
            "dirty_paths": dirty[:100],
            "dropped": dropped[:100],
            "created": created,
            "fast_forwarded": fast_forwarded,
            "default_branch": repo.default_branch,
            "behind": behind,
            "behind_remote": behind_remote,
            "merge_in_progress": merging,
            "note": lag_note(branch, base, behind, behind_remote, merging),
            "setup": setup,
        }


SETUP_WAIT = 20


def setup_answer(bench, repo, branch, path, base):
    """Gives prepare's setup answer. At most one setup step runs in a
    worktree: the prepare that starts it waits up to SETUP_WAIT seconds,
    inside the engine's call limit, and a prepare that finds it running
    answers pending at once. A step that ends after its prepare stopped
    waiting is answered by the next prepare. Pending is never written to
    the meta, so a restart in the middle leaves the branch not set up."""
    key = (repo.name, branch)
    # The step writes the meta before it is done, under the repository's
    # lock, so an absent entry and the meta read here agree.
    with bench.lock(repo.name):
        with bench._guard:
            entry = bench.setups.get(key)
            if entry is not None and entry["done"].is_set():
                del bench.setups[key]
                return entry["result"]
            if entry is not None:
                return setup_pending(entry)
            if (bench.meta_read(repo.name).get(branch) or {}).get("setup") == "ok":
                return {"ran": False, "ok": True}
            entry = {"started": time.time(), "result": None, "done": threading.Event()}
            bench.setups[key] = entry

    def work():
        try:
            result = run_setup(repo, branch, path)
        except Exception as exc:  # the next prepare reports it; a thread has no caller
            result = {"ran": True, "ok": False, "exit_code": None,
                      "output": "the setup step did not run: %s" % exc}
        try:
            if result["ran"]:
                with bench.lock(repo.name):
                    meta = bench.meta_read(repo.name)
                    meta.setdefault(branch, {"base": base})["setup"] = (
                        "ok" if result["ok"] else "failed")
                    bench.meta_write(repo.name, meta)
        finally:
            entry["result"] = result
            entry["done"].set()

    # The thread runs in the call's context: it keeps the call's git token.
    threading.Thread(target=contextvars.copy_context().run, args=(work,),
                     name="setup-%s-%s" % key, daemon=True).start()
    entry["done"].wait(SETUP_WAIT)
    with bench._guard:
        if not entry["done"].is_set():
            return setup_pending(entry)
        if bench.setups.get(key) is entry:
            del bench.setups[key]
    return entry["result"]


def setup_pending(entry):
    """Gives the answer for a setup step that still runs."""
    return {"ran": False, "ok": None, "pending": True,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(entry["started"])),
            "running_seconds": int(time.time() - entry["started"]),
            "remedy": "the setup step is running in this worktree: call prepare again "
                      "for its result"}


def no_setup_unready(bench, repo, branch):
    """Refuses while the branch's setup step runs, or after it failed."""
    if repo.setup is None:
        return
    with bench._guard:
        entry = bench.setups.get((repo.name, branch))
    if entry is not None and not entry["done"].is_set():
        raise Refusal("setup_pending", repo=repo.name, branch=branch,
                      remedy="the setup step is still running in this worktree: call prepare "
                             "until setup is not pending, then submit")
    if (bench.meta_read(repo.name).get(branch) or {}).get("setup") == "failed":
        raise Refusal("setup_failed", repo=repo.name, branch=branch,
                      remedy="the setup step failed in this worktree: call prepare to run it "
                             "again, then submit when setup is ok")


def run_setup(repo, branch, path):
    """Runs the repository's setup step in a worktree, with the land env.
    Gives {ran, ok, exit_code, output}; a failure is reported, never raised."""
    result = run_step(repo, branch, path, repo.setup)
    result["output"] = result["output"][-2000:]
    return result


def run_step(repo, branch, path, step):
    """Runs one configured step in a worktree, with the land env. Gives
    {ran, ok, exit_code, output} with the whole scrubbed output."""
    env = dict(os.environ)
    if repo.land is not None:
        env.update(repo.land.env)
    env["BENCH_REPO"] = repo.name
    env["BENCH_BRANCH"] = branch
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.Popen(step.command, shell=True, cwd=path, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                start_new_session=True)
    except OSError as exc:
        return {"ran": True, "ok": False, "exit_code": 127, "output": str(exc)}
    try:
        output, _ = proc.communicate(timeout=step.timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            proc.kill()
        output, _ = proc.communicate()
        output = (output or "") + "\n(killed after %s seconds)" % step.timeout
        code = -1
    return {"ran": True, "ok": code == 0, "exit_code": code,
            "output": git.scrub(output or "")}


def status(bench, args):
    """Gives the state of a worktree. No fetch.

    With wait, a running landing is waited for up to that many seconds
    first, so a seat follows a landing in a few calls rather than polling
    it every second; the answer comes back as soon as the landing ends."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    wait = _int(args, "wait", 0, 0, CEILING_STATUS_WAIT)
    pending = bench.landings.get(repo, branch)
    if wait and pending is not None and pending.running:
        pending.wait(wait)
    with bench.lock(repo.name):
        kept = os.path.isdir(bench.wt_dir(repo.name, branch))
        if not kept:
            answer = branch_status(bench, repo, branch)
        else:
            path = bench.worktree(repo, branch)
            bare = bench.bare_dir(repo.name)
            base = bench.base_of(repo, branch)
            base_head = git.rev_parse(base_ref_of(bare, base), cwd=path)
            head = head_of(path)
            paths = status_paths(path)
            counts = git.line(["rev-list", "--left-right", "--count", "%s...HEAD" % base_head],
                              cwd=path)
            behind, ahead = (counts.split() + ["0", "0"])[:2]
            merging = git.ref_exists("MERGE_HEAD", cwd=path)
            markers = conflict_ranges(path, unmerged_paths(path)) if merging else None
            unpushed = since_push(path, branch, base_ref_of(bare, base), len(paths))
    item = bench.landings.get(repo, branch)
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 1024, CEILING_MAX_BYTES)
    if kept:
        answer = {
            "repo": repo.name,
            "branch": branch,
            "head": head,
            "base": base,
            "base_head": base_head,
            "dirty": len(paths),
            "paths": paths[:500],
            "ahead": int(ahead),
            "behind": int(behind),
            "merge_in_progress": merging,
            "since_push": unpushed,
            "worktree": True,
        }
        if markers is not None:
            answer["markers"] = markers
    answer["target"] = bench.landing_target(repo, branch)
    answer["target_is_parent"] = bench.target_is_parent(repo, answer["target"])
    answer["landing"] = item.view(max_bytes) if item else None
    return answer


def branch_status(bench, repo, branch):
    """Gives the counts of a branch that has no worktree, from the bare clone.

    The local branch comes first, then origin/<branch>. A branch that is in
    neither is refused no_worktree, as before.
    """
    bare = bench.bare_dir(repo.name)
    ref = None
    if bench.bare_exists(repo.name):
        for name in ("refs/heads/" + branch, "refs/remotes/origin/" + branch):
            if git.ref_exists(name, cwd=bare):
                ref = name
                break
    if ref is None:
        raise Refusal("no_worktree", repo=repo.name, branch=branch,
                      remedy="call prepare first")
    base = bench.base_of(repo, branch)
    base_head = git.rev_parse(base_ref_of(bare, base), cwd=bare)
    head = git.rev_parse(ref, cwd=bare)
    counts = git.line(["rev-list", "--left-right", "--count", "%s...%s" % (base_head, head)],
                      cwd=bare)
    behind, ahead = (counts.split() + ["0", "0"])[:2]
    return {
        "repo": repo.name,
        "branch": branch,
        "head": head,
        "base": base,
        "base_head": base_head,
        "dirty": 0,
        "paths": [],
        "ahead": int(ahead),
        "behind": int(behind),
        "merge_in_progress": False,
        "since_push": None,
        "worktree": False,
    }


def since_push(path, branch, base_ref, dirty):
    """Gives what the worktree holds since the branch's last push, against origin/<branch>:
    the clean merges of the base, every other commit, and the count of uncommitted paths.
    None when the branch was never pushed. No fetch and no forge call."""
    remote = "refs/remotes/origin/" + branch
    if not git.ref_exists(remote, cwd=path):
        return None
    merges = other = 0
    # the base's own commits a merge brings in are the base's, not the branch's
    rows = git.out(["rev-list", "--parents", remote + "..HEAD", "^" + base_ref], cwd=path)
    for row in rows.splitlines():
        commit, *parents = row.split()
        if len(parents) == 2 and clean_merge_of_base(path, commit, parents, base_ref):
            merges += 1
        else:
            other += 1
    return {"merges_of_base": merges, "other_commits": other, "dirty_paths": dirty}


def clean_merge_of_base(path, commit, parents, base_ref):
    """Tells if a merge commit only merged the base: its second parent is in the base, and its
    tree is the tree git's own merge of its parents makes, so nothing was resolved by hand."""
    code = git.run(["merge-base", "--is-ancestor", parents[1], base_ref], cwd=path, check=False)[0]
    if code != 0:
        return False
    code, text, _ = git.run(["merge-tree", "--write-tree", parents[0], parents[1]], cwd=path,
                            check=False)
    if code != 0:
        return False
    return text.split("\n", 1)[0].strip() == git.rev_parse(commit + "^{tree}", cwd=path)


def _find_tree(bench, repo, worktree, args, max_bytes, allow=None):
    start_rel = clean_path(_text(args, "path", default=".") or ".")
    start, rel = bench.resolve(repo, worktree, start_rel, allow=allow)
    depth = _int(args, "depth", DEFAULT_DEPTH, 1, CEILING_DEPTH)
    if os.path.isfile(start):
        raise Refusal("is_file", path=rel, reason="this is a file, not a directory",
                      remedy="read it with the read tool: {\"path\": \"%s\"}" % rel)
    if not os.path.isdir(start):
        raise Refusal("not_found", path=rel, reason="the path is not a directory")
    entries = []
    base_depth = start.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(start):
        dirs[:] = sorted(name for name in dirs if name != ".git")
        level = root.rstrip(os.sep).count(os.sep) - base_depth
        if level >= depth:
            dirs[:] = []
        for name in dirs:
            full = os.path.join(root, name)
            path_rel = os.path.relpath(full, worktree).replace(os.sep, "/")
            if allow is not None and not allow_pattern(path_rel, allow, True):
                continue
            entries.append({"path": path_rel, "type": "dir"})
        for name in sorted(files):
            full = os.path.join(root, name)
            path_rel = os.path.relpath(full, worktree).replace(os.sep, "/")
            if deny_pattern(path_rel, repo.deny):
                continue
            if allow is not None and not allow_pattern(path_rel, allow):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            entries.append({"path": path_rel, "type": "file", "size": size})
    entries.sort(key=lambda item: item["path"])
    kept, dropped = cap_items(entries, max_bytes, lambda item: len(item["path"]) + 24)
    return {"mode": "tree", "path": rel, "depth": depth, "entries": kept, "dropped": dropped}


def _find_glob(bench, repo, worktree, args, max_bytes, allow=None):
    pattern = _text(args, "pattern", required=True)
    text = git.out(["ls-files", "--cached", "--others", "--exclude-standard"], cwd=worktree)
    paths = []
    for name in text.splitlines():
        if not name:
            continue
        if deny_pattern(name, repo.deny):
            continue
        if allow is not None and not allow_pattern(name, allow):
            continue
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(os.path.basename(name), pattern):
            paths.append(name)
    kept, dropped = cap_items(sorted(paths), max_bytes, lambda item: len(item) + 4)
    return {"mode": "glob", "pattern": pattern, "paths": kept, "dropped": dropped}


def _find_grep(bench, repo, worktree, args, max_bytes, allow=None):
    pattern = _text(args, "pattern", required=True)
    context = _int(args, "context", 0, 0, 10)
    max_matches = _int(args, "max_matches", DEFAULT_MAX_MATCHES, 1, 2000)
    scope = []
    if args.get("path"):
        _, rel = bench.resolve(repo, worktree, args.get("path"), allow=allow)
        scope = ["--", rel]
    # Perl syntax, because it is the syntax a caller writes. Without -P
    # git grep reads a basic regex, where `a|b` looks for a literal bar
    # and `(?i)` for a literal paren, and both answer no matches rather
    # than an error. A triage seat read that silence as "pcore has no
    # Allvue fields" and routed a ticket to the wrong desk.
    syntax = ["-P"] + (["-i"] if args.get("ignore_case") else [])
    count_args = ["grep", "-I", "--untracked", "--no-color", "-c"] + syntax + ["-e", pattern] + scope
    code, text, err = git.run(count_args, cwd=worktree, check=False)
    if code not in (0, 1):
        raise Refusal("grep", pattern=pattern, reason=(err or text).strip()[:400])
    files = []
    for row in text.splitlines():
        if ":" not in row:
            continue
        name, _, count = row.rpartition(":")
        if deny_pattern(name, repo.deny):
            continue
        if allow is not None and not allow_pattern(name, allow):
            continue
        try:
            files.append({"path": name, "count": int(count)})
        except ValueError:
            continue
    line_args = ["grep", "-n", "-I", "--untracked", "--no-color"] + syntax
    if context:
        line_args += ["-C", str(context)]
    line_args += ["-e", pattern] + scope
    code, text, err = git.run(line_args, cwd=worktree, check=False)
    lines = []
    for row in text.splitlines():
        if row == "--":
            continue
        match = GREP_LINE.match(row)
        if not match:
            continue
        name = match.group("path")
        if deny_pattern(name, repo.deny):
            continue
        if allow is not None and not allow_pattern(name, allow):
            continue
        lines.append({"path": name, "line": int(match.group("line")),
                      "text": match.group("text")[:400]})
    dropped = 0
    if len(lines) > max_matches:
        for item in lines[max_matches:]:
            dropped += len(item["text"]) + len(item["path"]) + 16
        lines = lines[:max_matches]
    kept, dropped_bytes = cap_items(
        lines, max_bytes, lambda item: len(item["text"]) + len(item["path"]) + 16)
    return {
        "mode": "grep",
        "pattern": pattern,
        "files": files[:500],
        "lines": kept,
        "dropped": dropped + dropped_bytes,
    }


def _find_diff(bench, repo, worktree, args, max_bytes, allow=None):
    base = bench.base_of(repo, check_branch(_text(args, "branch", required=True)))
    base_head = git.rev_parse(base_ref_of(bench.bare_dir(repo.name), base), cwd=worktree)
    # Intent to add: a new file is in the diff, and its content stays out of the index.
    git.run(["add", "-N", "--", "."], cwd=worktree, check=False)
    scope = []
    if args.get("path"):
        _, rel = bench.resolve(repo, worktree, args.get("path"), allow=allow)
        scope = ["--", rel]
    text = git.out(["diff", "--no-color", base_head] + scope, cwd=worktree)
    parts = []
    current = []
    for row in text.splitlines(True):
        if row.startswith("diff --git "):
            if current:
                parts.append("".join(current))
            current = [row]
        else:
            current.append(row)
    if current:
        parts.append("".join(current))
    kept_parts = []
    for part in parts:
        names = re.findall(r"^diff --git a/(.+?) b/(.+)$", part.splitlines()[0])
        denied = False
        for pair in names:
            for name in pair:
                if deny_pattern(name, repo.deny):
                    denied = True
                if allow is not None and not allow_pattern(name, allow):
                    denied = True
        if not denied:
            kept_parts.append(part)
    diff, dropped = cap_text("".join(kept_parts), max_bytes)
    stat = git.out(["diff", "--numstat", base_head] + scope, cwd=worktree)
    added = removed = 0
    files = 0
    for row in stat.splitlines():
        cells = row.split("\t")
        if len(cells) < 3:
            continue
        files += 1
        if cells[0].isdigit():
            added += int(cells[0])
        if cells[1].isdigit():
            removed += int(cells[1])
    return {"mode": "diff", "base_head": base_head, "diff": diff, "dropped": dropped,
            "files": files, "lines_added": added, "lines_removed": removed}


def _find_symbols(bench, repo, worktree, args, max_bytes, allow=None):
    start_rel = clean_path(_text(args, "path", default=".") or ".")
    start, rel = bench.resolve(repo, worktree, start_rel, allow=allow)
    pattern = _text(args, "pattern")
    max_matches = _int(args, "max_matches", DEFAULT_MAX_MATCHES, 1, 2000)
    try:
        wanted = re.compile(pattern) if pattern else None
    except re.error as exc:
        raise Refusal("input", field="pattern", reason=str(exc))
    if os.path.isfile(start):
        names = [rel]
    elif os.path.isdir(start):
        text = git.out(["ls-files", "--cached", "--others", "--exclude-standard", "--", rel],
                       cwd=worktree)
        names = [name for name in text.splitlines()
                 if name and not deny_pattern(name, repo.deny)
                 and (allow is None or allow_pattern(name, allow))]
    else:
        raise Refusal("not_found", path=rel)
    found = []
    for name in sorted(set(names)):
        if not symbols.language_of(name):
            continue
        try:
            with open(os.path.join(worktree, name), "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        for item in symbols.definitions(name, content):
            if wanted is None or wanted.search(item["name"]):
                found.append(dict(item, path=name))

    def size_of(item):
        return len(item["name"]) + len(item["path"]) + len(item["kind"]) + 48

    dropped = sum(size_of(item) for item in found[max_matches:])
    kept, dropped_bytes = cap_items(found[:max_matches], max_bytes, size_of)
    return {"path": rel, "pattern": pattern, "symbols": kept,
            "dropped": dropped + dropped_bytes}


def find(bench, args):
    """Looks in a worktree: a tree, a glob, a grep or a diff."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    # A pattern with no mode is a search: the tree would drop the pattern.
    mode = _text(args, "mode", default="grep" if args.get("pattern") else "tree")
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 256, CEILING_MAX_BYTES)
    allow = _globs(args, "allow")
    if mode in ("glob", "grep") and not args.get("pattern"):
        raise Refusal("input", field="pattern",
                      reason="mode %s needs pattern: %s" % (
                          mode, "a glob, e.g. *.py" if mode == "glob" else "a Perl regular expression"))
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        if mode == "tree":
            answer = _find_tree(bench, repo, worktree, args, max_bytes, allow)
        elif mode == "glob":
            answer = _find_glob(bench, repo, worktree, args, max_bytes, allow)
        elif mode == "grep":
            answer = _find_grep(bench, repo, worktree, args, max_bytes, allow)
        elif mode == "diff":
            answer = _find_diff(bench, repo, worktree, args, max_bytes, allow)
        else:
            raise Refusal("input", field="mode",
                          reason="use tree, glob, grep or diff; the symbols tool gives the definitions")
        answer.update({"repo": repo.name, "branch": branch, "max_bytes": max_bytes})
        return answer


def list_symbols(bench, args):
    """Gives the definitions of the Clojure and Python files under a path."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 256, CEILING_MAX_BYTES)
    allow = _globs(args, "allow")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        answer = _find_symbols(bench, repo, worktree, args, max_bytes, allow)
        answer.update({"repo": repo.name, "branch": branch, "max_bytes": max_bytes})
        return answer


MAX_SYMBOL_MATCHES = 20


def _read_symbol(answer, content, symbol, max_bytes):
    """Gives the lines of each definition of symbol in one file."""
    rel = answer["path"]
    if not symbols.language_of(rel):
        raise Refusal("input", field="symbol",
                      reason="symbol reads a Clojure, ClojureScript, edn or Python file")
    found = symbols.definitions(rel, content)
    matches = [item for item in found
               if symbol in (item["name"], item["name"].rpartition(".")[2])]
    if not matches:
        names = sorted({item["name"] for item in found})
        close = difflib.get_close_matches(symbol, names, 5, 0.5)
        close += [name for name in names if symbol.lower() in name.lower() and name not in close]
        raise Refusal("not_found", path=rel, symbol=symbol, close=close[:10])
    all_lines = content.splitlines()
    budget = max_bytes
    dropped = 0
    definitions = []
    for item in matches[:MAX_SYMBOL_MATCHES]:
        window = [{"line": number, "text": all_lines[number - 1]}
                  for number in range(item["line"], min(item["end_line"], len(all_lines)) + 1)]
        kept, lost = cap_items(window, budget, lambda line: len(line["text"]) + 12)
        budget -= sum(len(line["text"]) + 12 for line in kept)
        dropped += lost
        definitions.append(dict(item, lines=kept))
    answer.update({"symbol": symbol, "matches": len(matches), "definitions": definitions,
                   "total_lines": len(all_lines), "dropped": dropped})
    return answer


_DIRECTORY_REMEDY = ("list it with the find tool: {\"mode\": \"tree\", \"path\": \"%s\"}, "
                     "or its definitions with the symbols tool")


def _load(bench, repo, worktree, branch, args, allow):
    """Gives (rel, ref, hash, content) of one file, from the worktree or from a ref."""
    ref = _text(args, "ref")
    full, rel = bench.resolve(repo, worktree, args.get("path"), allow=allow)
    if ref:
        if ref == "base":
            ref = bench.base_of(repo, branch)
        spec = "%s:%s" % (ref, rel)
        code, blob, err = git.run(["rev-parse", "--verify", "--quiet", spec], cwd=worktree,
                                  check=False)
        if code != 0:
            raise Refusal("not_found", path=rel, ref=ref)
        if git.line(["cat-file", "-t", blob.strip()], cwd=worktree) == "tree":
            raise Refusal("is_directory", path=rel, ref=ref, reason="this is a directory, not a file",
                          remedy=_DIRECTORY_REMEDY % rel)
        return rel, ref, blob.strip(), git.out(["show", spec], cwd=worktree)
    if os.path.isdir(full):
        raise Refusal("is_directory", path=rel, reason="this is a directory, not a file",
                      remedy=_DIRECTORY_REMEDY % rel)
    if not os.path.isfile(full):
        raise Refusal("not_found", path=rel)
    file_hash = git.line(["hash-object", "--", full], cwd=worktree)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError as exc:
        raise Refusal("not_found", path=rel, reason=str(exc))
    return rel, ref, file_hash, content


def read_symbol(bench, args):
    """Gives the lines of each definition of one name in one file."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    symbol = _text(args, "symbol", required=True)
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 256, CEILING_MAX_BYTES)
    allow = _globs(args, "allow")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        rel, ref, file_hash, content = _load(bench, repo, worktree, branch, args, allow)
        return _read_symbol({"repo": repo.name, "branch": branch, "path": rel, "ref": ref,
                             "hash": file_hash}, content, symbol, max_bytes)


def history(bench, args):
    """Gives the commits that touched a path or added or removed a text: git log."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    pickaxe = _text(args, "pickaxe")
    every = bool(args.get("all"))
    limit = _int(args, "limit", DEFAULT_HISTORY, 1, CEILING_HISTORY)
    allow = _globs(args, "allow")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        rel = None
        scope = []
        if args.get("path"):
            _, rel = bench.resolve(repo, worktree, _text(args, "path"), allow=allow)
            scope = ["--", rel]
        elif allow is not None:
            # without a path the subjects of every commit would pass the allow list
            raise Refusal("denied", allow=list(allow), reason="with allow, history needs a path")
        log_args = ["log", "--format=%H %ad %s", "--date=short", "-n", str(limit)]
        if pickaxe:
            # one word, so a text that starts with a dash is not read as an option
            log_args.append("-S" + pickaxe)
        if every:
            log_args.append("--all")
        code, text, err = git.run(log_args + scope, cwd=worktree, check=False)
    if code != 0:
        raise Refusal("history", reason=(err or text).strip()[:400])
    commits = []
    for row in text.splitlines():
        sha, _, rest = row.partition(" ")
        date, _, subject = rest.partition(" ")
        commits.append({"sha": sha, "date": date, "subject": subject[:400]})
    return {"repo": repo.name, "branch": branch, "path": rel, "pickaxe": pickaxe,
            "all": every, "limit": limit, "commits": commits}


def read(bench, args):
    """Gives lines with numbers from the worktree or from a ref."""
    if args.get("symbol") is not None:
        raise Refusal("input", field="symbol", reason="read takes no symbol; use read_symbol")
    unknown = sorted(key for key in args if key not in TOOLS["read"]["schema"]["properties"])
    if unknown:
        raise Refusal("input", field=unknown[0], unknown=unknown,
                      reason="read takes no %s; the window is offset, the first line "
                             "from 1, and limit, the count of lines" % " or ".join(unknown))
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    offset = _int(args, "offset", 1, 1, 1000000)
    asked = _int(args, "limit", DEFAULT_LIMIT, 1, CEILING_LIMIT)
    limit = min(asked, DEFAULT_LIMIT)
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 256, CEILING_MAX_BYTES)
    if_hash = _text(args, "if_hash")
    allow = _globs(args, "allow")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        rel, ref, file_hash, content = _load(bench, repo, worktree, branch, args, allow)
        if if_hash and if_hash == file_hash:
            return {"repo": repo.name, "branch": branch, "path": rel,
                    "unchanged": True, "hash": file_hash}
        all_lines = content.splitlines()
        total = len(all_lines)
        window = all_lines[offset - 1: offset - 1 + limit]
        items = [{"line": offset + index, "text": text} for index, text in enumerate(window)]
        kept, dropped = cap_items(items, max_bytes, lambda item: len(item["text"]) + 12)
        last = kept[-1]["line"] if kept else offset - 1
        answer = {
            "repo": repo.name,
            "branch": branch,
            "path": rel,
            "ref": ref,
            "hash": file_hash,
            "offset": offset,
            "lines": kept,
            "total_lines": total,
            "eof": last >= total,
            "dropped": dropped,
        }
        if asked > limit:
            answer["note"] = READ_NOTE
        return answer


CLOJURE_SUFFIXES = (".clj", ".cljs", ".cljc", ".edn")
CLOSERS = {")": "(", "]": "[", "}": "{"}


def clojure_balance(text):
    """Gives the first unbalanced place of a Clojure text, or None.

    A walk at the reader's level: strings, regexes, char literals and
    comments hold no forms. The answer is {line, col, message}.
    """
    stack = []
    string_at = None
    line, col = 1, 0
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        index += 1
        if char == "\n":
            line, col = line + 1, 0
            continue
        col += 1
        if char == "\\":
            # An escape in a string, or a char literal such as \( outside one.
            if index < size:
                if text[index] == "\n":
                    line, col = line + 1, 0
                else:
                    col += 1
                index += 1
            continue
        if string_at:
            if char == '"':
                string_at = None
            continue
        if char == ";":
            while index < size and text[index] != "\n":
                index += 1
            continue
        if char == '"':
            string_at = (line, col)
        elif char in "([{":
            stack.append((char, line, col))
        elif char in CLOSERS:
            if not stack:
                return {"line": line, "col": col, "message": "%s closes no open form" % char}
            opener, open_line, open_col = stack.pop()
            if opener != CLOSERS[char]:
                return {"line": line, "col": col,
                        "message": "%s closes the %s opened at line %d col %d"
                                   % (char, opener, open_line, open_col)}
    if string_at:
        return {"line": string_at[0], "col": string_at[1],
                "message": "the string opened here is never closed"}
    if stack:
        opener, open_line, open_col = stack[0]
        return {"line": open_line, "col": open_col,
                "message": "the %s opened at line %d is never closed" % (opener, open_line)}
    return None


def changed_paths(bench, repo, branch, worktree):
    """Gives the files a branch changed against its base, deleted ones aside. No write."""
    base = bench.base_of(repo, branch)
    base_head = git.rev_parse(base_ref_of(bench.bare_dir(repo.name), base), cwd=worktree)
    changed = git.out(["-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=d",
                       base_head], cwd=worktree).splitlines()
    untracked = git.out(["-c", "core.quotePath=false", "ls-files", "--others",
                         "--exclude-standard"], cwd=worktree).splitlines()
    names = sorted(set(name for name in changed + untracked if name))
    return [name for name in names if not deny_pattern(name, repo.deny)]


# A repository of orgs carries no clj-kondo config of its own, so a bare lint
# leaves every name a waymark10.dsl def form makes unresolved. ckopsa/waymark's
# own config imports the one waymark10 exports; the rig reads that one from its
# clone of ckopsa/waymark, at that repository's default branch.
KONDO_KIT_REPO = "ckopsa/waymark"
KONDO_KIT_PATH = "waymark10/resources/clj-kondo.exports/waymark10/waymark10"
KONDO_KIT_NS = re.compile(r"\bwaymark10\.dsl\b")


def kondo_kit_dir(bench, worktree, paths, scratch):
    """Gives (config_dir, note). config_dir is a clj-kondo config dir under scratch that
    imports waymark10's exported config, when the worktree has no .clj-kondo of its own and
    one of paths requires waymark10.dsl; note says why the kit was wanted and not had."""
    if os.path.isdir(os.path.join(worktree, ".clj-kondo")):
        return None, None
    wanted = False
    for rel in paths:
        with open(os.path.join(worktree, rel), "r", encoding="utf-8", errors="replace") as handle:
            if KONDO_KIT_NS.search(handle.read()):
                wanted = True
                break
    if not wanted:
        return None, None
    entry = bench.config.repos.get(KONDO_KIT_REPO)
    if entry is None or not bench.bare_exists(KONDO_KIT_REPO):
        return None, ("%s is not on the rig: the Clojure files that require waymark10.dsl "
                      "were linted without its clj-kondo config" % KONDO_KIT_REPO)
    bare = bench.bare_dir(KONDO_KIT_REPO)
    config_dir = os.path.join(scratch, ".clj-kondo")
    try:
        ref = base_ref_of(bare, entry.default_branch)
        names = git.out(["ls-tree", "-r", "--name-only", ref, "--", KONDO_KIT_PATH],
                        cwd=bare).splitlines()
        for name in names:
            target = os.path.join(config_dir, "kit", os.path.relpath(name, KONDO_KIT_PATH))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(git.out(["show", "%s:%s" % (ref, name)], cwd=bare))
    except (Refusal, git.GitError, OSError) as exc:
        return None, "waymark10's clj-kondo config could not be read from %s: %s" % (
            KONDO_KIT_REPO, exc)
    if not names:
        return None, "%s holds no %s: the Clojure files that require waymark10.dsl were " \
                     "linted without its clj-kondo config" % (KONDO_KIT_REPO, KONDO_KIT_PATH)
    with open(os.path.join(config_dir, "config.edn"), "w", encoding="utf-8") as handle:
        handle.write("{:config-paths [\"kit\"]}\n")
    return config_dir, None


def kondo_errors(program, worktree, paths, config_dir=None):
    """Gives the errors clj-kondo finds in paths; its warnings stay out. config_dir, when
    given, stands in for the worktree's own .clj-kondo."""
    extra = ["--config-dir", config_dir] if config_dir else []
    done = subprocess.run(
        [program, "--lint"] + paths + extra + ["--config", "{:output {:format :json}}"],
        cwd=worktree, capture_output=True, text=True, timeout=120, check=False)
    report = json.loads(done.stdout or "{}")
    return [
        {"path": item.get("filename"), "line": item.get("row"), "col": item.get("col"),
         "message": "clj-kondo: %s" % item.get("message")}
        for item in report.get("findings", []) if item.get("level") == "error"
    ]


def yaml_errors(places, unavailable):
    """Parses each (full, rel) YAML file. Gives a finding for each file that does not parse."""
    try:
        import yaml
    except ImportError:
        unavailable.append("no YAML parser (PyYAML) on the rig: the .github YAML files were not parsed")
        return []
    findings = []
    for full, rel in places:
        with open(full, "rb") as handle:
            source = handle.read()
        try:
            for _ in yaml.safe_load_all(source):
                pass
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
            problem = getattr(exc, "problem", None) or str(exc)
            findings.append({"path": rel, "line": mark.line + 1 if mark else 1,
                             "col": mark.column + 1 if mark else 1, "message": "YAML: %s" % problem})
    return findings


# The labels GitHub gives its own runners. CI runs on the house's runners only, and
# the list is fixed: no repository's policy changes it.
HOSTED_RUNNER = re.compile(r"(?<![\w.-])(?:ubuntu|windows|macos)-[\w.-]+")
# The house's own labels, unless bench.json gives runner_labels.
HOUSE_RUNNER_LABELS = config_module.DEFAULT_RUNNER_LABELS
_WORKFLOW_KEY = re.compile(r"^(\s*(?:-\s+)?)([\w-]+)\s*:(.*)$")
_MATRIX_KEY = re.compile(r"matrix\.([\w-]+)")
_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.M)


def is_workflow(rel):
    return rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))


def hosted_runs_on(text):
    """Gives each line of a workflow that gives runs-on a GitHub-hosted label: in its
    value, in an expression's fallback, in a list under it, or in a matrix value that
    runs-on reads. `with` names the runs-on lines that read that matrix value."""
    lines = [line.split(" #")[0].rstrip() for line in text.splitlines()]
    feeds = {"runs-on": []}
    for number, line in enumerate(lines, 1):
        opened = _WORKFLOW_KEY.match(line)
        if opened and opened.group(2) == "runs-on":
            for key in _MATRIX_KEY.findall(opened.group(3)):
                feeds.setdefault(key, []).append(number)
    found, inside, column = [], None, 0
    for number, line in enumerate(lines, 1):
        bare = line.lstrip()
        if not bare or bare.startswith("#"):
            continue
        indent = len(line) - len(bare)
        opened = _WORKFLOW_KEY.match(line)
        if opened and opened.group(2) in feeds:
            inside, column, value = opened.group(2), len(opened.group(1)), opened.group(3)
        elif inside and (indent > column or (indent == column and bare.startswith("- "))):
            value = line
        else:
            inside = None
            continue
        label = HOSTED_RUNNER.search(value)
        if label:
            found.append({"line": number, "text": bare, "label": label.group(0),
                          "with": feeds[inside]})
    return found


def added_lines(worktree, against, rel, cached=False):
    """Gives the numbers of the lines of rel that a change adds or changes against a
    commit. None is every line: the commit does not have the file."""
    if git.run(["cat-file", "-e", "%s:%s" % (against, rel)], cwd=worktree, check=False)[0] != 0:
        return None
    text = git.out(["diff", "-U0", "--no-renames"] + (["--cached"] if cached else [])
                   + [against, "--", rel], cwd=worktree)
    added = set()
    for start, count in _HUNK.findall(text):
        added.update(range(int(start), int(start) + int(count or 1)))
    return added


def hosted_runner_findings(worktree, against, rels, cached=False, allowed=(),
                           labels=HOUSE_RUNNER_LABELS):
    """Gives a finding for each GitHub-hosted runs-on line that a change adds or changes
    in a workflow. A line the change does not touch is not judged, and a file in
    allowed, the repository's hosted_workflows, is not judged. Each finding names
    labels, the house's runner labels."""
    findings = []
    for rel in rels:
        full = os.path.join(worktree, rel)
        if not is_workflow(rel) or rel in allowed or not os.path.isfile(full):
            continue
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            hosted = hosted_runs_on(handle.read())
        added = added_lines(worktree, against, rel, cached) if hosted else set()
        for item in hosted:
            if added is None or item["line"] in added or added.intersection(item["with"]):
                findings.append({
                    "path": rel, "line": item["line"], "col": 1,
                    "message": "runs-on: %s is a GitHub-hosted runner (%s). CI runs on the "
                               "house's runners: use the labels %s"
                               % (item["label"], item["text"], ", ".join(labels))})
    return findings


def hosted_runner_lines(worktree, allowed=(), hosted_ok=False):
    """Gives every GitHub-hosted runs-on line of the worktree's workflows, as information.
    `allowed` says if the file is in allowed, the repository's hosted_workflows, or
    the repository is hosted_ok."""
    folder = os.path.join(worktree, ".github", "workflows")
    lines = []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        rel = ".github/workflows/" + name
        full = os.path.join(folder, name)
        if is_workflow(rel) and os.path.isfile(full):
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                lines.extend({"path": rel, "line": item["line"], "text": item["text"],
                              "allowed": hosted_ok or rel in allowed}
                             for item in hosted_runs_on(handle.read()))
    return lines


BASH_ERROR = re.compile(r"^.*?: line (\d+): (.*)$")
NODE_SUFFIXES = (".js", ".mjs")
NODE_PLACE = re.compile(r"^.*:(\d+)$")
NODE_MESSAGE = re.compile(r"^\w*Error: ")
NODE_MODULE = re.compile(r"\b(import|export|modules?)\b")
CHECK_MARK = "✗"
CHECK_KIND = re.compile(r"\[([^\]]+)\]\s*")
CHECK_FIELD = re.compile(r"(\S+?):(?:\s+|$)")
CHECK_WARNING = re.compile(r"\busability warning\s+\[([^\]]+)\]\s*")
CEILING_CHECK_WARNINGS = 100


def check_command_findings(result):
    """Turns the answer of the repository's check step into findings: one for
    each line that opens with ✗, as {kind, field, sentence}, where kind is
    its [tag] and field the word before its colon, when it has them. A failed
    step with no ✗ line is one finding that carries the tail of its output."""
    findings = []
    for line in result["output"].splitlines():
        text = line.strip()
        if not text.startswith(CHECK_MARK):
            continue
        text = text[len(CHECK_MARK):].strip()
        kind = field = None
        match = CHECK_KIND.match(text)
        if match:
            kind, text = match.group(1), text[match.end():]
        match = CHECK_FIELD.match(text)
        if match:
            field, text = match.group(1), text[match.end():]
        findings.append({"path": None, "kind": kind, "field": field, "sentence": text.strip(),
                         "message": "check: %s" % line.strip()})
    if not findings and not result["ok"]:
        findings.append({"path": None, "kind": None, "field": None,
                         "sentence": "the check step exited %s" % result["exit_code"],
                         "message": "check: the step exited %s" % result["exit_code"],
                         "output": result["output"][-2000:]})
    return findings


def check_command_warnings(result):
    """Gives the `usability warning [check] ...` lines of the check step's
    output as {warnings, warning_counts}: each warning is {kind, field,
    sentence}, where kind is its [check] and field the word before its colon,
    when it has one. warning_counts counts every line by its check; warnings
    holds the first hundred. A warning is not a finding and does not fail the check."""
    warnings, counts = [], {}
    for line in result["output"].splitlines():
        match = CHECK_WARNING.search(line)
        if not match:
            continue
        kind, text, field = match.group(1), line[match.end():].strip(), None
        counts[kind] = counts.get(kind, 0) + 1
        if len(warnings) >= CEILING_CHECK_WARNINGS:
            continue
        match = CHECK_FIELD.match(text)
        if match:
            field, text = match.group(1), text[match.end():]
        warnings.append({"kind": kind, "field": field, "sentence": text.strip(),
                         "message": line.strip()})
    return {"warnings": warnings, "warning_counts": counts}


def step_timed_out(result):
    """True when run_step killed the step at its timeout."""
    return result["exit_code"] == -1 and "(killed after " in result["output"][-200:]


def check_step_findings(repo, branch, worktree, step):
    """Runs the repository's check step. Gives {findings, exit_code, timed_out}
    and, when the command ran, its {warnings, warning_counts}.
    Its prepare command runs first, when it has one, and the command gets what
    is left of the one timeout. A failed prepare is one finding that carries
    the tail of its output, and the command does not run."""
    budget = step.timeout
    if step.prepare:
        started = time.monotonic()
        result = run_step(repo, branch, worktree,
                          config_module.StageConfig("prepare", step.prepare, timeout=budget))
        if not result["ok"]:
            return {"findings": [{"path": None, "kind": None, "field": None,
                                  "sentence": "the check prepare exited %s" % result["exit_code"],
                                  "message": "check: the prepare exited %s" % result["exit_code"],
                                  "output": result["output"][-2000:]}],
                    "exit_code": result["exit_code"], "timed_out": step_timed_out(result)}
        budget = max(1, budget - int(time.monotonic() - started))
    command = config_module.StageConfig(step.name, step.command, timeout=budget)
    result = run_step(repo, branch, worktree, command)
    return dict(check_command_warnings(result),
                findings=check_command_findings(result), exit_code=result["exit_code"],
                timed_out=step_timed_out(result))


CHECK_WAIT = 5
CEILING_CHECK_WAIT = 20
CEILING_STATUS_WAIT = 25
CHECK_KEEP = 3600


def start_check_step(bench, repo, branch, worktree, lint):
    """Starts the repository's check step on a thread. Gives its check_id and
    its entry, which holds the lint answer and, when the step ends, its result.
    A finished entry older than an hour is dropped."""
    check_id = os.urandom(8).hex()
    entry = {"repo": repo.name, "branch": branch, "started": time.time(), "lint": lint,
             "result": None, "done": threading.Event()}

    def work():
        try:
            entry["result"] = check_step_findings(repo, branch, worktree, repo.check)
        except Exception as exc:  # the poll reports it; a thread has no caller
            entry["result"] = {"findings": [{"path": None, "kind": None, "field": None,
                                             "sentence": "the check step did not run: %s" % exc,
                                             "message": "check: the step did not run: %s" % exc}],
                               "exit_code": None, "timed_out": False}
        finally:
            entry["done"].set()

    with bench._guard:
        old = time.time() - CHECK_KEEP
        for key in [key for key, item in bench.checks.items()
                    if item["done"].is_set() and item["started"] < old]:
            del bench.checks[key]
        bench.checks[check_id] = entry
    # The thread runs in the call's context: it keeps the call's git token.
    threading.Thread(target=contextvars.copy_context().run, args=(work,),
                     name="check-" + check_id, daemon=True).start()
    return check_id, entry


def check_answer(check_id, entry, wait):
    """Waits up to `wait` seconds for a check step. Gives the lint answer with
    check_id and pending, and for a pending step started_at and
    running_seconds; when the step ended, its state (finished or
    timed_out), its exit code and its findings after the lint's."""
    entry["done"].wait(wait)
    answer = dict(entry["lint"], check_id=check_id)
    if not entry["done"].is_set():
        # started_at and running_seconds let a caller tell a slow step from a stuck one.
        answer.update(pending=True, state="pending", ok=None,
                      started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime(entry["started"])),
                      running_seconds=int(time.time() - entry["started"]),
                      remedy="call check again with this check_id until it is not pending")
        return answer
    result = entry["result"]
    findings = list(answer["findings"]) + result["findings"]
    answer.update(pending=False, state="timed_out" if result["timed_out"] else "finished",
                  exit_code=result["exit_code"], ok=not findings, findings=findings,
                  warnings=result.get("warnings", []),
                  warning_counts=result.get("warning_counts", {}))
    return answer


def shell_errors(program, worktree, rel):
    """Runs `bash -n` on one script. Gives its syntax errors as findings."""
    run = subprocess.run([program, "-n", rel], cwd=worktree, capture_output=True,
                         text=True, timeout=30)
    if run.returncode == 0:
        return []
    lines = [line for line in run.stderr.splitlines() if line.strip()]
    findings = []
    for line in lines:
        match = BASH_ERROR.match(line)
        if match and "syntax error" in match.group(2):
            findings.append({"path": rel, "line": int(match.group(1)), "col": 1,
                             "message": match.group(2)})
    if not findings:
        findings.append({"path": rel, "line": 1, "col": 1,
                         "message": lines[0] if lines else "bash -n failed"})
    return findings


def node_finding(program, worktree, path, rel):
    """Runs `node --check` on one file. Gives its syntax error as one finding, or None."""
    run = subprocess.run([program, "--check", path], cwd=worktree, capture_output=True,
                         text=True, timeout=30)
    if run.returncode == 0:
        return None
    lines = [line for line in run.stderr.splitlines() if line.strip()]
    place = NODE_PLACE.match(lines[0].strip()) if lines else None
    caret = next((line for line in lines if set(line.strip()) == {"^"}), None)
    message = next((line.strip() for line in lines if NODE_MESSAGE.match(line)), None)
    return {"path": rel, "line": int(place.group(1)) if place else 1,
            "col": caret.index("^") + 1 if caret else 1,
            "message": message or (lines[0].strip() if lines else "node --check failed")}


def node_errors(program, worktree, rel):
    """Parses one .js or .mjs file with node. A .js file that node refuses as a
    script for its module syntax is parsed again as a module, from a copy
    outside the worktree: the browser's modules are .js files too. The image's
    Node 22 detects module syntax itself: its `--check` passes a .js module on
    the first parse and never reaches the second, as the real-node test
    `test_the_real_node_passes_a_js_module_on_the_first_parse` measures. The
    second parse, NODE_MODULE and the fake-node test for them are kept for one
    reason: a rig outside the image may hold an older node that does not."""
    finding = node_finding(program, worktree, rel, rel)
    if finding and rel.endswith(".js") and NODE_MODULE.search(finding["message"]):
        with tempfile.TemporaryDirectory(prefix="bench-node-") as scratch:
            copy = os.path.join(scratch, "module.mjs")
            shutil.copyfile(os.path.join(worktree, rel), copy)
            finding = node_finding(program, worktree, copy, rel)
    return [finding] if finding else []


def check(bench, args):
    """Lints the files a change touched: Clojure forms, Python compiles, shell parses,
    .js and .mjs parse,
    .github YAML parses, no workflow line it touched gives runs-on a GitHub-hosted
    runner. Then it starts the repository's check step, when it has one and
    the branch changed a file that is not Markdown,
    and waits for it a while: a step that has not ended answers pending with a
    check_id, and check with that check_id answers it later. It never writes."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    wait = _int(args, "wait", CHECK_WAIT, 0, CEILING_CHECK_WAIT)
    check_id = _text(args, "check_id")
    if check_id is not None:
        with bench._guard:
            entry = bench.checks.get(check_id)
        if entry is None or entry["repo"] != repo.name or entry["branch"] != branch:
            # The steps are held in memory only, so a restart loses every one.
            raise Refusal("unknown_check", check_id=check_id, repo=repo.name, branch=branch,
                          reason="the rig does not hold this check_id: its check step was "
                                 "lost when the bench server restarted, or the id is of "
                                 "another repository or branch",
                          remedy="call check with no check_id to start the check again")
        return check_answer(check_id, entry, wait)
    given = args.get("paths")
    if given is not None and (not isinstance(given, list)
                              or not all(isinstance(item, str) and item for item in given)):
        raise Refusal("input", field="paths", reason="paths is a list of paths")
    findings, skipped, unavailable, clojure, shell, workflows = [], [], [], [], [], []
    scripts = []
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        if given:
            places = [bench.resolve(repo, worktree, item, allow=None) for item in given]
        else:
            places = [(os.path.join(worktree, rel), rel)
                      for rel in changed_paths(bench, repo, branch, worktree)]
        for full, rel in places:
            if not os.path.isfile(full):
                skipped.append(rel)
            elif rel.endswith(CLOJURE_SUFFIXES):
                with open(full, "r", encoding="utf-8", errors="replace") as handle:
                    place = clojure_balance(handle.read())
                if place:
                    findings.append(dict(path=rel, **place))
                else:
                    clojure.append(rel)
            elif rel.endswith(".py"):
                with open(full, "rb") as handle:
                    source = handle.read()
                try:
                    compile(source, rel, "exec", dont_inherit=True)
                except SyntaxError as exc:
                    findings.append({"path": rel, "line": exc.lineno or 1, "col": exc.offset or 1,
                                     "message": exc.msg})
                except ValueError as exc:
                    findings.append({"path": rel, "line": 1, "col": 1, "message": str(exc)})
            elif rel.endswith(".sh"):
                shell.append(rel)
            elif rel.endswith(NODE_SUFFIXES):
                scripts.append(rel)
            elif rel.startswith(".github/") and rel.endswith((".yml", ".yaml")):
                workflows.append((full, rel))
            else:
                skipped.append(rel)
        if workflows:
            findings.extend(yaml_errors(workflows, unavailable))
        if any(is_workflow(rel) for _, rel in places) and not repo.hosted_ok:
            base_head = git.rev_parse(
                base_ref_of(bench.bare_dir(repo.name), bench.base_of(repo, branch)), cwd=worktree)
            findings.extend(hosted_runner_findings(worktree, base_head,
                                                   [rel for _, rel in places],
                                                   allowed=repo.hosted_workflows,
                                                   labels=bench.config.runner_labels))
        hosted = hosted_runner_lines(worktree, repo.hosted_workflows, repo.hosted_ok)
        if shell:
            program = shutil.which("bash")
            if not program:
                unavailable.append("bash not installed on the rig: the shell scripts were not checked")
            else:
                for rel in shell:
                    try:
                        findings.extend(shell_errors(program, worktree, rel))
                    except (OSError, subprocess.SubprocessError) as exc:
                        unavailable.append("bash -n did not answer on %s: %s" % (rel, exc))
        if scripts:
            program = shutil.which("node")
            if not program:
                unavailable.append("node not installed on the rig: the .js and .mjs files were not parsed")
            else:
                for rel in scripts:
                    try:
                        findings.extend(node_errors(program, worktree, rel))
                    except (OSError, subprocess.SubprocessError) as exc:
                        unavailable.append("node --check did not answer on %s: %s" % (rel, exc))
        if clojure:
            program = shutil.which("clj-kondo")
            if not program:
                unavailable.append("clj-kondo not installed on the rig: the Clojure files had the "
                                   "balance check only")
            else:
                with tempfile.TemporaryDirectory(prefix="bench-kondo-") as scratch:
                    config_dir, note = kondo_kit_dir(bench, worktree, clojure, scratch)
                    if note:
                        unavailable.append(note)
                    try:
                        findings.extend(kondo_errors(program, worktree, clojure, config_dir))
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        unavailable.append("clj-kondo did not answer: %s" % exc)
        # The step checks the whole worktree, so the paths of the call do not
        # decide it: every file the branch changed does.
        changed = ([rel for _, rel in places] if not given
                   else changed_paths(bench, repo, branch, worktree))
    answer = {
        "repo": repo.name,
        "branch": branch,
        "ok": not findings,
        "findings": findings,
        "skipped": skipped,
        "unavailable": unavailable,
        "hosted_runs_on": hosted,
    }
    if repo.check is None:
        return answer
    if changed and all(rel.endswith(".md") for rel in changed):
        # A Markdown file is not an input of the step. A file the lint skips
        # can be one, so skipped alone does not stop the step.
        return answer
    check_id, entry = start_check_step(bench, repo, branch, worktree, answer)
    return check_answer(check_id, entry, wait)


EDIT_FIELDS = ("path", "old", "new", "content", "create", "delete", "move_to")
MAX_EDITS = 50
_ON_DISK = "on_disk"


def _operation_of(item):
    """Reads one edit's fields. Gives (operation, old, new)."""
    old = item.get("old")
    new = item.get("new")
    content = item.get("content")
    create = item.get("create")
    if create is not None and not isinstance(create, bool):
        raise Refusal("input", field="create", reason="create is true or false: give the "
                      "content in new, as new with create: true")
    if content is not None:
        # content is a spelling of new for a new file: create true or
        # absent, and no old. Any other use is refused, naming new.
        if new is not None or old is not None or create is False:
            raise Refusal("input", field="content", reason="give the text in new, not content: "
                          "old with new (replace) or new with create: true (a new file)")
        if not isinstance(content, str):
            raise Refusal("input", field="content", reason="a text is necessary")
        new = content
        create = True
    operations = []
    if old is not None:
        operations.append("replace")
    if create:
        operations.append("create")
    if item.get("delete"):
        operations.append("delete")
    if item.get("move_to"):
        operations.append("move")
    if len(operations) != 1:
        raise Refusal("operation", operations=operations,
                      reason="give exactly one of: old with new (replace), new with create: true "
                             "(a new file), delete: true, or move_to")
    return operations[0], old, new


class _Plan:
    """The worktree as the edits so far leave it, before a byte is written.

    A path maps to None (gone), to a text (its new content) or to
    _ON_DISK with the path whose bytes it holds (a file moved as it is).
    """

    def __init__(self):
        self.state = {}
        self.steps = []

    def exists(self, full):
        if full in self.state:
            return self.state[full] is not None
        return os.path.exists(full)

    def is_file(self, full):
        if full in self.state:
            return self.state[full] is not None
        return os.path.isfile(full)

    def text(self, full):
        value = self.state.get(full, (_ON_DISK, full))
        if isinstance(value, tuple):
            with open(value[1], "r", encoding="utf-8") as handle:
                return handle.read()
        return value

    def write(self):
        """Applies the steps in order. The plan has judged each one."""
        for step in self.steps:
            if step[0] == "write":
                os.makedirs(os.path.dirname(step[1]), exist_ok=True)
                with open(step[1], "w", encoding="utf-8") as handle:
                    handle.write(step[2])
            elif step[0] == "delete":
                os.remove(step[1])
            else:
                os.makedirs(os.path.dirname(step[2]), exist_ok=True)
                os.replace(step[1], step[2])


def _nearest(content, old):
    """Gives the line of the file nearest old, for a replace that found nothing.

    The first line of old that is not in the file is the one sought: the
    file's first line with the same words under other spaces, else the
    line most like it by difflib. None when no line is near.
    """
    missing = next((line for line in old.split("\n") if line.strip() and line not in content), None)
    if missing is None:
        return None
    lines = content.split("\n")
    words = " ".join(missing.split())
    for number, line in enumerate(lines, 1):
        if words in " ".join(line.split()):
            return {"line": number, "text": line, "old": missing}
    matcher = difflib.SequenceMatcher(None, "", missing.strip(), autojunk=False)
    best, score = None, 0.6
    for number, line in enumerate(lines, 1):
        matcher.set_seq1(line.strip())
        if matcher.real_quick_ratio() > score and matcher.quick_ratio() > score:
            ratio = matcher.ratio()
            if ratio > score:
                best, score = {"line": number, "text": line, "old": missing}, ratio
    return best


def _nearest_block(content, old, nearest):
    """Gives the file's lines that stand where old would, around the nearest line, verbatim."""
    wanted = old.split("\n")
    first = max(nearest["line"] - wanted.index(nearest["old"]), 1)
    lines = content.split("\n")
    return {"line": first, "text": "\n".join(lines[first - 1: first - 1 + len(wanted)])}


def _lines_of(content, old):
    """Gives the line on which each copy of old starts, at most 20."""
    lines, start = [], content.find(old)
    while start != -1 and len(lines) < 20:
        lines.append(content.count("\n", 0, start) + 1)
        start = content.find(old, start + max(len(old), 1))
    return lines


def _plan_edit(bench, repo, worktree, plan, item, allow_protected, allow):
    """Judges one edit against the plan and adds its steps. Gives its answer."""
    operation, old, new = _operation_of(item)
    full, rel = bench.resolve(repo, worktree, item.get("path"), for_write=True,
                              allow_protected=allow_protected, allow=allow)
    if operation == "replace":
        if new is None or not isinstance(new, str) or not isinstance(old, str):
            raise Refusal("input", field="new", reason="old and new must be texts")
        if old == "" and not plan.exists(full):
            # An empty old on a path that is not there is a new file.
            plan.state[full] = new
            plan.steps.append(("write", full, new))
            return {"path": rel}, full
        if not plan.is_file(full):
            raise Refusal("not_found", path=rel,
                          remedy="the file is not there: new with create: true makes it")
        content = plan.text(full)
        found = content.count(old)
        if found > 1:
            raise Refusal("found", path=rel, found=found, lines=_lines_of(content, old),
                          remedy="old is in the file %d times, starting on lines: give more of the "
                                 "file around the one you mean in old, so it is unique" % found)
        if not found:
            nearest = _nearest(content, old)
            if nearest is None:
                raise Refusal("found", path=rel, found=0, remedy="old is not in the file: copy it from a read")
            raise Refusal("found", path=rel, found=0, nearest=nearest,
                          block=_nearest_block(content, old, nearest),
                          remedy="old is not in the file: nearest is the file's line near its line "
                                 "nearest.old, and block.text is the file's lines where old would "
                                 "stand, from block.line, so copy block.text into old")
        content = content.replace(old, new, 1)
        plan.state[full] = content
        plan.steps.append(("write", full, content))
        return {"path": rel}, full
    if operation == "create":
        if new is None or not isinstance(new, str):
            raise Refusal("input", field="new", reason="give the content in new, as new with create: true")
        if plan.exists(full):
            raise Refusal("exists", path=rel, remedy="use old and new to change the file")
        plan.state[full] = new
        plan.steps.append(("write", full, new))
        return {"path": rel}, full
    if operation == "delete":
        if not plan.is_file(full):
            raise Refusal("not_found", path=rel)
        plan.state[full] = None
        plan.steps.append(("delete", full))
        return {"path": rel, "deleted": True}, None
    target, target_rel = bench.resolve(repo, worktree, item.get("move_to"), for_write=True,
                                       allow_protected=allow_protected, allow=allow)
    if not plan.exists(full):
        raise Refusal("not_found", path=rel)
    if plan.exists(target):
        raise Refusal("exists", path=target_rel)
    plan.state[target] = plan.state.get(full, (_ON_DISK, full))
    plan.state[full] = None
    plan.steps.append(("move", full, target))
    return {"path": target_rel, "from": rel}, target


def edit(bench, args):
    """Changes one path: a replace, a create, a delete or a move."""
    if args.get("edits") is not None:
        raise Refusal("input", field="edits",
                      reason="edit takes the fields of one edit; use edit_many for a list")
    return _edit(bench, args, None)


def edit_many(bench, args):
    """Changes paths with a list of edits.

    The list is judged whole before a byte is written: one refused edit
    writes none of them.
    """
    edits = args.get("edits")
    beside = [key for key in EDIT_FIELDS if args.get(key) is not None]
    if beside:
        raise Refusal("input", field="edits", beside=beside,
                      reason="give edits or the fields of one edit, not both")
    if not isinstance(edits, list) or not edits:
        raise Refusal("input", field="edits", reason="edits is a list of one edit or more")
    if len(edits) > MAX_EDITS:
        raise Refusal("input", field="edits", count=len(edits),
                      reason="at most %d edits in one call" % MAX_EDITS)
    problems = []
    for index, item in enumerate(edits, 1):
        if not isinstance(item, dict):
            problems.append({"refused": "input", "item": index, "field": "edits",
                             "reason": "each edit is an object"})
            continue
        for key in sorted(set(item) - set(EDIT_FIELDS)):
            problems.append({"refused": "input", "item": index, "field": key,
                             "reason": "an edit takes only: " + ", ".join(EDIT_FIELDS)})
    return _edit(bench, args, edits, problems)


COPY_MAX_FILES = 5000
COPY_MAX_BINARY_BYTES = 1048576


def _copy_matches(name, globs):
    """Tells if a source path matches one glob, or sits under a directory a glob names."""
    for pattern in globs:
        bare = pattern.rstrip("/")
        if fnmatch.fnmatch(name, pattern) or name == bare or name.startswith(bare + "/"):
            return True
    return False


def _source_commit(bare, ref):
    """Gives the commit a ref of the source's clone names: a branch first, then a tag or a sha."""
    for spec in ("refs/remotes/origin/" + ref, ref):
        code, out, _ = git.run(["rev-parse", "--verify", "--quiet", spec + "^{commit}"],
                               cwd=bare, check=False)
        if code == 0 and out.strip():
            return out.strip()
    raise Refusal("not_found", from_ref=ref, reason="the ref is not in the source's clone",
                  remedy="name a branch, a tag or a commit of from_repo")


def copy_tree(bench, args):
    """Copies files of one repository at a ref into another's worktree, uncommitted.

    The source is read from its bare clone and never written; the bytes go
    from clone to worktree and never through the caller. Every file is
    judged before a byte is written: one refusal writes none of them.
    """
    source = bench.repo(_text(args, "from_repo", required=True))
    from_ref = check_branch(_text(args, "from_ref", default=source.default_branch))
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    paths = _globs(args, "paths")
    if not paths:
        raise Refusal("input", field="paths", reason="paths is a list of one glob or more")
    exclude = _globs(args, "exclude") or []
    to_path = clean_path(_text(args, "to_path", default="."))
    allow_protected = bool(args.get("allow_protected"))
    allow = _globs(args, "allow")
    ceiling = None
    if args.get("max_lines") is not None:
        ceiling = _int(args, "max_lines", 0, 0, 10000000)
    with bench.lock(source.name):
        bare = bench.fetch(source)
        commit = _source_commit(bare, from_ref)
        listing = git.out(["ls-tree", "-r", "-l", "-z", commit], cwd=bare, timeout=600)
        files, skipped = [], []
        for entry in listing.split("\0"):
            if not entry:
                continue
            meta, name = entry.split("\t", 1)
            mode, kind, sha, size = meta.split()
            if not _copy_matches(name, paths) or _copy_matches(name, exclude):
                continue
            if kind != "blob" or mode == "120000":
                skipped.append({"path": name, "reason": "a submodule or a symlink is not copied"})
                continue
            if deny_pattern(name, source.deny):
                skipped.append({"path": name, "reason": "the source's deny globs hold it"})
                continue
            files.append((name, mode, sha, int(size)))
        if not files:
            raise Refusal("not_found", from_repo=source.name, from_ref=from_ref, paths=paths,
                          reason="no file of the source matches paths")
        if len(files) > COPY_MAX_FILES:
            raise Refusal("too_many", files=len(files), max_files=COPY_MAX_FILES,
                          reason="at most %d files in one copy: narrow paths" % COPY_MAX_FILES)
        blobs = []
        lines = 0
        for name, mode, sha, size in files:
            data = git.blob(sha, cwd=bare)
            binary = b"\0" in data[:8000]
            if binary and size > COPY_MAX_BINARY_BYTES:
                raise Refusal("too_large", path=name, bytes=size, max_bytes=COPY_MAX_BINARY_BYTES,
                              reason="a binary file over the limit is not copied: exclude it")
            if not binary:
                lines += data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
            blobs.append((name, mode, data))
    if ceiling is not None and lines > ceiling:
        raise Refusal("over_ceiling", lines=lines, max_lines=ceiling, files=len(blobs),
                      reason="the copy is over the line ceiling: narrow paths")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        planned = []
        for name, mode, data in blobs:
            dest = name if to_path == "." else to_path + "/" + name
            full, rel = bench.resolve(repo, worktree, dest, for_write=True,
                                      allow_protected=allow_protected, allow=allow)
            if os.path.isdir(full):
                raise Refusal("exists", path=rel, reason="a directory stands where the file would go")
            planned.append((full, rel, mode, data))
        replaced = 0
        for full, rel, mode, data in planned:
            if os.path.isfile(full):
                replaced += 1
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as handle:
                handle.write(data)
            if mode == "100755":
                os.chmod(full, 0o755)
        note_written(worktree, [rel for _, rel, _, _ in planned])
    return {"repo": repo.name, "branch": branch, "from_repo": source.name, "from_ref": from_ref,
            "commit": commit, "files": len(planned), "lines": lines,
            "bytes": sum(len(item[3]) for item in planned), "replaced": replaced,
            "paths": [rel for _, rel, _, _ in planned[:50]], "skipped": skipped[:50]}


def _refused_items(problems):
    """One refusal for a list's bad edits: the first at the top, each in items."""
    problems = sorted(problems, key=lambda problem: problem["item"])
    first = dict(problems[0])
    refusal = Refusal(first.pop("refused"), **first)
    refusal.data["items"] = problems
    return refusal


def _edit(bench, args, edits, problems=None):
    """Plans the edits and writes them together. edits None is the one edit in args.

    Every edit of a list is judged before a refusal, and the refusal names
    each bad one in items: problems holds those edit_many found already.
    """
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    allow_protected = bool(args.get("allow_protected"))
    allow = _globs(args, "allow")
    items = [args] if edits is None else edits
    problems = list(problems or [])
    # The fields of each edit are judged before the lock, as one edit's were.
    for index, item in enumerate(items, 1):
        if any(problem["item"] == index for problem in problems):
            continue
        try:
            _operation_of(item)
        except Refusal as exc:
            if edits is None:
                raise
            problems.append(dict(exc.data, item=index))
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        plan = _Plan()
        results = []
        bad = set(problem["item"] for problem in problems)
        for index, item in enumerate(items, 1):
            if index in bad:
                continue
            try:
                results.append(_plan_edit(bench, repo, worktree, plan, item, allow_protected, allow))
            except Refusal as exc:
                if edits is None:
                    raise
                problems.append(dict(exc.data, item=index))
        if problems:
            raise _refused_items(problems)
        plan.write()
        note_written(worktree, [name for result, _ in results
                                for name in (result["path"], result.get("from"))])
        answers = []
        for result, full in results:
            if full is not None and os.path.isfile(full):
                result["hash"] = git.line(["hash-object", "--", full], cwd=worktree)
            answers.append(result)
        if edits is None:
            answer = {"repo": repo.name, "branch": branch}
            answer.update(answers[0])
            return answer
        return {"repo": repo.name, "branch": branch, "edits": answers}


def _wanted(name, patterns):
    """Tells if a path is one the caller named: the path, a directory of it, or a glob."""
    if patterns is None:
        return True
    for pattern in patterns:
        stem = pattern.rstrip("/")
        if name == stem or name.startswith(stem + "/") or fnmatch.fnmatch(name, pattern):
            return True
    return False


def diff(bench, args):
    """Gives the worktree's uncommitted edits against HEAD, one bounded text per path.

    Each path's text is cut at max_bytes and the whole answer's at max_total;
    a path cut short says truncated. A path a deny glob matches is not served.
    """
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    wanted = _globs(args, "paths")
    max_bytes = _int(args, "max_bytes", 4096, 256, CEILING_MAX_BYTES)
    max_total = _int(args, "max_total", DEFAULT_MAX_BYTES, 256, CEILING_MAX_BYTES)
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        tracked = set(name for name in git.out(["diff", "HEAD", "--name-only", "-z"],
                                                 cwd=worktree).split("\0") if name)
        untracked = set(name for name in git.out(["ls-files", "--others", "--exclude-standard", "-z"],
                                                   cwd=worktree).split("\0") if name)
        files = []
        left = max_total
        for name in sorted(tracked | untracked):
            if deny_pattern(name, repo.deny) or not _wanted(name, wanted):
                continue
            if name in tracked:
                status, argv = "changed", ["diff", "HEAD", "--", name]
            else:
                status, argv = "untracked", ["diff", "--no-index", "--", os.devnull, name]
            data = git.run(argv, cwd=worktree, check=False)[1].encode("utf-8")
            cut = data[:min(max_bytes, left)].decode("utf-8", errors="ignore")
            left -= len(cut.encode("utf-8"))
            files.append({"path": name, "status": status, "bytes": len(data),
                          "truncated": len(cut.encode("utf-8")) < len(data), "diff": cut})
        head = head_of(worktree)
    return {"repo": repo.name, "branch": branch, "head": head, "files": files,
            "truncated": any(item["truncated"] for item in files)}


def stash_ref(branch):
    """Names the ref that holds the edits a pull put aside for a branch."""
    return "refs/bench/stash/" + branch


def stash_dirty(worktree, branch):
    """Puts a dirty worktree's edits aside before a pull. Gives the paths put aside.

    The stash lives under stash_ref, not in the stash list the worktrees
    share, so it outlives a pull that stops on a conflict. A stash a pull
    already holds is kept as it is, and its paths are not named again.
    """
    ref = stash_ref(branch)
    paths = status_paths(worktree)
    if not paths or git.ref_exists(ref, cwd=worktree):
        return []
    code, text, err = git.run(["stash", "push", "-u", "-m", "bench pull " + branch],
                              cwd=worktree, check=False)
    if code != 0:
        raise Refusal("stash_failed", branch=branch, reason=(err or text).strip()[:400])
    git.run(["update-ref", ref, git.rev_parse("refs/stash", cwd=worktree)], cwd=worktree)
    git.run(["stash", "drop", "-q"], cwd=worktree, check=False)
    return paths


def restore_stash(worktree, branch, paths):
    """Puts the edits a pull put aside back. Gives each path with its status.

    A path whose edits meet the pull's changes keeps the conflict markers in
    the file and is conflicted; the index is left plain. When git cannot
    apply the stash at all, the stash stays under its ref and each path is held.
    """
    ref = stash_ref(branch)
    if not git.ref_exists(ref, cwd=worktree):
        return []
    code, _, _ = git.run(["stash", "apply", ref], cwd=worktree, check=False)
    conflicted = unmerged_paths(worktree)
    if code != 0 and not conflicted:
        return [{"path": name, "status": "held"} for name in paths]
    git.run(["reset", "-q"], cwd=worktree, check=False)
    git.run(["update-ref", "-d", ref], cwd=worktree, check=False)
    names = sorted(set(paths) | set(conflicted))
    return [{"path": name, "status": "conflicted" if name in conflicted else "restored"}
            for name in names]


def abort_merge(worktree, repo_name, branch):
    """Gives up a merge in progress and puts back the edits its pull held.

    The worktree is left at the head it had before the merge. With no merge
    in progress nothing moves, and the answer says so.
    """
    answer = {"repo": repo_name, "branch": branch}
    if not git.ref_exists("MERGE_HEAD", cwd=worktree):
        answer.update({"head": head_of(worktree), "aborted": False,
                       "note": "no merge was in progress"})
        return answer
    code, text, err = git.run(["merge", "--abort"], cwd=worktree, check=False)
    if code != 0:
        raise Refusal("abort_failed", branch=branch, reason=git.failure(err, text))
    reapplied = restore_stash(worktree, branch, [])
    dirty = status_paths(worktree)
    answer.update({"head": head_of(worktree), "aborted": True, "reapplied": reapplied,
                   "dirty": len(dirty), "dirty_paths": dirty[:100]})
    return answer


def _source_branch(args, branch):
    """Gives the branch a pull from branch merges in: a plain name, not the worktree's."""
    name = _text(args, "source_branch")
    if name is None:
        raise Refusal("input", field="source_branch", reason="from branch needs source_branch")
    try:
        check_branch(name)
    except Refusal as exc:
        raise Refusal("input", field="source_branch", reason=exc.data.get("reason"))
    if name.startswith(("origin/", "refs/", "remotes/")):
        raise Refusal("input", field="source_branch",
                      reason="give the plain branch name, without a remote or ref prefix")
    if name == branch:
        raise Refusal("input", field="source_branch",
                      reason="that is the worktree's own branch: use from head")
    return name


def _merge_in(worktree, branch, base, remote):
    """Merges remote into the worktree: fast-forward only when base is None."""
    before = status_paths(worktree)
    if base is None:
        code, text, err = git.run(["merge", "--ff-only", remote], cwd=worktree, check=False)
        if code != 0:
            reset = undo_merge(worktree, before)
            raise Refusal("not_fast_forward", branch=branch,
                          reason=(err or text).strip()[:400], reset=reset[:100],
                          remedy="use pull from base, or discard")
        return {"head": head_of(worktree), "merged": True, "conflicts": []}
    code, text, err = git.run(["merge", "--no-edit", remote], cwd=worktree, check=False)
    conflicts = []
    if code != 0:
        conflicts = unmerged_paths(worktree)
        if not conflicts:
            # A merge that failed leaves the worktree as it was before it.
            reset = undo_merge(worktree, before)
            raise Refusal("merge_failed", branch=branch, base=base,
                          reason=(err or text).strip()[:400], reset=reset[:100])
    answer = {
        "base": base,
        "head": head_of(worktree),
        "merged": code == 0,
        "conflicts": conflicts,
        "merge_in_progress": bool(conflicts),
        "note": ("the markers stay in the files and the merge stays in progress: "
                 "remove them, then pull or submit") if conflicts else "",
    }
    if conflicts:
        answer["markers"] = conflict_ranges(worktree, conflicts)
    return answer


def pull(bench, args):
    """Brings the worktree to the branch head, or merges the base or a named branch in.

    A dirty worktree's edits are put aside first and put back after the
    merge (reapplied). A merge that stops on a conflict holds them until a
    later pull finishes it, or a pull with abort gives it up.
    """
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    source = _text(args, "from", default="base")
    if source not in ("base", "head", "branch"):
        raise Refusal("input", field="from", reason="use base, head or branch")
    abort = args.get("abort", False)
    if not isinstance(abort, bool):
        raise Refusal("input", field="abort", reason="use true or false")
    named = _source_branch(args, branch) if source == "branch" and not abort else None
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        if abort:
            return abort_merge(worktree, repo.name, branch)
        if git.ref_exists("MERGE_HEAD", cwd=worktree):
            # A merge a conflicted pull left: commit it once its markers are gone.
            marked = finish_merge(worktree)
            if marked:
                return {"repo": repo.name, "branch": branch, "head": head_of(worktree),
                        "merged": False, "conflicts": marked, "merge_in_progress": True,
                        "markers": conflict_ranges(worktree, marked),
                        "note": MERGE_NOTE}
        bare = bench.fetch(repo)
        base = None
        if source == "head":
            remote = "refs/remotes/origin/" + branch
            if not git.ref_exists(remote, cwd=bare):
                return {"repo": repo.name, "branch": branch, "head": head_of(worktree),
                        "merged": False, "conflicts": [],
                        "reason": "the branch is not on the remote"}
        elif named:
            # A branch of the same remote, merged in exactly as the base is.
            remote = "refs/remotes/origin/" + named
            if not git.ref_exists(remote, cwd=bare):
                raise Refusal("input", field="source_branch",
                              reason="the branch is not on the remote")
            base = named
        else:
            base = bench.base_of(repo, branch)
            remote = base_ref_of(bare, base)
        stashed = stash_dirty(worktree, branch)
        try:
            merged = _merge_in(worktree, branch, base, remote)
        except Refusal as exc:
            exc.data["reapplied"] = restore_stash(worktree, branch, stashed)
            raise
        answer = {"repo": repo.name, "branch": branch}
        answer.update(merged)
        if named:
            answer["source_branch"] = answer.pop("base")
        if merged.get("merge_in_progress"):
            answer["reapplied"] = [{"path": name, "status": "held"} for name in stashed]
        else:
            answer["reapplied"] = restore_stash(worktree, branch, stashed)
        return answer


def conflicts(bench, args):
    """Trial-merges the base into a worktree and gives the unmerged paths.

    The merge is aborted before the answer, so the worktree is left as it
    was. A dirty worktree is refused rather than merged over.
    """
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    base = check_branch(_text(args, "base", default=repo.default_branch))
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        dirty = status_paths(worktree)
        if dirty:
            raise Refusal("dirty", branch=branch, paths=dirty[:50],
                          remedy="submit or discard the edits, then ask again")
        bare = bench.fetch(repo)
        remote = base_ref_of(bare, base)
        code, text, err = git.run(["merge", "--no-commit", "--no-ff", remote],
                                  cwd=worktree, check=False)
        try:
            paths = unmerged_paths(worktree) if code != 0 else []
            if code != 0 and not paths:
                raise Refusal("merge_failed", branch=branch, base=base,
                              reason=(err or text).strip()[:400])
        finally:
            # An up-to-date merge leaves no MERGE_HEAD, so the abort may fail.
            git.run(["merge", "--abort"], cwd=worktree, check=False)
        return {"repo": repo.name, "branch": branch, "base": base, "paths": paths}


def submit(bench, args):
    """Commits every change with the trailers, then pushes, or lands."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    message = _text(args, "message", required=True)
    max_lines = args.get("max_lines")
    trailers = args.get("trailers")
    if trailers is None:
        # Without trailers, the seat and the sitting of the call are the trailers.
        trailers = ["Waymark-%s: %s" % (key.capitalize(), value)
                    for key, value in sorted(marks_of(args).items())]
    if isinstance(trailers, dict):
        trailers = ["%s: %s" % (key, value) for key, value in sorted(trailers.items())]
    if not isinstance(trailers, list):
        raise Refusal("input", field="trailers", reason="give a list of 'Key: value' texts")
    clean_trailers = []
    for item in trailers:
        if not isinstance(item, str) or "\n" in item or ":" not in item:
            raise Refusal("input", field="trailers", reason="each trailer is one 'Key: value' text")
        clean_trailers.append(item.strip())
    if branch == repo.default_branch:
        raise Refusal("default_branch", branch=branch, default_branch=repo.default_branch,
                      remedy="submit on a work branch, not on the default branch")
    land = repo.land
    if land and branch == land.target:
        raise Refusal("default_branch", branch=branch, default_branch=land.target,
                      remedy="submit on a work branch, not on the target branch")
    wait = _int(args, "wait", DEFAULT_WAIT, 0, CEILING_WAIT)
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 1024, CEILING_MAX_BYTES)
    want_pr = args.get("pull_request", True)
    title = _text(args, "title", default=message.strip().splitlines()[0][:200])
    description = _text(args, "description", default="")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        no_setup_unready(bench, repo, branch)
        paths = status_paths(worktree)
        committed = False
        files = added = removed = 0
        against = "HEAD"
        if paths:
            if git.ref_exists("MERGE_HEAD", cwd=worktree):
                marked = marked_paths(worktree, unmerged_paths(worktree))
                if marked:
                    raise Refusal("conflicts", paths=marked, merge_in_progress=True,
                                  remedy="resolve the conflict markers in these paths, "
                                         "then submit again")
            # A refusal puts the index back byte for byte, as _scratch_commit does:
            # a reset keeps MERGE_HEAD but drops the unmerged entries, and a later
            # pull's finish_merge would then find none and commit the markers.
            index = os.path.join(worktree, git.line(["rev-parse", "--git-path", "index"],
                                                    cwd=worktree))
            saved = index + ".bench-submit"
            shutil.copyfile(index, saved)
            git.run(["add", "-A", "--", "."], cwd=worktree)
            try:
                against, target = _against_of(bench, repo, branch, worktree,
                                              fetch=max_lines is not None)
            except BaseException:
                os.replace(saved, index)
                raise
            stat = git.out(["diff", "--cached", "--numstat", against], cwd=worktree)
            workflows = []
            for row in stat.splitlines():
                cells = row.split("\t")
                if len(cells) < 3:
                    continue
                files += 1
                if ".github/workflows/" in cells[2]:
                    workflows.append(cells[2])
                if cells[0].isdigit():
                    added += int(cells[0])
                if cells[1].isdigit():
                    removed += int(cells[1])
            if max_lines is not None:
                ceiling = _int(args, "max_lines", 0, 0, 1000000)
                if added + removed > ceiling:
                    os.replace(saved, index)
                    raise Refusal("over_ceiling", lines=added + removed, max_lines=ceiling,
                                  files=files, against=against, target=target,
                                  remedy="make the change smaller, or raise the ceiling")
            hosted = [] if repo.hosted_ok else hosted_runner_findings(worktree, against, git.out(
                ["-c", "core.quotePath=false", "diff", "--cached", "--name-only", "--no-renames",
                 "--diff-filter=d", against, "--", ".github/workflows"],
                cwd=worktree).splitlines(), cached=True, allowed=repo.hosted_workflows,
                labels=bench.config.runner_labels)
            if hosted:
                os.replace(saved, index)
                raise Refusal("hosted_runner", findings=hosted,
                              house_labels=list(bench.config.runner_labels),
                              reason="the change adds or changes a runs-on to a GitHub-hosted "
                                     "runner, and CI runs on the house's runners only",
                              remedy="give runs-on the house's labels in these lines, "
                                     "then submit again")
            credential = bench.credentials.get(repo.name) or {}
            if workflows and "workflows" in (credential.get("missing") or []):
                # GitHub rejects the push of a workflow file without it.
                os.replace(saved, index)
                raise Refusal("missing_workflow_permission", repo=repo.name,
                              permission="workflows", classic_scope="workflow", paths=workflows,
                              reason="the rig's GitHub token lacks the workflows permission, "
                                     "so GitHub would reject the push",
                              remedy="give the token Workflows: read and write (classic: the "
                                     "workflow scope), or leave .github/workflows/ out of the change")
            commit_args = ["commit", "-m", message]
            for item in clean_trailers:
                commit_args += ["--trailer", item]
            code, text, err = git.run(commit_args, cwd=worktree, check=False)
            if code != 0:
                os.replace(saved, index)
                raise Refusal("commit_failed", reason=git.failure(err, text))
            os.remove(saved)
            clear_written(worktree)
            committed = True
        elif not land or not _has_work_to_land(bench, repo, branch, worktree):
            raise Refusal("nothing_to_commit", repo=repo.name, branch=branch)
        commit = head_of(worktree)
        if not land:
            code, text, err = git.run(["push", "origin", "HEAD:refs/heads/" + branch],
                                      cwd=worktree, check=False, timeout=600)
            if code != 0:
                raise Refusal("push_rejected", commit=commit,
                              reason=git.failure(err, text),
                              remedy="use pull from head, then submit again")
            return {
                "repo": repo.name,
                "branch": branch,
                "commit": commit,
                "pushed": True,
                "files": files,
                "lines_added": added,
                "lines_removed": removed,
                "against": against,
            }
        item = bench.landings.get(repo, branch, create=True)
        item.start(commit, bool(want_pr), title, description, clean_trailers,
                   marks=marks_of(args), answers=_text(args, "for", default=None))
    item.wait(wait)
    view = item.view(max_bytes)
    answer = {
        "repo": repo.name,
        "branch": branch,
        "commit": commit,
        "committed": committed,
        "files": files,
        "lines_added": added,
        "lines_removed": removed,
        "against": against,
        "pushed": view["pushed"],
        "landing": view,
    }
    if view["state"] == "failed":
        raise Refusal("landing_failed", step=view["failed_step"], reason=view["reason"],
                      remedy="read landing.steps, fix the worktree, then submit again", **answer)
    return answer


def _against_of(bench, repo, branch, worktree, fetch=False):
    """Gives the commit the change's size is counted against, and the target.

    It is the merge base of the change with its target: what the pull
    request's diff shows. A merge of the base that the change carries is
    on both sides of that diff, so only the change's own lines count.
    While a merge is in progress, MERGE_HEAD is one side of the change.
    Without a target ref or a merge base, the count is against HEAD. The
    target is the landing's (a parent branch when it is stacked on one),
    read after the fetch; without a land block it is the branch's base.
    """
    bare = bench.bare_dir(repo.name)
    if fetch:
        if git.run(["fetch", "--prune", "origin"], cwd=bare, check=False, timeout=600)[0] == 0:
            bench.follow_bases(repo, bare)
    target = (bench.landing_target(repo, branch) if repo.land
              else bench.base_of(repo, branch))
    try:
        target_ref = base_ref_of(bare, target)
    except Refusal:
        return "HEAD", target
    heads = ["HEAD"]
    if git.ref_exists("MERGE_HEAD", cwd=worktree):
        heads.append("MERGE_HEAD")
    # merge-base A B C: the base of A and a merge of B and C.
    code, text, _ = git.run(["merge-base", target_ref] + heads, cwd=worktree, check=False)
    if code != 0 or not text.strip():
        return "HEAD", target
    against = text.split()[0]
    # A stacked branch whose parent was squashed or rebased away counts from
    # its fork point, so the parent's commits are not counted as its own.
    fork = bench.fork_point(repo, branch, worktree) if repo.land else None
    if fork and fork != against and git.run(
            ["merge-base", "--is-ancestor", against, fork], cwd=worktree, check=False)[0] == 0:
        return fork, target
    return against, target


def _has_work_to_land(bench, repo, branch, worktree):
    """Tells if a clean worktree still has a landing to do."""
    remote = "refs/remotes/origin/" + branch
    if not git.ref_exists(remote, cwd=worktree):
        return True
    if git.rev_parse(remote, cwd=worktree) != head_of(worktree):
        return True
    item = bench.landings.get(repo, branch)
    return item is not None and item.state.get("state") != "landed"


def feedback(bench, args):
    """Gathers what the change caused: the landing, the pull request, the pipelines, the reviews."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 1024, CEILING_MAX_BYTES)
    log_bytes = _int(args, "log_bytes", 4096, 256, 32768)
    bench.worktree(repo, branch)
    land = repo.land
    item = bench.landings.get(repo, branch)
    target = bench.landing_target(repo, branch)
    answer = {
        "repo": repo.name,
        "branch": branch,
        "target": target,
        "target_is_parent": bench.target_is_parent(repo, target),
        "landing": item.view(max_bytes // 2) if item else None,
        "pull_request": None,
        "pipelines": [],
        "statuses": [],
        "comments": [],
        "findings": [],
        "unavailable": [],
    }
    findings = []
    if item:
        findings.extend(item.findings(max_bytes // 2))
    if not land or land.pull_request is None:
        answer["unavailable"].append("forge: no pull_request block in the land block of bench.json")
        answer["findings"] = findings
        return answer
    try:
        client = forge.client(repo)
    except forge.ForgeError as exc:
        answer["unavailable"].append("forge: %s" % exc)
        answer["findings"] = findings
        return answer

    started = _clock()

    def left(until):
        return started + until - _clock()

    def attempt(name, function, default, until=FEEDBACK_WINDOW):
        if left(until) <= 0:
            answer["unavailable"].append("%s: %s" % (name, FEEDBACK_SPENT))
            return default
        try:
            with forge.within(left(until)):
                return function()
        except forge.ForgeError as exc:
            answer["unavailable"].append("%s: %s" % (name, exc))
            return default

    pr = attempt("pull_request", lambda: client.find_pull_request(branch, target), None,
                 FEEDBACK_READS)
    if pr is None and item and (item.state.get("pull_request") or {}).get("number"):
        number = item.state["pull_request"]["number"]
        pr = attempt("pull_request", lambda: client.pull_request(number), None, FEEDBACK_READS)
    answer["pull_request"] = pr
    if pr and pr.get("state") in ("declined", "closed", "superseded"):
        findings.append({"source": "pull_request", "severity": "error",
                         "message": "the pull request is %s" % pr["state"], "url": pr.get("url")})
    if pr and pr.get("changes_requested"):
        findings.append({"source": "review", "severity": "error",
                         "message": "changes requested by %s" % ", ".join(pr["changes_requested"]),
                         "url": pr.get("url")})
    auto = (item.state.get("auto_merge") if item else None) or {}
    if auto.get("refused"):
        findings.append({"source": "auto_merge", "severity": "warning",
                         "message": "auto-merge is not on: %s" % auto["refused"],
                         "url": pr.get("url") if pr else None})

    head = (pr or {}).get("head") or (item.state.get("head") if item else None)
    pipelines = attempt("pipelines", lambda: client.pipelines(branch), [], FEEDBACK_READS)
    chosen = pipelines_of_head(pipelines, head)
    answer["pipelines"] = pipelines[:5] + [p for p in chosen if p not in pipelines[:5]]
    read = []  # (pipeline, step, log) of each failed step; log is None when none came
    dead = []  # (pipeline, step, None) of each job of an interrupted pipeline
    for pipeline in chosen:
        if pipeline.get("result") in ("failed", "error", "failure", "stopped", "cancelled",
                                      "timed_out"):
            steps = attempt("steps", lambda: client.steps(pipeline["id"]), [], FEEDBACK_READS)
            logs = attempt("logs", lambda: mark_fetch_failures(client, pipeline["id"], steps), {},
                           FEEDBACK_READS)
            pipeline["steps"] = steps
            stopped = interrupted_of(steps)
            if stopped:
                dead.extend((pipeline, step, None) for step in stopped)
                findings.append({
                    "source": "pipeline", "severity": "interrupted",
                    "message": interrupted_message(stopped),
                    "jobs": [step.get("name") for step in stopped], "url": pipeline.get("url"),
                })
                continue
            for step in steps:
                if step.get("result") not in ("failed", "error", "failure"):
                    continue
                try:
                    if step.get("id") in logs:
                        log = logs[step.get("id")]
                    elif left(FEEDBACK_READS) <= 0:
                        log = "(no log: %s)" % FEEDBACK_SPENT
                    else:
                        with forge.within(left(FEEDBACK_READS)):
                            log = client.step_log(pipeline["id"], step["id"]) or ""
                except forge.ForgeError as exc:
                    log = "(no log: %s)" % exc
                if not log.strip() or log.startswith("(no log:"):
                    reason = log[len("(no log: "):-1] if log.strip() else "the forge gave an empty log"
                    answer["unavailable"].append("log: %s %s: %s" % (
                        pipeline.get("kind") or "pipeline", step.get("name"), reason))
                    read.append((pipeline, step, None))
                    marked = []
                else:
                    read.append((pipeline, step, log))
                    cleaned = remember_log(bench, repo, pipeline["id"], step["id"], log)
                    marked = _marked_numbers(cleaned)
                log = log_tail(log, log_bytes)
                findings.append({
                    "source": "pipeline", "step": step.get("name"), "severity": "error",
                    "message": log + LOG_HINT % json.dumps(step.get("name")),
                    "locations": landing_module.locations(log),
                    "url": pipeline.get("url"), "job": step.get("name"), "lines": marked[:50],
                })
        elif pipeline.get("state") in ("in_progress", "pending", "queued", "inprogress"):
            findings.append({"source": "pipeline", "severity": "info",
                             "message": "the pipeline is still running", "url": pipeline.get("url")})

    if head:
        statuses = attempt("statuses", lambda: client.statuses(head), [])
        answer["statuses"] = statuses
        for status in statuses:
            if status.get("state") in ("failed", "failure", "error", "stopped"):
                finding = {
                    "source": "status", "name": status.get("name"), "severity": "error",
                    "message": status.get("description") or "%s failed" % status.get("name"),
                    "url": status.get("url"),
                }
                stopped = step_of_status(status, dead)
                if stopped:
                    finding["severity"] = "interrupted"
                    finding["message"] = ((DEPENDENCY_FETCH if stopped[1].get("fetch") else INTERRUPTED)
                                          % status.get("name"))
                    findings.append(finding)
                    continue
                found = step_of_status(status, read)
                if found and found[2] is not None:
                    pipeline, step, _ = found
                    finding["message"] += ": the log of step %s is in the pipeline finding of %s" % (
                        step.get("name"), pipeline.get("url"))
                    finding["log_in"] = {"source": "pipeline", "step": step.get("name"),
                                         "url": pipeline.get("url")}
                elif not found and status_of_pipeline(status, pipelines):
                    answer["unavailable"].append(
                        "log: %s: the check belongs to a pipeline whose failed step log was not read"
                        % status.get("name"))
                findings.append(finding)

    if pr and pr.get("number") is not None:
        comments = attempt("comments", lambda: client.comments(pr["number"]), [])
        answer["comments"] = comments[:200]
        for comment in comments:
            findings.append({
                "source": "review", "severity": "comment", "author": comment.get("author"),
                "path": comment.get("path"), "line": comment.get("line"),
                "message": comment.get("text"), "created": comment.get("created"),
                "url": comment.get("url"), "reply_to": comment.get("reply_to"),
            })
    answer["findings"] = findings
    return cap_answer(answer, max_bytes)


# The lines of a test report that must survive the cut of a log: clojure.test
# and the like name the failure, the two values and the count. A drive
# (ui-drive.mjs) throws `FAILED: <name>` or `timed out waiting for <what>`, and
# ends with `CONSOLE ERRORS:` and one line for each. Node prints the source line
# of the throw, `throw new Error("FAILED: " + name)`, three lines above its
# `Error:` line; only the `Error: FAILED: ` line is a mark, so one failed check
# is one hit. The values a story prints just before the block are five lines
# above that mark.
LOG_MARKERS = re.compile(
    r"FAIL in|ERROR in|expected:|actual:|Ran \d+ tests|\d+ failures?, \d+ errors?"
    r"|\d+ tests?, \d+ assertions?, \d+ errors?, \d+ failures?|Uncaught exception|Exception: |ExceptionInfo"
    r"|Error: FAILED: |timed out waiting for |CONSOLE ERRORS:")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LOG_AFTER_MARK = 8
# A thrown error prints `Execution error (Class) at ...`, then its message on the
# lines after it, up to a blank line or a stack frame.
EXECUTION_ERROR = "Execution error ("
EXECUTION_ERROR_LINES = 20
# A drive's mark keeps the lines just above it: the values its story printed.
DRIVE_MARK = re.compile(r"FAILED: |timed out waiting for ")
LOG_BEFORE_MARK = 5


def _marked_numbers(lines):
    """Gives the numbers, from 1, of a log's marked lines. A drive's mark brings the
    LOG_BEFORE_MARK lines above it that are not blank, as _marked_lines keeps them."""
    numbers = []
    for index, line in enumerate(lines):
        if not LOG_MARKERS.search(line):
            continue
        if DRIVE_MARK.search(line):
            for before in range(max(0, index - LOG_BEFORE_MARK), index):
                if lines[before].strip() and not (numbers and before + 1 <= numbers[-1]):
                    numbers.append(before + 1)
        numbers.append(index + 1)
    return numbers


# GitHub marks a failed step ##[error], and opens each step with ##[group]Run and
# its header's ##[endgroup]. A job log's tail is the post-job cleanup, so a
# failure with no test marker takes the failed step's last lines instead.
LOG_ERROR = "##[error]"
LOG_STEP_BOUNDS = ("##[endgroup]", "##[group]Run ")
LOG_STEP_LINES = 12
# GitHub starts each line of a job log with the time it was written.
LOG_STAMP = re.compile(r"^﻿?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
LOG_CACHE_SECONDS = 3600
LOG_HINT = "\nread more with bench__log {job: %s}"
LOG_MODES = ("markers", "grep", "range")
# A failed job with no marked line answers this many lines: those that end at
# its ##[error], or its last ones.
LOG_NO_MARK_LINES = 60
LOG_NO_MARK_NOTE = ("no marker matched in this failed job: these are the lines up to its "
                    "##[error], or its last lines. Read others with mode: \"grep\" and a "
                    "pattern, or mode: \"range\" with offset and limit.")


# A job that was cancelled, timed out or stopped in setup ran no test: its
# red is the runner's, and rerun starts it again.
INTERRUPTED = ("ci: interrupted: %s cancelled or stopped before a test ran, no log: "
               "call rerun and the bench reruns it")
# A job whose log ends on a registry's 403, 429 or 5xx before any test ran died
# fetching its dependencies or its image: its red is the registry's.
DEPENDENCY_FETCH = ("ci: interrupted: dependency fetch: %s died fetching a dependency or an "
                    "image before a test ran: call rerun and the bench reruns it")
# A job that only gathers the others is red because they did not finish.
GATHERED = "; %s is red only because they did not finish, and rerun starts it again too"
# The answer of a registry that refused or failed a fetch, and the words that
# say the line is a fetch. A line of a test report keeps the job a red test step.
FETCH_STATUS = re.compile(r"(?i)\b(?:403|429|5\d\d)\b|forbidden|too ?many ?requests|rate limit"
                          r"|bad gateway|service unavailable|gateway time-?out")
FETCH_SOURCE = re.compile(r"(?i)maven|clojars|ghcr\.io|docker\.io|registry|artifact|classpath"
                          r"|could not transfer|failed to (?:read|fetch|download|resolve|pull)"
                          r"|error (?:building classpath|pulling)|manifest|toomanyrequests|pull rate")
TEST_REPORTED = re.compile(r"FAIL in|ERROR in|Ran \d+ tests|\d+ tests?, \d+ assertions?"
                           r"|\d+ failures?, \d+ errors?|Error: FAILED: |=+ .*\b\d+ (?:passed|failed)\b")


def died_fetching(log):
    """Tells if a failed job's log ended on a dependency or registry fetch
    before any test ran: a fetch line with a 403, 429 or 5xx, and no test report."""
    if not log or log.startswith("(no log:"):
        return False
    lines = [LOG_STAMP.sub("", ANSI_ESCAPE.sub("", line)) for line in log.splitlines()]
    if any(TEST_REPORTED.search(line) for line in lines):
        return False
    return any(FETCH_STATUS.search(line) and FETCH_SOURCE.search(line) for line in lines)


def mark_fetch_failures(client, pipeline_id, steps):
    """Marks interrupted each failed job of a pipeline that died fetching its
    dependencies, then each job that only gathers it, and gives {job id: log}
    of the logs it read, so a caller reads each one time."""
    logs = {}
    for step in steps:
        if step.get("result") not in ("failed", "error", "failure") or step.get("interrupted"):
            continue
        try:
            log = client.step_log(pipeline_id, step["id"]) or ""
        except forge.ForgeError as exc:
            log = "(no log: %s)" % exc
        logs[step.get("id")] = log
        if died_fetching(log):
            step["interrupted"] = True
            step["fetch"] = True
    needs_of_run = getattr(client, "needs_of_run", None)
    if (needs_of_run and any(s.get("fetch") for s in steps)
            and any(s.get("result") == "failure" and not s.get("interrupted") for s in steps)):
        forge.mark_aggregates(steps, needs_of_run(pipeline_id))
    return logs


def interrupted_message(stopped):
    """Gives the message of the interrupted jobs of one pipeline."""
    gathered = [step.get("name") or "job" for step in stopped if step.get("aggregate")]
    fetched = [step.get("name") or "job" for step in stopped if step.get("fetch")]
    names = [step.get("name") or "job" for step in stopped
             if not step.get("aggregate") and not step.get("fetch")]
    if fetched:
        message = DEPENDENCY_FETCH % ", ".join(fetched)
        if names:
            message += "; %s cancelled or stopped before a test ran" % ", ".join(names)
    else:
        message = INTERRUPTED % ", ".join(names or gathered)
    if (names or fetched) and gathered:
        message += GATHERED % ", ".join(gathered)
    return message


def interrupted_of(steps):
    """Gives the interrupted jobs of a pipeline, or [] when a job is red."""
    if any(step.get("result") in ("failed", "error", "failure") and not step.get("interrupted")
           for step in steps):
        return []
    return [step for step in steps if step.get("interrupted")]


RUN_HISTORY_CEILING = 20


def pipelines_of_head(pipelines, head):
    """Gives the newest pipeline of each workflow on the head commit.

    A forge runs several workflows on one push, and the newest of them is
    not always the one that failed. Without a head, or when no pipeline
    names it, the newest pipeline of each workflow counts.
    """
    on_head = [p for p in pipelines if head and p.get("commit") == head]
    chosen = []
    kinds = set()
    for pipeline in on_head or pipelines:
        kind = pipeline.get("kind")
        if kind in kinds:
            continue
        kinds.add(kind)
        chosen.append(pipeline)
    return chosen


def step_of_status(status, read):
    """Gives the (pipeline, step, log) whose job made a failed status, or None."""
    url = status.get("url") or ""
    for pipeline, step, log in read:
        if step.get("name") and step.get("name") == status.get("name"):
            return pipeline, step, log
        if step.get("id") is not None and url.endswith("/job/%s" % step["id"]):
            return pipeline, step, log
    return None


def status_of_pipeline(status, pipelines):
    """Tells if a status is a job of one of the pipelines."""
    url = status.get("url") or ""
    if "/actions/runs/" in url:
        return True
    return any(p.get("url") and url.startswith(p["url"] + "/") for p in pipelines)


def log_tail(text, size):
    """Gives the end of a log in size bytes, keeping the lines of the test report.

    The colors come off first. The marked lines lead: each marker, then the
    lines around it (a few after, for an exception's first frames), and the
    rest of the room goes to the last lines. A gap is "...". A log with no
    marker gives the failed step's lines up to its ##[error], not the post-job
    cleanup; the plain tail only when neither is found.
    """
    text = ANSI_ESCAPE.sub("", text or "")
    if not text or len(text.encode("utf-8", "replace")) <= size:
        return text
    lines = text.splitlines()
    marks = [i for i, line in enumerate(lines) if LOG_MARKERS.search(line)]
    if not marks:
        step = _failed_step_lines(clean_log(text))
        if step:
            return landing_module.tail("\n".join(step), size)
        return landing_module.tail(text, size)

    def cost(index):
        return len(lines[index].encode("utf-8", "replace")) + 5

    keep = set()
    used = 0
    for mark in marks:
        if used + cost(mark) <= size:
            keep.add(mark)
            used += cost(mark)
    for mark in marks:
        before = LOG_BEFORE_MARK if DRIVE_MARK.search(lines[mark]) else 2
        window = [i for i in range(max(0, mark - before), min(len(lines), mark + 1 + LOG_AFTER_MARK))
                  if i not in keep]
        extra = sum(cost(i) for i in window)
        if used + extra > size:
            continue
        keep.update(window)
        used += extra
    index = len(lines) - 1
    while index >= 0 and used + cost(index) <= size:
        if index not in keep:
            keep.add(index)
            used += cost(index)
        index -= 1
        while index in keep:
            index -= 1
    if not keep:
        return landing_module.tail(text, size)
    out = []
    last = -1
    for i in sorted(keep):
        if i != last + 1:
            out.append("...")
        out.append(lines[i])
        last = i
    return "\n".join(out)


def clean_log(text):
    """Gives the lines of a log, without the colors and without GitHub's timestamps."""
    return [LOG_STAMP.sub("", ANSI_ESCAPE.sub("", line)) for line in (text or "").splitlines()]


def cut_line(text, width):
    """Cuts a line at width characters. A cut line ends in '… (+N)', N the characters dropped."""
    if len(text) <= width:
        return text
    return "%s… (+%d)" % (text[:width], len(text) - width)


def remember_log(bench, repo, run_id, job_id, text):
    """Cleans a job's log, keeps its lines for an hour, and gives them."""
    lines = clean_log(text)
    with bench._guard:
        now = _clock()
        for key in [key for key, (at, _) in bench.logs.items() if now - at > LOG_CACHE_SECONDS]:
            del bench.logs[key]
        bench.logs[(repo.name, run_id, job_id)] = (now, lines)
    return lines


def job_lines(bench, repo, client, run_id, job_id):
    """Gives a job's cleaned lines: from the rig when read within the hour, else from the forge."""
    with bench._guard:
        held = bench.logs.get((repo.name, run_id, job_id))
    if held and _clock() - held[0] <= LOG_CACHE_SECONDS:
        return held[1]
    try:
        text = client.step_log(run_id, job_id) or ""
    except forge.ForgeError as exc:
        text = "(no log: %s)" % exc
    if not text.strip() or text.startswith("(no log:"):
        raise Refusal("log", reason=text.strip() or "the forge gave an empty log")
    return remember_log(bench, repo, run_id, job_id, text)


def run_history(repo, branch, args):
    """Lists the newest runs of a branch, each with its jobs' results, and
    counts the green runs in a row from the newest. truncated says the page
    of the branch's newest runs was full before that many of workflow were found."""
    page = 100
    count = _int(args, "runs", 10, 1, RUN_HISTORY_CEILING)
    workflow = _text(args, "workflow")
    for field in ("job", "run_id"):
        if args.get(field) is not None:
            raise Refusal("input", field=field,
                          reason="runs lists the runs; read one run's job without runs")
    try:
        client = forge.client(repo)
        found = client.pipelines(branch, limit=page)
        full = len(found) >= page
        known = sorted({p.get("kind") for p in found if p.get("kind")})
        if workflow:
            found = [p for p in found if p.get("kind") == workflow]
            if not found:
                raise Refusal("workflow", repo=repo.name, branch=branch, workflow=workflow,
                              workflows=known,
                              reason="no run of this workflow is among the branch's newest runs")
        rows = []
        for run in found[:count]:
            rows.append({"run_id": run.get("id"), "number": run.get("number"),
                         "workflow": run.get("kind"), "state": run.get("state"),
                         "result": run.get("result"), "commit": run.get("commit"),
                         "created": run.get("created"), "url": run.get("url"),
                         "jobs": [{"job": job.get("name"), "result": job.get("result")}
                                  for job in client.steps(run["id"])]})
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=str(exc))
    green = 0
    for row in rows:
        if row["result"] != "success":
            break
        green += 1
    return {"repo": repo.name, "branch": branch, "workflow": workflow or None,
            "workflows": known, "runs": rows, "green_in_a_row": green,
            "truncated": bool(workflow) and full and len(rows) < count}


def log(bench, args):
    """Reads one job's log of the newest run on a branch's head: its jobs, the
    marked lines, a grep, or a range. Every line comes cleaned and cut."""
    with forge.within(FEEDBACK_WINDOW):
        return _log(bench, args, _clock() + FEEDBACK_WINDOW)


def _log(bench, args, ends):
    """Reads the log inside the window that ends at ends; a job list past it gives no counts."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    if args.get("runs") is not None:
        return run_history(repo, branch, args)
    max_bytes = _int(args, "max_bytes", DEFAULT_MAX_BYTES, 256, CEILING_MAX_BYTES)
    name = _text(args, "job")
    mode = _text(args, "mode", default="grep" if args.get("pattern") else "markers")
    if mode not in LOG_MODES:
        raise Refusal("input", field="mode", reason="one of markers, grep, range")
    if args.get("pattern") and mode != "grep":
        raise Refusal("input", field="pattern",
                      reason='mode %s reads no pattern; give mode: "grep" with it' % mode)
    width = _int(args, "width", 200, 80, 400)
    item = bench.landings.get(repo, branch)
    head = item.state.get("head") if item else None
    run_id = args.get("run_id")
    try:
        client = forge.client(repo)
        jobs = []
        runs = client.pipelines(branch)
        if run_id is None:
            runs = pipelines_of_head(runs, head)
        else:
            known = [p.get("id") for p in runs]
            runs = [p for p in runs if str(p.get("id")) == str(run_id)]
            if not runs:
                raise Refusal("run", repo=repo.name, branch=branch, run_id=run_id, runs=known,
                              reason="no run with this id is among the branch's newest runs")
        for run in runs:
            jobs.extend((run, job) for job in client.steps(run["id"]))
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=str(exc))
    answer = {"repo": repo.name, "branch": branch}
    if not name:
        answer["jobs"] = []
        for run, job in jobs:
            count = None
            if job.get("result") in ("failed", "error", "failure") and _clock() < ends:
                try:
                    count = len(job_lines(bench, repo, client, run["id"], job["id"]))
                except Refusal:
                    pass
            answer["jobs"].append({"job": job.get("name"), "workflow": run.get("kind"),
                                   "result": job.get("result"), "lines": count})
        return answer
    found = [(run, job) for run, job in jobs if job.get("name") == name]
    if not found:
        raise Refusal("job", job=name, jobs=[job.get("name") for _, job in jobs])
    run, job = found[0]
    lines = job_lines(bench, repo, client, run["id"], job["id"])
    answer.update({"job": name, "workflow": run.get("kind"), "mode": mode, "total": len(lines)})

    def row(index):
        return {"line": index + 1, "text": cut_line(lines[index], width)}

    if mode == "range":
        offset = _int(args, "offset", 1, 1, max(1, len(lines)))
        limit = _int(args, "limit", 60, 1, 200)
        rows = [row(i) for i in range(offset - 1, min(len(lines), offset - 1 + limit))]
        answer.update({"offset": offset, "eof": offset - 1 + limit >= len(lines)})
        key = "lines"
    else:
        pattern = LOG_MARKERS
        if mode == "grep":
            text = _text(args, "pattern", required=True)
            try:
                pattern = re.compile(text)
            except re.error as exc:
                raise Refusal("input", field="pattern", reason=str(exc))
        limit = _int(args, "limit", 20, 1, 100)
        context = _int(args, "context", 2, 0, 10)
        hits = [i for i, line in enumerate(lines) if pattern.search(line)]
        shown = set()
        for i in hits[:limit]:
            before = context
            if mode == "markers" and DRIVE_MARK.search(lines[i]):
                before = max(context, LOG_BEFORE_MARK)
            shown.update(range(max(0, i - before), min(len(lines), i + context + 1)))
        rows = []
        for i in sorted(shown):
            rows.append(row(i))
            if i in hits[:limit]:
                rows[-1]["hit"] = True
        answer.update({"count": len(hits), "truncated": len(hits) > limit})
        key = "matches"
        if mode == "markers" and not hits and job.get("result") in ("failed", "error", "failure"):
            end = len(lines)
            errors = [i for i, line in enumerate(lines) if line.startswith(LOG_ERROR)]
            if errors:
                end = errors[0] + 1
                while end < len(lines) and lines[end].startswith(LOG_ERROR):
                    end += 1
            start = max(0, end - LOG_NO_MARK_LINES)
            rows = [row(i) for i in range(start, end)]
            answer.update({"offset": start + 1, "eof": end >= len(lines), "note": LOG_NO_MARK_NOTE})
            key = "lines"
    answer[key], answer["dropped"] = cap_items(
        rows, max_bytes, lambda item: len(item["text"].encode("utf-8", "replace")) + 32)
    return answer


def cap_answer(answer, max_bytes):
    """Trims the longest texts of an answer until it fits."""
    def size():
        return len(json.dumps(answer))
    if size() <= max_bytes:
        return answer
    for key in ("comments", "statuses", "pipelines"):
        while answer.get(key) and size() > max_bytes:
            answer[key] = answer[key][:-1]
    for finding in answer.get("findings", []):
        if size() <= max_bytes:
            break
        finding["message"] = landing_module.tail(finding.get("message", ""), 1024)
    if size() > max_bytes and answer.get("landing"):
        answer["landing"] = {k: v for k, v in answer["landing"].items() if k != "steps"}
    answer["dropped"] = True
    return answer


def discard(bench, args):
    """Puts the worktree back to the branch head, or removes it."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    drop = bool(args.get("drop_branch"))
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        bare = bench.bare_dir(repo.name)
        if drop:
            bench.landings.forget(repo, branch)
            git.run(["worktree", "remove", "--force", worktree], cwd=bare, check=False)
            if os.path.isdir(worktree):
                shutil.rmtree(worktree, ignore_errors=True)
            git.run(["worktree", "prune"], cwd=bare, check=False)
            git.run(["branch", "-D", branch], cwd=bare, check=False)
            meta = bench.meta_read(repo.name)
            meta.pop(branch, None)
            bench.meta_write(repo.name, meta)
            return {"repo": repo.name, "branch": branch, "head": None, "dirty": 0,
                    "dropped": True}
        remote = "refs/remotes/origin/" + branch
        target = remote if git.ref_exists(remote, cwd=worktree) else "HEAD"
        git.run(["merge", "--abort"], cwd=worktree, check=False)
        git.run(["reset", "--hard", target], cwd=worktree)
        git.run(["clean", "-fd"], cwd=worktree)
        clear_written(worktree)
        return {"repo": repo.name, "branch": branch, "head": head_of(worktree), "dirty": 0,
                "dropped": False}


def restore(bench, args):
    """Puts one path back as the base branch has it, or removes it when the base has none.

    It is git checkout <base> -- <path>, so a binary file comes back byte
    for byte. The path goes in the ledger of written paths: the next submit
    carries the revert.
    """
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    allow_protected = bool(args.get("allow_protected"))
    allow = _globs(args, "allow")
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.no_landing(repo, branch)
        full, rel = bench.resolve(repo, worktree, _text(args, "path", required=True),
                                  for_write=True, allow_protected=allow_protected, allow=allow)
        if rel == ".":
            raise Refusal("input", field="path", reason="name one path, not the whole worktree",
                          remedy="use discard to put the whole worktree back")
        base = bench.base_of(repo, branch)
        base_head = git.rev_parse(base_ref_of(bench.bare_dir(repo.name), base), cwd=worktree)
        listed = git.out(["ls-tree", "-r", "-z", "--name-only", base_head, "--", rel], cwd=worktree)
        if any(name for name in listed.split("\0")):
            git.run(["checkout", base_head, "--", rel], cwd=worktree)
            operation = "restore"
        else:
            tracked = git.out(["ls-files", "-z", "--", rel], cwd=worktree)
            if not os.path.lexists(full) and not tracked:
                raise Refusal("not_found", path=rel, base=base,
                              reason="the path is neither on the base nor in the worktree")
            git.run(["rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", rel],
                    cwd=worktree, check=False)
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full, ignore_errors=True)
            elif os.path.lexists(full):
                os.remove(full)
            operation = "remove"
        note_written(worktree, [rel])
        answer = {"repo": repo.name, "branch": branch, "path": rel, "base": base,
                  "operation": operation, "dirty": len(status_paths(worktree))}
        if os.path.isfile(full):
            answer["hash"] = git.line(["hash-object", "--", full], cwd=worktree)
        return answer


MERGE_METHODS = ("merge", "squash", "rebase")


def merge(bench, args):
    """Merges one pull request when its required checks are green on its head."""
    repo = bench.repo(args.get("repo"))
    number = args.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise Refusal("input", field="number", reason="the pull request number is necessary")
    head_sha = _text(args, "head_sha", required=True)
    required = args.get("required_checks")
    if not isinstance(required, list) or not all(
            isinstance(name, str) and name for name in required):
        raise Refusal("input", field="required_checks",
                      reason="a list of check names is necessary")
    if not required:
        raise Refusal("no_required_checks",
                      reason="the rig never merges a change nothing has tested")
    advisory = args.get("advisory_checks")
    if advisory is None:
        advisory = []
    if not isinstance(advisory, list) or not all(
            isinstance(name, str) and name for name in advisory):
        raise Refusal("input", field="advisory_checks",
                      reason="a list of check names is necessary")
    method = _text(args, "method", default="merge")
    if method not in MERGE_METHODS:
        raise Refusal("input", field="method", reason="use merge, squash or rebase")
    try:
        # A pull request against a parent work branch would land there, not
        # on land.target: merge_when_green refuses it, naming the parent.
        target = repo.land.target if repo.land else repo.default_branch
        answer = forge.client(repo).merge_when_green(number, head_sha, required, method,
                                                     advisory, target=target)
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    if answer.get("refused"):
        raise Refusal(answer.pop("refused"), **answer)
    return dict(answer, repo=repo.name, number=number)


def update_branch(bench, args):
    """Merges the base into one pull request's branch, so it is up to date."""
    repo = bench.repo(args.get("repo"))
    number = args.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise Refusal("input", field="number", reason="the pull request number is necessary")
    head_sha = _text(args, "head_sha", required=True)
    try:
        answer = forge.client(repo).update_branch(number, head_sha)
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    if answer.get("refused"):
        raise Refusal(answer.pop("refused"), **answer)
    return dict(answer, repo=repo.name, number=number)


# The prefix of the work branches the bench opens; close_pull_request deletes no other.
BENCH_BRANCH_PREFIX = "bench/"


def close_pull_request(bench, args):
    """Closes one pull request without merging it."""
    repo = bench.repo(args.get("repo"))
    number = args.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise Refusal("input", field="number", reason="the pull request number is necessary")
    head_sha = _text(args, "head_sha")
    comment = _text(args, "comment")
    delete_branch = args.get("delete_branch")
    if delete_branch is None:
        delete_branch = False
    if not isinstance(delete_branch, bool):
        raise Refusal("input", field="delete_branch", reason="true or false is necessary")
    _text(args, "why")  # Optional: a gate in front of the rig may hold the why itself.
    protected = {repo.default_branch}
    if repo.land:
        protected.add(repo.land.target)
    try:
        answer = forge.client(repo).close_pull_request(
            number, head_sha, comment, delete_branch, BENCH_BRANCH_PREFIX, protected)
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    if answer.get("refused"):
        raise Refusal(answer.pop("refused"), **answer)
    return dict(answer, repo=repo.name, number=number)


SHA_CHARS = re.compile(r"^[0-9a-f]{7,40}$")


def _named_commit(bare, args, key):
    """Gives the full name of one commit the call names, fetching it by name when the
    clone lacks it, or refuses."""
    sha = _text(args, key, required=True)
    if not SHA_CHARS.match(sha):
        raise Refusal("input", field=key, reason="a commit's hex name is necessary")
    if not git.ref_exists(sha, cwd=bare):
        git.run(["fetch", "origin", sha], cwd=bare, timeout=600, check=False)
    if not git.ref_exists(sha, cwd=bare):
        raise Refusal("unknown_commit", field=key, commit=sha,
                      reason="the commit is not in the clone, and the remote did not give it")
    return git.rev_parse(sha + "^{commit}", cwd=bare)


def _own_patch_id(bare, base, head):
    """Gives the stable patch-id of `git diff base...head`: what head adds over its
    merge-base with base. None when it adds nothing."""
    diff = git.out(["diff", "--no-color", "--no-ext-diff", base + "..." + head], cwd=bare)
    if not diff.strip():
        return None
    fields = git.run(["patch-id", "--stable"], cwd=bare, stdin=diff)[1].split()
    return fields[0] if fields else None


def compare_heads(bench, args):
    """Tells if a moved head is the approved head merged with its base's head, now or an
    earlier one, carrying the same own diff, so a yes given to the approved head may carry
    over to it."""
    repo = bench.repo(args.get("repo"))
    base = _text(args, "base", default=repo.default_branch)
    if not BRANCH_CHARS.match(base) or ".." in base:
        raise Refusal("input", field="base", reason="Use only A-Z a-z 0-9 . _ / -")
    with bench.lock(repo.name):
        bare = bench.fetch(repo)
        remote = "refs/remotes/origin/" + base
        if not git.ref_exists(remote, cwd=bare):
            raise Refusal("no_base", repo=repo.name, base=base,
                          reason="the base branch is not on the remote")
        base_head = git.rev_parse(remote, cwd=bare)
        approved = _named_commit(bare, args, "approved")
        head = _named_commit(bare, args, "head")
        parents = git.line(["rev-list", "--parents", "-n", "1", head], cwd=bare).split()[1:]
        base_parent = None
        if len(parents) == 2 and parents[0] == approved:
            code = git.run(["merge-base", "--is-ancestor", parents[1], base_head], cwd=bare, check=False)[0]
            if code == 0:
                base_parent = parents[1]
        judge = base_parent or base_head
        approved_patch_id = _own_patch_id(bare, judge, approved)
        head_patch_id = _own_patch_id(bare, judge, head)
    merged_with_base = base_parent is not None
    same_own_diff = approved_patch_id == head_patch_id
    return {"repo": repo.name, "base": base, "base_head": base_head, "approved": approved,
            "head": head, "parents": parents, "merged_with_base": merged_with_base,
            "base_parent": base_parent,
            "approved_patch_id": approved_patch_id, "head_patch_id": head_patch_id,
            "same_own_diff": same_own_diff, "carries": merged_with_base and same_own_diff}


def _rerun_failed(client, repo, branch, head, run_id):
    """Asks the forge to start one run's failed jobs again. A 403 is the token's."""
    try:
        client.rerun_failed_jobs(run_id)
    except forge.ForgeError as exc:
        if exc.status != 403:
            raise
        raise Refusal("token_lacks_actions_write", repo=repo.name, branch=branch,
                      head=head, run_id=run_id,
                      reason="GitHub refused the re-run: the rig's token needs "
                             "Actions: read and write (docs/credential.md)")


def rerun_one(bench, repo, branch, head, run_id):
    """Starts the failed jobs of one finished run on the branch's pushed head again,
    one time per run. A red test step counts too: a test can fail in a path the
    change does not touch."""
    if run_id in ((bench.meta_read(repo.name).get(branch) or {}).get("rerun_runs") or []):
        raise Refusal("already_rerun", repo=repo.name, branch=branch, head=head, run_id=run_id,
                      reason="this run was started again once already: a second failure is "
                             "real, so read log, fix it and submit")
    try:
        client = forge.client(repo)
        found = [p for p in client.pipelines(branch)
                 if str(p.get("id")) == run_id and p.get("commit") == head]
        if not found:
            raise Refusal("not_own_head", repo=repo.name, branch=branch, head=head, run_id=run_id,
                          reason="no run with this id is on the branch's pushed head: a seat "
                                 "re-runs the CI of its own change only")
        run = found[0]
        if run.get("state") != "completed":
            raise Refusal("not_finished", repo=repo.name, branch=branch, head=head, run_id=run_id,
                          url=run.get("url"), reason="the run has not ended: wait for it")
        jobs = [s.get("name") for s in client.steps(run["id"])
                if s.get("interrupted") or s.get("result") in ("failure", "cancelled", "timed_out")]
        if not jobs:
            raise Refusal("nothing_failed", repo=repo.name, branch=branch, head=head,
                          run_id=run_id, url=run.get("url"), reason="the run has no failed job")
        _rerun_failed(client, repo, branch, head, run["id"])
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    with bench.lock(repo.name):
        meta = bench.meta_read(repo.name)
        meta.setdefault(branch, {}).setdefault("rerun_runs", []).append(run_id)
        bench.meta_write(repo.name, meta)
    stopped = [{"id": run["id"], "kind": run.get("kind"), "url": run.get("url"), "jobs": jobs}]
    return {"repo": repo.name, "branch": branch, "head": head,
            "run_id": run["id"], "runs": stopped}


def rerun(bench, args):
    """Starts the interrupted CI of the branch's pushed head again, one time per head.
    With run_id it starts that run's failed jobs again, one time per run."""
    repo = bench.repo(args.get("repo"))
    branch = check_branch(_text(args, "branch", required=True))
    run_id = args.get("run_id")
    remote = "refs/remotes/origin/" + branch
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        bench.fetch(repo)
        if not git.ref_exists(remote, cwd=worktree):
            raise Refusal("not_pushed", repo=repo.name, branch=branch,
                          reason="the branch is not on the remote: submit pushes it")
        head = git.rev_parse(remote, cwd=worktree)
    if run_id is not None:
        return rerun_one(bench, repo, branch, head, str(run_id))
    if (bench.meta_read(repo.name).get(branch) or {}).get("rerun_head") == head:
        raise Refusal("already_rerun", repo=repo.name, branch=branch, head=head,
                      reason="the CI of this head was started again once already")
    try:
        client = forge.client(repo)
        runs = pipelines_of_head([p for p in client.pipelines(branch)
                                  if p.get("commit") == head], head)
        stopped = []
        for run in runs:
            if run.get("state") != "completed":
                continue
            steps = client.steps(run["id"])
            mark_fetch_failures(client, run["id"], steps)
            red = [s.get("name") for s in steps
                   if s.get("result") == "failure" and not s.get("interrupted")]
            if red:
                raise Refusal("red", repo=repo.name, branch=branch, head=head, jobs=red,
                              url=run.get("url"),
                              reason="the run has a red test step: read feedback, fix it and submit")
            jobs = [s.get("name") for s in steps if s.get("interrupted")]
            if jobs:
                stopped.append({"id": run["id"], "kind": run.get("kind"),
                                "url": run.get("url"), "jobs": jobs})
        if not stopped:
            raise Refusal("nothing_interrupted", repo=repo.name, branch=branch, head=head,
                          reason="no finished run on the head has a cancelled, timed out, "
                                 "stopped-in-setup or dependency-fetch-dead job")
        for run in stopped:
            _rerun_failed(client, repo, branch, head, run["id"])
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    with bench.lock(repo.name):
        meta = bench.meta_read(repo.name)
        entry = meta.setdefault(branch, {})
        entry["rerun_head"] = head
        entry.setdefault("rerun_runs", []).extend(str(run["id"]) for run in stopped)
        bench.meta_write(repo.name, meta)
    return {"repo": repo.name, "branch": branch, "head": head,
            "run_id": stopped[0]["id"], "runs": stopped}


def _secret_forge(repo):
    """Gives the GitHub client of a repository: Actions secrets are GitHub's.
    The secret tools use their own token, and refuse when it is not set."""
    client = forge.client(repo)
    if client.provider != "github":
        raise Refusal("not_github", repo=repo.name,
                      reason="Actions secrets are GitHub's; this repository's forge is %s"
                             % client.provider)
    try:
        client.secrets_credential()
    except forge.NoSecretsToken:
        raise Refusal("no_secrets_token", repo=repo.name,
                      reason="secret_set and secret_list use their own token: "
                             "set BENCH_SECRETS_TOKEN (docs/credential.md)")
    return client


def secret_set(bench, args):
    """Writes one Actions secret of an enrolled repository. The value is never
    answered, logged, or put in a refusal."""
    repo = bench.repo(args.get("repo"))
    name = _text(args, "name", required=True)
    if not SECRET_NAME.match(name) or name.upper().startswith("GITHUB_"):
        raise Refusal("input", field="name",
                      reason="a secret name is letters, digits and _, opening with neither "
                             "a digit nor GITHUB_")
    value = _text(args, "value", required=True)
    _text(args, "why")  # Optional: a gate in front of the rig may hold the why itself.
    try:
        updated_at = _secret_forge(repo).set_secret(name, value)
    except Refusal:
        raise
    except forge.ForgeError as exc:
        raise Refusal("forge", repo=repo.name, secret=name,
                      reason=git.scrub(str(exc)).replace(value, "[secret]"))
    except Exception as exc:  # Its message may carry the value: name its type only.
        raise Refusal("error", repo=repo.name, secret=name,
                      reason="the secret was not written: %s" % type(exc).__name__)
    return {"repo": repo.name, "name": name, "updated_at": updated_at}


def secret_list(bench, args):
    """Gives the names of a repository's Actions secrets and when each was set."""
    repo = bench.repo(args.get("repo"))
    try:
        return {"repo": repo.name, "secrets": _secret_forge(repo).secrets()}
    except forge.ForgeError as exc:
        raise Refusal("forge", repo=repo.name, reason=git.scrub(str(exc)))


def _account():
    """Gives the GitHub account fork and create_repo make repositories in. It uses its own
    token, and refuses when it is not set."""
    try:
        return forge.Account()
    except forge.NoRepoToken:
        raise Refusal("no_repo_token",
                      reason="fork and create_repo use their own token: send it in the "
                             "X-Bench-Repo-Token header, or set BENCH_REPO_TOKEN, to %s "
                             "(docs/credential.md)" % forge.REPO_CREATE_NEEDS)


def _github_name(value, field):
    if not GITHUB_NAME.match(value):
        raise Refusal("input", field=field,
                      reason="a GitHub repository name is letters, digits, ., _ and -, "
                             "opening with no .")
    return value


def _flag(args, key, default):
    value = args.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise Refusal("input", field=key, reason="true or false is necessary")
    return value


def _made(found, existed):
    return {"full_name": found.get("full_name"), "url": found.get("html_url"),
            "private": found.get("private"), "existed": existed}


def fork(bench, args):
    """Forks a GitHub repository into the owner's account, waits until the
    fork is there, and answers it. A fork already there is the answer."""
    source = _text(args, "source_repo", required=True)
    source_owner, _, source_name = source.partition("/")
    if not (GITHUB_NAME.match(source_owner) and GITHUB_NAME.match(source_name)):
        raise Refusal("input", field="source_repo", reason="the source is owner/name, as GitHub spells it")
    name = _github_name(_text(args, "name") or source_name, "name")
    all_branches = _flag(args, "all_branches", False)
    _text(args, "why")  # Optional: a gate in front of the rig may hold the why itself.
    account = _account()
    try:
        found = account.repository(name)
        if found is not None:
            parent = (found.get("parent") or {}).get("full_name") or ""
            if parent.lower() != source.lower():
                raise Refusal("name_taken", repo=found.get("full_name"),
                              reason="the repository is there, and it is no fork of %s" % source)
            return _made(found, True)
        made = account.fork(source, name, not all_branches).get("name") or name
        for _ in range(FORK_WAIT_TRIES):
            found = account.repository(made)
            if found is not None:
                return _made(found, False)
            time.sleep(FORK_WAIT_SECONDS)
    except forge.ForgeError as exc:
        lacks = isinstance(exc, forge.TokenLacksRepoCreate)
        raise Refusal("token_lacks_repo_create" if lacks else "forge", source_repo=source,
                      reason=git.scrub(str(exc)))
    raise Refusal("fork_pending", repo="%s/%s" % (account.owner, made),
                  reason="GitHub took the fork, and it did not show in a minute: call fork again")


def create_repo(bench, args):
    """Makes an empty repository in the owner's account, with an initial commit
    on main, and answers it. A repository of the name already there is the
    answer, and nothing changes; a fork or an archived one is no such repository."""
    name = _github_name(_text(args, "name", required=True), "name")
    private = _flag(args, "private", True)
    description = _text(args, "description")
    _text(args, "why")  # Optional: a gate in front of the rig may hold the why itself.
    account = _account()
    try:
        found = account.repository(name)
        if found is not None:
            if found.get("fork") or found.get("parent") or found.get("archived"):
                raise Refusal("name_taken", repo=found.get("full_name"),
                              reason="the repository is there, and it is a fork or archived: "
                                     "it is not the rig's to reuse")
            return _made(found, True)
        return _made(account.create(name, private, description), False)
    except forge.ForgeError as exc:
        if exc.status == 422:
            raise Refusal("name_taken", repo="%s/%s" % (account.owner, name),
                          reason="GitHub holds the name: %s" % git.scrub(str(exc)))
        lacks = isinstance(exc, forge.TokenLacksRepoCreate)
        raise Refusal("token_lacks_repo_create" if lacks else "forge", repo="%s/%s" % (account.owner, name),
                      reason=git.scrub(str(exc)))


def dispatch(bench, args):
    """Starts one workflow_dispatch workflow of a repository on a ref. Answers
    the run that dispatch started, or run_id null when no run showed within
    about ten seconds."""
    repo = bench.repo(args.get("repo"))
    workflow = _text(args, "workflow", required=True)
    if not WORKFLOW_NAME.match(workflow):
        raise Refusal("input", field="workflow",
                      reason="a workflow is its file name under .github/workflows, or its id")
    ref = check_branch(_text(args, "ref", default=repo.default_branch))
    inputs = args.get("inputs")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise Refusal("input", field="inputs", reason="the inputs are an object: name to value")
    _text(args, "why")  # Optional: a gate in front of the rig may hold the why itself.
    try:
        client = forge.client(repo)
        before = {run["id"] for run in client.workflow_runs(workflow, ref)}
        dispatched_at = _utc_stamp(time.time() - TEST_SKEW_SECONDS)
        try:
            client.dispatch_workflow(workflow, ref, inputs)
        except forge.ForgeError as exc:
            if exc.status != 403:
                raise
            raise Refusal("token_lacks_actions_write", repo=repo.name, workflow=workflow, ref=ref,
                          reason="GitHub refused the dispatch: the rig's token needs "
                                 "Actions: read and write (docs/credential.md)")
        answer = {"repo": repo.name, "workflow": workflow, "ref": ref, "run_id": None,
                  "run_url": None, "dispatched_at": dispatched_at}
        for attempt in range(DISPATCH_FIND_TRIES):
            runs = [run for run in client.workflow_runs(workflow, ref)
                    if run["id"] not in before]
            if runs:
                answer.update(run_id=runs[0]["id"], run_url=runs[0].get("url"))
                return answer
            if attempt + 1 < DISPATCH_FIND_TRIES:
                _sleep(DISPATCH_FIND_SECONDS)
        return answer
    except forge.ForgeError as exc:
        raise Refusal("forge", repo=repo.name, workflow=workflow, reason=git.scrub(str(exc)))


def run_status(bench, args):
    """Gives one workflow run's status, its conclusion and the failed steps of
    each failed job."""
    repo = bench.repo(args.get("repo"))
    run_id = args.get("run_id")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
        raise Refusal("input", field="run_id", reason="a run id is a whole number above zero")
    try:
        client = forge.client(repo)
        run = client.pipeline(run_id)
        failed = [{"job": step.get("name"), "steps": step.get("failed_steps") or []}
                  for step in client.steps(run_id) if step.get("result") == "failure"]
    except forge.ForgeError as exc:
        raise Refusal("forge", repo=repo.name, run_id=run_id, reason=git.scrub(str(exc)))
    return {"repo": repo.name, "run_id": run_id, "run_url": run.get("url"),
            "workflow": run.get("kind"), "ref": run.get("branch"),
            "status": run.get("state"), "conclusion": run.get("result") or None,
            "failed_steps": failed}


def test(bench, args):
    """Dispatches one test selection of a branch on the repository's own CI and
    answers at once with the run it started; test_result reads that run."""
    repo = bench.repo(args.get("repo"))
    spec = _test_spec(repo)
    try:
        return _dispatch_test(bench, repo, spec, forge.client(repo), args)
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))


def _test_spec(repo):
    """Gives the repository's test block, or refuses no_test_workflow."""
    if not repo.test:
        raise Refusal("no_test_workflow", repo=repo.name,
                      reason="bench.json gives this repository no test block {workflow, input}")
    return repo.test


def _test_inputs(spec, args):
    """Gives the dispatch inputs: select under the block's input, or the order
    list joined with spaces under its order_input. Refuses input when both or
    neither are given, or when one selection does not have the repo's shape."""
    order = args.get("order")
    if order is None:
        select = _text(args, "select", required=True)
        _check_selection(spec, "select", select)
        return {spec["input"]: select}
    if args.get("select") is not None:
        raise Refusal("input", field="order",
                      reason="give select or order, not both")
    if (not isinstance(order, list) or not order
            or not all(isinstance(name, str) and name.strip() for name in order)):
        raise Refusal("input", field="order",
                      reason="order must be a non-empty list of test namespaces")
    order = [name.strip() for name in order]
    for name in order:
        _check_selection(spec, "order", name)
    return {spec.get("order_input") or "order": " ".join(order)}


def _check_selection(spec, field, select):
    """Refuses input unless select has the shape of this repository's tests."""
    pattern = spec.get("select_pattern")
    if pattern is not None:
        if not re.fullmatch(pattern, select):
            raise Refusal("input", field=field, select=select, select_pattern=pattern,
                          reason="%s must match this repository's select_pattern %s"
                                 % (field, pattern))
    elif not TEST_SELECT.match(select):
        # a job or make target is not a namespace: the workflow would run no suite
        raise Refusal("input", field=field, select=select,
                      reason="%s must be a test namespace (dotted, ending in -test) "
                             "or namespace/test-name, such as factory10.merge-line-test "
                             "or factory10.merge-line-test/merges-a-line" % field)


def _dispatch_test(bench, repo, spec, client, args):
    """Pushes the worktree to the scratch ref and dispatches the test workflow
    on it: a dirty worktree rides a scratch commit on the head, and the work
    branch never moves. Answers pending with the run that dispatch started, or
    with run_id null when no run showed within about fifteen seconds."""
    branch = check_branch(_text(args, "branch", required=True))
    inputs = _test_inputs(spec, args)
    scratch = TEST_PREFIX + branch
    runs = client.workflow_runs(spec["workflow"], scratch)
    before = {run["id"] for run in runs}
    running = [run for run in runs if run.get("state") != "completed"]
    # a run the forge made past the ceiling no longer holds the branch; one
    # with no created time is taken as young
    young = [run for run in running
             if (_age(_stamp_seconds(run.get("created"))) or 0) <= TEST_RUN_CEILING]
    stale = [run for run in running if run not in young]
    superseded = []
    with bench.lock(repo.name):
        worktree = bench.worktree(repo, branch)
        head = head_of(worktree)
        # a new push to the scratch ref would cancel the run still on it
        if young and _scratch_exists(worktree, scratch):
            raise Refusal("test_running", repo=repo.name, branch=branch,
                          run_id=young[0]["id"], run_url=young[0].get("url"),
                          elapsed_s=_age(_stamp_seconds(young[0].get("created"))),
                          reason="a test run of this branch is not done: "
                                 "read it with test_result, then test again",
                          remedy="a run past %d s no longer blocks: test again then"
                                 % TEST_RUN_CEILING)
        for run in stale:
            try:
                client.cancel_run(run["id"])
            except forge.ForgeError:
                pass
            superseded.append(run["id"])
        head, paths = _scratch_commit(worktree, head)
        # the scratch ref, never the pull request's branch
        code, out, err = git.run(["push", "--force", "origin",
                                  (head or "HEAD") + ":refs/heads/" + scratch],
                                 cwd=worktree, timeout=600, check=False)
        if code != 0:
            # no run on the branch head stands in for the worktree the push did not carry
            raise Refusal("scratch_push", repo=repo.name, branch=branch, scratch=scratch,
                          head=head, dirty_included=bool(paths), paths=paths,
                          detail=(err.strip() or out.strip())[-400:],
                          reason="the push of the scratch branch was refused, so nothing "
                                 "was tested: no run was dispatched")
        meta = bench.meta_read(repo.name)
        entry = meta.setdefault(branch, {})
        entry["test_head"] = head
        if paths:
            entry["dirty_heads"] = (entry.get("dirty_heads") or [])[-9:] + [head]
        bench.meta_write(repo.name, meta)
    dispatched_at = _utc_stamp(time.time() - TEST_SKEW_SECONDS)
    client.dispatch_workflow(spec["workflow"], scratch, inputs)
    answer = {"repo": repo.name, "branch": branch, "head": head, "conclusion": "pending",
              "run_id": None, "run_url": None, "dispatched_at": dispatched_at,
              "dirty_included": bool(paths), "paths": paths}
    if superseded:
        answer["superseded"] = superseded
    for attempt in range(TEST_FIND_TRIES):
        runs = [run for run in client.workflow_runs(spec["workflow"], scratch)
                if run["id"] not in before and run.get("commit") == head]
        if runs:
            answer.update(run_id=runs[0]["id"], run_url=runs[0].get("url"))
            return answer
        if attempt + 1 < TEST_FIND_TRIES:
            _sleep(TEST_FIND_SECONDS)
    return answer


def test_result(bench, args):
    """Reads one test run for up to wait_seconds and answers its result. It never
    dispatches, so asking again for the same run is always safe."""
    repo = bench.repo(args.get("repo"))
    spec = _test_spec(repo)
    default = max(0, min(settings.load().test_wait, CEILING_TEST_WAIT))
    wait = _int(args, "wait_seconds", default, 0, CEILING_TEST_WAIT)
    pattern = None
    if args.get("pattern") is not None:
        try:
            pattern = re.compile(_text(args, "pattern", required=True))
        except re.error as exc:
            raise Refusal("input", field="pattern", reason=str(exc))
    limit = _int(args, "limit", 40, 1, 100)
    started = _clock()
    deadline = started + wait
    run_id = None
    try:
        client = forge.client(repo)
        # a lookup that hangs ends inside the wait, not after forge.TIMEOUT
        with forge.within(max(wait, TEST_LOOKUP_FLOOR)):
            if args.get("run_id") is not None:
                run_id = _int(args, "run_id", 0, 1, 2 ** 63)
            else:
                run_id = _find_test_run(bench, repo, spec, client, args, deadline)
                if run_id is None:
                    since = _stamp_seconds(args.get("dispatched_at"))
                    return {"repo": repo.name, "conclusion": "pending", "run_id": None,
                            "run_url": None, "elapsed_s": _age(since)}
            run = _wait_for_run(client, run_id, max(0, deadline - _clock()))
        answer = {"repo": repo.name, "run_id": run["id"], "run_url": run.get("url"),
                  "branch": run.get("branch"), "head": run.get("commit"),
                  "dirty_included": _dirty_included(bench, repo, run.get("branch"),
                                                    run.get("commit"))}
        start = _stamp_seconds(run.get("created"))
        if run.get("state") != "completed":
            elapsed = _age(start)
            answer.update(conclusion="pending", status=run.get("state") or "unknown",
                          elapsed_s=elapsed)
            # the jobs read has what is left of the call, and a second at least
            with forge.within(max(1, started + CEILING_TEST_WAIT - _clock())):
                answer.update(_run_going(client, run["id"]))
            if elapsed is not None and elapsed > TEST_RUN_CEILING:
                raise Refusal("test_overdue", ceiling_s=TEST_RUN_CEILING,
                              reason="the run is %s %d s after the forge made it, past the "
                                     "ceiling of %d s" % (answer["status"], elapsed,
                                                          TEST_RUN_CEILING),
                              remedy="stop asking: submit, and say in the sentence that the "
                                     "test run did not end, with its run_url; the pull "
                                     "request's checks run the tests", **answer)
            return answer
        end = _stamp_seconds(run.get("completed"))
        answer["conclusion"] = run.get("result") or "unknown"
        answer["duration_s"] = None if None in (start, end) else max(0, end - start)
        missing, facts = [], {}
        # the log reads have what is left of the call: with no window each may take
        # forge.TIMEOUT, and the gate gives up on the call long before that
        with forge.within(max(TEST_LOOKUP_FLOOR, started + CEILING_TEST_WAIT - _clock())):
            if answer["conclusion"] not in ("success", "cancelled", "skipped", "neutral"):
                answer["failures"] = _failures(bench, repo, client, run["id"])
            answer["tests"] = _run_counts(bench, repo, client, run["id"], missing, facts)
            if pattern is not None:
                answer.update(_run_matches(bench, repo, client, run["id"], pattern, limit))
        if answer["tests"] is None:
            answer["tests_missing"] = missing[0] if missing else NO_RAN_LINE
            # every log was read and none holds the line: no test ran, whatever the
            # conclusion says; a log that was not read, or a test job's log that
            # holds no count, leaves it unknown
            answer["tests_ran"] = None if facts.get("unread") or facts.get("uncounted") else False
        else:
            answer["tests_ran"] = answer["tests"]["ran"] > 0
        if facts.get("skipped"):
            answer["jobs_skipped"] = facts["skipped"]
    except forge.NoAnswer as exc:
        # the forge was not reached, so this says nothing about the run
        return {"repo": repo.name, "conclusion": "pending", "run_id": run_id, "run_url": None,
                "elapsed_s": None,
                "note": "%s; the run's result is not read yet: call test_result again"
                        % git.scrub(str(exc))}
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    answer["scratch_deleted"] = _drop_scratch(bench, repo, run.get("branch"), run.get("commit"))
    return answer


def _run_matches(bench, repo, client, run_id, pattern, limit):
    """Gives the lines of a run's job logs that pattern matches, green jobs and
    red: {matches: [{job, line, text}], count, truncated, dropped}. A job the
    forge gives no log for has no lines."""
    rows = []
    for job in client.steps(run_id):
        try:
            lines = job_lines(bench, repo, client, run_id, job["id"])
        except Refusal:
            continue
        rows.extend({"job": job.get("name"), "line": i + 1, "text": cut_line(line, 200)}
                    for i, line in enumerate(lines) if pattern.search(line))
    matches, dropped = cap_items(
        rows[:limit], DEFAULT_MAX_BYTES,
        lambda item: len(item["text"].encode("utf-8", "replace")) + 48)
    return {"matches": matches, "count": len(rows), "truncated": len(rows) > limit,
            "dropped": dropped}


# The lines a test runner prints at its end: unittest's `Ran 12 tests in 0.5s`
# and `OK (skipped=1)` or `FAILED (failures=1, errors=1)`, clojure.test's
# `Ran 12 tests containing 40 assertions.` and `0 failures, 0 errors.`, and
# unittest -v's `test_x (module.Class.test_x) ... skipped 'the reason'`. kaocha,
# the runner of ckopsa/waymark's test jobs, prints one line that holds its tally:
# `171 tests, 983 assertions, 1 errors, 2 pending, 0 failures.`, with `errors`
# and `pending` only when they are not zero.
_RAN = re.compile(r"\bRan (\d+) tests?\b(?: containing (\d+) assertions?\b)?")
_KAOCHA = re.compile(r"\b(\d+) tests?, (\d+) assertions?,((?: \d+ (?:errors?|pending),)*) (\d+) failures?\b")
_KAOCHA_PART = re.compile(r"(\d+) (errors?|pending)")
_TALLY = re.compile(r"\b(?:OK|FAILED)(?: \(([^)]*)\))?\s*$")
_TALLY_PART = re.compile(r"(?<!expected )\b(failures|errors|skipped)=(\d+)")
_CLOJURE_TALLY = re.compile(r"\b(\d+) failures, (\d+) errors\b")
_SKIPPED = re.compile(r"(?:\(([\w.]+)\))?\s*\.\.\. skipped (.*)$")
SKIPS_SHOWN = 5
NO_RAN_LINE = "no job log holds a `Ran N tests` line"


def _run_counts(bench, repo, client, run_id, missing=None, facts=None):
    """Gives the counts the runner printed in a run's job logs, summed over the
    jobs: {ran, failures, errors, skipped, skips: [{test, reason}]}, the first
    SKIPS_SHOWN skips, and `assertions` when the runner printed them. None when
    no job log holds a `Ran N tests` line or kaocha's `N tests, N assertions`
    line, so no count is never read as zero;
    the list `missing` then gets one sentence that says why. A skipped job ran
    nothing and the forge holds no log for it, so its log is not asked for; the
    dict `facts` gets `skipped`, those jobs' names, `unread`, the count of
    the other jobs whose log was not read, and `uncounted` when there is one,
    the names of the `test*` jobs whose log was read and holds no count."""
    counts = {"ran": 0, "failures": 0, "errors": 0, "skipped": 0}
    skips, found = [], False
    jobs = list(client.steps(run_id))
    idle = [str(job.get("name")) for job in jobs if job.get("result") == "skipped"]
    jobs = [job for job in jobs if job.get("result") != "skipped"]
    read, unread, unanswered = 0, [], False
    quiet = []
    for job in jobs:
        try:
            lines = job_lines(bench, repo, client, run_id, job["id"])
        except Refusal as exc:
            unread.append(cut_line(str(exc.data.get("reason")), 200))
            if "no answer from" in unread[-1]:
                # the forge does not answer now: the next log would wait as long
                unanswered = True
                break
            continue
        read += 1
        tally_next, before = False, counts["ran"] if found else None
        for line in lines:
            kaocha = _KAOCHA.search(line)
            if kaocha:
                counts["ran"] += int(kaocha.group(1))
                counts["assertions"] = counts.get("assertions", 0) + int(kaocha.group(2))
                counts["failures"] += int(kaocha.group(4))
                for number, name in _KAOCHA_PART.findall(kaocha.group(3)):
                    counts["skipped" if name == "pending" else "errors"] += int(number)
                # the line holds its own tally, so no tally line follows it
                found, tally_next = True, False
                continue
            ran = _RAN.search(line)
            if ran:
                counts["ran"] += int(ran.group(1))
                if ran.group(2):
                    counts["assertions"] = counts.get("assertions", 0) + int(ran.group(2))
                found = tally_next = True
                continue
            skip = _SKIPPED.search(line)
            if skip:
                skips.append({"test": skip.group(1),
                              "reason": cut_line(skip.group(2).strip().strip("'\""), 200)})
                continue
            if not tally_next:
                continue
            tally, clojure = _TALLY.search(line), _CLOJURE_TALLY.search(line)
            if tally:
                for name, number in _TALLY_PART.findall(tally.group(1) or ""):
                    counts[name] += int(number)
            elif clojure:
                counts["failures"] += int(clojure.group(1))
                counts["errors"] += int(clojure.group(2))
            tally_next = not (tally or clojure)
        name = str(job.get("name"))
        if name.startswith("test") and (counts["ran"] if found else None) == before:
            quiet.append(name)
    if facts is not None:
        facts.update(skipped=idle, unread=len(jobs) - read)
        if quiet:
            facts["uncounted"] = quiet
    if not found:
        if idle and not jobs:
            why = "every job of the run was skipped, so no test ran"
        elif not jobs:
            why = "the run has no job, so it has no log"
        elif not read:
            why = "no job log was read: %s" % unread[0]
        elif unread:
            why = "%s; %d of %d job logs were not read: %s" % (
                NO_RAN_LINE, len(jobs) - read, len(jobs), unread[0])
        elif quiet:
            # a test job ran and its runner's count is in a shape the rig does not read
            why = "%s ran and printed no count" % cut_line(", ".join(quiet), 200)
        else:
            why = NO_RAN_LINE
        if idle:
            why += "; skipped jobs: %s" % cut_line(", ".join(idle), 200)
        if unanswered:
            why += "; the run is done, so call test_result again"
        if missing is not None:
            missing.append(why)
        return None
    counts["skips"] = skips[:SKIPS_SHOWN]
    return counts


def _find_test_run(bench, repo, spec, client, args, deadline):
    """Finds the run a test dispatch started, by its workflow, the scratch ref, the
    head and a created time at or after the dispatch. Gives None past the deadline."""
    branch = check_branch(_text(args, "branch", required=True))
    since = _text(args, "dispatched_at", required=True)
    head = args.get("head") if isinstance(args.get("head"), str) else None
    if not head:
        with bench.lock(repo.name):
            # the head the last test pushed, which a dirty worktree made a scratch commit
            head = ((bench.meta_read(repo.name).get(branch) or {}).get("test_head")
                    or head_of(bench.worktree(repo, branch)))
    while True:
        runs = [run for run in client.workflow_runs(spec["workflow"], TEST_PREFIX + branch)
                if run.get("commit") == head and (run.get("created") or "") >= since]
        if runs:
            # newest first: the earliest run after the dispatch is the one it started
            return runs[-1]["id"]
        left = deadline - _clock()
        if left <= 0:
            return None
        _sleep(min(TEST_POLL_SECONDS, left))


def _scratch_commit(worktree, head):
    """Commits the worktree's uncommitted edits on top of head without moving the
    branch. Gives (commit, paths); a clean worktree gives (head, [])."""
    paths = status_paths(worktree)
    if not paths or not head:
        return head, []
    # The index is put back byte for byte, not reset: a reset drops a merge's
    # MERGE_HEAD and its unmerged entries, and no pull could then conclude it.
    index = os.path.join(worktree, git.line(["rev-parse", "--git-path", "index"], cwd=worktree))
    saved = index + ".bench-scratch"
    shutil.copyfile(index, saved)
    try:
        git.run(["add", "-A"], cwd=worktree)
        tree = git.line(["write-tree"], cwd=worktree)
    finally:
        # the edits stay in the worktree, staged or unstaged as they were
        os.replace(saved, index)
    commit = git.line(["commit-tree", tree, "-p", head, "-m",
                       "bench test: the worktree's uncommitted edits"], cwd=worktree)
    return commit, paths


def _dirty_included(bench, repo, scratch, commit):
    """Gives whether a test run's commit carried a worktree's uncommitted edits."""
    if not scratch or not scratch.startswith(TEST_PREFIX) or not commit:
        return False
    with bench.lock(repo.name):
        entry = bench.meta_read(repo.name).get(scratch[len(TEST_PREFIX):]) or {}
    return commit in (entry.get("dirty_heads") or [])


def _scratch_exists(worktree, scratch):
    """Gives whether the scratch ref is still on the remote."""
    code, out, _ = git.run(["ls-remote", "origin", "refs/heads/" + scratch],
                           cwd=worktree, check=False, timeout=120)
    return code == 0 and bool(out.strip())


def _utc_stamp(seconds):
    """Gives epoch seconds as the forge spells a time, 2026-09-28T12:00:00Z."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _stamp_seconds(stamp):
    """Gives a forge time such as 2026-09-28T12:00:00Z as epoch seconds, or None."""
    try:
        return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def _age(since):
    """Gives the whole seconds since epoch seconds since, or None."""
    return None if since is None else max(0, int(time.time() - since))


def _failures(bench, repo, client, run_id):
    """Gives each failing test of a run's red jobs with its assertion lines, in
    TEST_FAILURE_BYTES at most. The rig keeps each log for bench__log to page."""
    failures = []
    used = 0
    for job in client.steps(run_id):
        if job.get("result") not in ("failed", "error", "failure"):
            continue
        text = client.step_log(run_id, job["id"]) or ""
        lines = remember_log(bench, repo, run_id, job["id"], text)
        for failure in _failing_tests(job.get("name"), lines):
            size = sum(len(line) + 1 for line in failure["lines"]) + len(failure["test"] or "")
            if used + size > TEST_FAILURE_BYTES:
                room = TEST_FAILURE_BYTES - used - len(failure["test"] or "")
                failures.append(_cut_failure(failure, room))
                failures.append({"test": None, "job": job.get("name"),
                                 "lines": [(LOG_HINT % job["id"]).strip()]})
                return failures
            failures.append(failure)
            used += size
    return failures


def _cut_failure(failure, room):
    """Gives a failure cut to room bytes: its first lines, a gap \"...\", then its
    ##[error] lines, which stay whatever the room."""
    errors = [line for line in failure["lines"] if line.startswith(LOG_ERROR)]
    room -= sum(len(line) + 1 for line in errors) + 4
    head = []
    for line in failure["lines"]:
        if line.startswith(LOG_ERROR) or len(line) + 1 > room:
            break
        head.append(line)
        room -= len(line) + 1
    gap = ["..."] if len(head) + len(errors) < len(failure["lines"]) else []
    return dict(failure, lines=head + gap + errors)


def _failing_tests(job, lines):
    """Gives each test a job's clean log names as failed, with its lines up to the
    next failure or a blank line, in TEST_FAILURE_LINES lines and TEST_FAILURE_CHARS
    characters at most. A log that names none gives its marked lines,
    or the failed step's lines up to its ##[error], or its last lines, under test null."""
    found = []
    for index, line in enumerate(lines):
        match = FAILED_TEST.search(line)
        if not match:
            continue
        block = [line[:TEST_LINE_CHARS]]
        used = len(block[0])
        for after in lines[index + 1:index + TEST_FAILURE_LINES]:
            if not after.strip() or FAILED_TEST.search(after):
                break
            after = after[:TEST_LINE_CHARS]
            if used + len(after) > TEST_FAILURE_CHARS:
                break
            block.append(after)
            used += len(after)
        found.append({"test": match.group(1) or match.group(2), "job": job, "lines": block})
    if not found:
        chosen = _marked_lines(lines) or _failed_step_lines(lines) or lines[-LOG_AFTER_MARK:]
        found.append({"test": None, "job": job,
                      "lines": [text[:TEST_LINE_CHARS] for text in chosen]})
    return found


def _marked_lines(lines):
    """Gives a log's last LOG_AFTER_MARK marked lines. An Execution error line keeps
    its message: the lines after it up to a blank line or a stack frame, in
    EXECUTION_ERROR_LINES lines at most. A drive's mark keeps the LOG_BEFORE_MARK
    lines above it that are not blank, while the marked lines and these together
    are LOG_AFTER_MARK at most."""
    marked = [index for index, line in enumerate(lines)
              if LOG_MARKERS.search(line) or EXECUTION_ERROR in line][-LOG_AFTER_MARK:]
    room = LOG_AFTER_MARK - len(marked)
    kept = []
    for index in marked:
        if kept and index <= kept[-1]:
            continue
        if DRIVE_MARK.search(lines[index]):
            for before in range(max(0, index - LOG_BEFORE_MARK), index):
                if room > 0 and lines[before].strip() and not (kept and before <= kept[-1]):
                    kept.append(before)
                    room -= 1
        kept.append(index)
        if not lines[index].lstrip().startswith(EXECUTION_ERROR):
            continue
        for after in range(index + 1, min(len(lines), index + EXECUTION_ERROR_LINES)):
            if not lines[after].strip() or lines[after].startswith(("at ", "\tat ")):
                break
            kept.append(after)
    return [lines[index] for index in kept]


def _failed_step_lines(lines):
    """Gives the output of the step a clean job log first marks ##[error], through
    its error lines, in LOG_STEP_LINES at most; [] when no line is so marked."""
    errors = [i for i, line in enumerate(lines) if line.startswith(LOG_ERROR)]
    if not errors:
        return []
    end = errors[0]
    while end + 1 < len(lines) and lines[end + 1].startswith(LOG_ERROR):
        end += 1
    start = 0
    for index in range(errors[0] - 1, -1, -1):
        if lines[index].startswith(LOG_STEP_BOUNDS):
            start = index + 1
            break
    return lines[start:end + 1][-LOG_STEP_LINES:]


def _run_going(client, run_id):
    """Gives what a run that is not done waits on: jobs counts its jobs by status,
    and waiting_on names the job that has run longest, or the first queued one
    when none runs. A jobs read the forge refuses gives nothing: the run's own
    status stands."""
    try:
        jobs = client.steps(run_id)
    except forge.ForgeError:
        return {}
    counts = {}
    for job in jobs:
        state = job.get("state") or "unknown"
        counts[state] = counts.get(state, 0) + 1
    going = sorted((job for job in jobs if job.get("state") != "completed"),
                   key=lambda job: (job.get("state") != "in_progress", job.get("started") or "~"))
    if not going:
        return {"jobs": counts} if counts else {}
    slow = going[0]
    return {"jobs": counts,
            "waiting_on": {"job": slow.get("name"), "status": slow.get("state") or "unknown",
                           "elapsed_s": _age(_stamp_seconds(slow.get("started")))}}


def _wait_for_run(client, run_id, wait):
    """Reads the run until it completes or the wait runs out; gives the last read.
    A read that nothing answers is made again inside the wait; forge.NoAnswer
    goes up only when the wait runs out with no read at all."""
    deadline = _clock() + wait
    run, missed = None, None
    while True:
        try:
            run = client.pipeline(run_id)
        except forge.NoAnswer as exc:
            missed = exc
        left = deadline - _clock()
        if run is not None and run.get("state") == "completed":
            return run
        if left <= 0:
            if run is None:
                raise missed
            return run
        _sleep(min(TEST_POLL_SECONDS, left))


def _failed_jobs(client, run_id, log_bytes):
    """Gives each failed job of a run with its failed step and its log tail."""
    failed = []
    for job in client.steps(run_id):
        if job.get("result") not in ("failed", "error", "failure"):
            continue
        names = job.get("failed_steps") or []
        log = client.step_log(run_id, job["id"]) or ""
        failed.append({"job": job.get("name"), "step": names[0] if names else None,
                       "log_tail": log_tail(log, log_bytes)})
    return failed


def _drop_scratch(bench, repo, scratch, commit):
    """Deletes a scratch ref while it still points at commit. Gives whether it did."""
    if not scratch or not scratch.startswith(TEST_PREFIX) or not commit:
        return False
    try:
        branch = check_branch(scratch[len(TEST_PREFIX):])
        with bench.lock(repo.name):
            worktree = bench.worktree(repo, branch)
            code, _, _ = git.run(["push", "--force-with-lease=refs/heads/%s:%s" % (scratch, commit),
                                  "origin", ":refs/heads/" + scratch],
                                 cwd=worktree, check=False, timeout=120)
    except Refusal:
        return False
    return code == 0


def _repo_name(args):
    """Gives the repository name of an enrollment call, or refuses."""
    name = _text(args, "repo", required=True)
    if not REPO_CHARS.match(name):
        raise Refusal("repo", repo=name, reason="the repository name is not permitted")
    return name


def enroll(bench, args):
    """Puts one repository on the rig, and makes its clone."""
    name = _repo_name(args)
    clone_url = _text(args, "clone_url", required=True)
    default_branch = check_branch(_text(args, "default_branch", default="main"))
    deny = _globs(args, "deny")
    try:
        land = config_module.land_from_dict(name, args.get("land"), default_branch)
    except config_module.ConfigError as exc:
        raise Refusal("input", field="land", reason=str(exc))
    try:
        test = config_module.test_from_dict(name, args.get("test"))
    except config_module.ConfigError as exc:
        raise Refusal("input", field="test", reason=str(exc))
    try:
        check = config_module.check_from_dict(name, args.get("check"))
    except config_module.ConfigError as exc:
        raise Refusal("input", field="check", reason=str(exc))
    try:
        hosted_workflows = config_module.hosted_workflows_from_dict(
            name, args.get("hosted_workflows"))
    except config_module.ConfigError as exc:
        raise Refusal("input", field="hosted_workflows", reason=str(exc))
    try:
        hosted_ok = config_module.hosted_ok_from_dict(name, args.get("hosted_ok"))
    except config_module.ConfigError as exc:
        raise Refusal("input", field="hosted_ok", reason=str(exc))
    entry = config_module.RepoConfig(
        name=name, clone_url=clone_url, default_branch=default_branch,
        deny=deny, land=land, source="file", test=test, check=check,
        hosted_workflows=hosted_workflows, hosted_ok=hosted_ok)
    with bench.lock(name):
        cloned = not bench.bare_exists(name)
        try:
            bare = bench.ensure_bare(entry)
        except git.GitError as exc:
            # The entry stays out of the file. An entry from before stays.
            if cloned:
                shutil.rmtree(bench.bare_dir(name), ignore_errors=True)
            raise Refusal("clone_failed", repo=name,
                          reason=str(exc.stderr).strip()[-600:])
        bench.config.add_repo(entry)
        bench.config.write_repos()
    answer = entry.to_dict()
    answer["bare"] = bare
    answer["cloned"] = cloned
    answer["credential"] = check_credential(bench, entry)
    return answer


def check_credential(bench, repo):
    """Checks the token against what the rig does with the repository's
    forge (docs/credential.md), and keeps the answer on the bench. Only a
    GitHub forge is checked."""
    try:
        client = forge.client(repo)
    except forge.ForgeError as exc:
        found = {"checked": False, "ok": None, "missing": [], "reason": git.scrub(str(exc))}
    else:
        if client.provider == "github":
            found = dict(client.check_credential(repo.default_branch), checked=True)
            found.update(client.check_secrets())
        else:
            found = {"checked": False, "ok": None, "missing": [],
                     "reason": "the rig checks a github credential only"}
    bench.credentials[repo.name] = found
    return found


def repos(bench, args):
    """Gives every repository on the rig, where its entry comes from, and
    the check of its credential."""
    items = []
    for name in bench.config.names():
        entry = bench.config.repos[name]
        item = entry.to_dict()
        item["bare_exists"] = bench.bare_exists(name)
        item["source"] = entry.source
        item["credential"] = bench.credentials.get(name) or check_credential(bench, entry)
        items.append(item)
    return {"repos": items}


def unenroll(bench, args):
    """Takes one repository off the rig. It keeps the clone."""
    name = _repo_name(args)
    with bench.lock(name):
        entry = bench.config.repos.get(name)
        if entry is None:
            raise Refusal("repo", repo=name, reason="the repository is not on the bench",
                          known=bench.config.names())
        if entry.source != "file":
            raise Refusal("config_repo", repo=name,
                          reason="the repository comes from bench.json",
                          remedy="remove it from bench.json, then restart the rig")
        bench.config.drop_repo(name)
        bench.config.write_repos()
    return {"repo": name, "kept": bench.bare_dir(name)}


# ------------------------------------------------------------ merge train

TRAIN_PREFIX = "train/"


def _train_branch(args):
    """Gives the train branch of a call, or refuses a branch that is not train/*."""
    branch = check_branch(_text(args, "branch", required=True))
    if not branch.startswith(TRAIN_PREFIX):
        raise Refusal("not_train", branch=branch, reason="a train branch starts with train/")
    return branch


def _train_base(repo, args):
    base = check_branch(_text(args, "base", default=repo.default_branch))
    if base.startswith(TRAIN_PREFIX):
        raise Refusal("input", field="base", reason="the base is never a train branch")
    return base


def train_build(bench, args):
    """Resets a train branch at the base's head, merges each pull request's head
    into it in order, skips the ones that conflict, and pushes it."""
    repo = bench.repo(args.get("repo"))
    base = _train_base(repo, args)
    branch = _train_branch(args)
    prs = args.get("prs")
    if not isinstance(prs, list) or not prs or not all(
            isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in prs):
        raise Refusal("input", field="prs", reason="a list of pull request numbers is necessary")
    try:
        client = forge.client(repo)
        heads = [(number, client.pull_request(number).get("head")) for number in prs]
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    merged, conflicted = [], []
    with bench.lock(repo.name):
        bare = bench.fetch(repo)
        base_head = git.rev_parse("refs/remotes/origin/" + base, cwd=bare)
        path = bench.wt_dir(repo.name, branch)
        git.run(["worktree", "remove", "--force", path], cwd=bare, check=False)
        shutil.rmtree(path, ignore_errors=True)
        git.run(["worktree", "prune"], cwd=bare)
        git.run(["worktree", "add", "--force", "-B", branch, path, base_head], cwd=bare)
        try:
            for number, sha in heads:
                if sha and not git.ref_exists(sha, cwd=path):
                    # a head from a fork is only under the pull request's ref
                    git.run(["fetch", "origin", "refs/pull/%d/head" % number], cwd=bare,
                            check=False, timeout=600)
                code, _, _ = git.run(["merge", "--no-ff", "--no-edit", "-m",
                                      "Merge pull request #%d into %s" % (number, branch),
                                      sha or "MISSING"], cwd=path, check=False, timeout=600)
                if code == 0:
                    merged.append(number)
                else:
                    git.run(["merge", "--abort"], cwd=path, check=False)
                    git.run(["reset", "--hard", "HEAD"], cwd=path, check=False)
                    conflicted.append(number)
            head = head_of(path)
            # a train branch is the rig's own: it is reset, so the push forces
            git.run(["push", "--force", "origin", "HEAD:refs/heads/" + branch],
                    cwd=path, timeout=600)
        finally:
            git.run(["worktree", "remove", "--force", path], cwd=bare, check=False)
    return {"repo": repo.name, "branch": branch, "base_head": base_head, "head": head,
            "merged": merged, "conflicted": conflicted}


def _train_workflow(repo, args):
    workflow = _text(args, "workflow") or (repo.test or {}).get("workflow")
    if not workflow:
        raise Refusal("no_test_workflow", repo=repo.name,
                      reason="give workflow, or a test block in bench.json")
    return workflow


def train_checks(bench, args):
    """Dispatches the check workflow on a pushed train branch, without narrowing."""
    repo = bench.repo(args.get("repo"))
    branch = _train_branch(args)
    workflow = _train_workflow(repo, args)
    inputs = args.get("input") or {}
    if not isinstance(inputs, dict):
        raise Refusal("input", field="input", reason="an object of workflow inputs is necessary")
    with bench.lock(repo.name):
        bare = bench.fetch(repo)
        remote = "refs/remotes/origin/" + branch
        if not git.ref_exists(remote, cwd=bare):
            raise Refusal("not_pushed", repo=repo.name, branch=branch,
                          reason="the train branch is not on the remote: call train_build")
        head = git.rev_parse(remote, cwd=bare)
    run_id = None
    try:
        client = forge.client(repo)
        before = {run["id"] for run in client.workflow_runs(workflow, branch)}
        client.dispatch_workflow(workflow, branch, inputs)
        for attempt in range(TEST_FIND_TRIES):
            runs = [run for run in client.workflow_runs(workflow, branch)
                    if run["id"] not in before and run.get("commit") == head]
            if runs:
                run_id = runs[-1]["id"]
                break
            if attempt + 1 < TEST_FIND_TRIES:
                _sleep(TEST_FIND_SECONDS)
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    return {"repo": repo.name, "branch": branch, "workflow": workflow, "run_id": run_id,
            "head": head}


def train_status(bench, args):
    """Reads one train check run: pending, success, failure or cancelled."""
    repo = bench.repo(args.get("repo"))
    try:
        client = forge.client(repo)
        if args.get("run_id") is not None:
            run_id = _int(args, "run_id", 0, 1, 2 ** 63)
            run = dict(client.pipeline(run_id))
            if run.get("id") is None:
                run["id"] = run_id
        else:
            branch = _train_branch(args)
            head = _text(args, "head", required=True)
            skip = None
            if args.get("skip_run_id") is not None:
                skip = _int(args, "skip_run_id", 0, 1, 2 ** 63)
            # every event: the train's pull_request run counts as a dispatched one does
            runs = [run for run in client.workflow_runs(_train_workflow(repo, args), branch,
                                                        event=None)
                    if run.get("commit") == head and (skip is None or run.get("id") != skip)]
            if not runs:
                return {"repo": repo.name, "run_id": None, "state": "pending",
                        "head": head, "url": None}
            run = runs[0]
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    state = "pending"
    if run.get("state") == "completed":
        state = run.get("result") if run.get("result") in ("success", "cancelled") else "failure"
    return {"repo": repo.name, "run_id": run.get("id"), "state": state,
            "head": run.get("commit"), "url": run.get("url")}


# the subject train_build gives each merge commit; train_land reads the riders from it
TRAIN_MERGE = re.compile(r"^Merge pull request #(\d+) into ")


def _train_riders(bare, since, head):
    """Names the pull requests train_build merged between since and head."""
    subjects = git.run(["log", "--merges", "--reverse", "--format=%s", since + ".." + head],
                       cwd=bare, check=False)[1]
    return [int(found.group(1)) for found in map(TRAIN_MERGE.match, subjects.splitlines())
            if found]


def _train_pull_request(client, branch, base, riders):
    """Finds the train's one pull request, or opens it: a retry finds the one it
    opened. Answers the pull request and whether this call opened it."""
    pr = client.find_pull_request(branch, base)
    if pr is not None:
        return pr, False
    return client.create_pull_request(
        branch, base, "Merge train: " + (" ".join("#%d" % n for n in riders) or branch),
        "\n".join("- #%d" % n for n in riders) or "A merge train of " + branch + "."), True


def train_open(bench, args):
    """Finds or opens the train's one pull request from its branch into the base,
    with the branch at head, and never merges it."""
    repo = bench.repo(args.get("repo"))
    base = _train_base(repo, args)
    branch = _train_branch(args)
    head = _text(args, "head", required=True)
    with bench.lock(repo.name):
        bare = bench.fetch(repo)
        remote = "refs/remotes/origin/" + branch
        if not git.ref_exists(remote, cwd=bare):
            raise Refusal("not_pushed", repo=repo.name, branch=branch,
                          reason="the train branch is not on the remote: call train_build")
        train = git.rev_parse(remote, cwd=bare)
        if train != head:
            raise Refusal("head_moved", repo=repo.name, branch=branch, head=train,
                          reason="the train branch is not at head")
        riders = _train_riders(bare, "refs/remotes/origin/" + base, head)
    try:
        pr, opened = _train_pull_request(forge.client(repo), branch, base, riders)
    except forge.ForgeError as exc:
        raise Refusal("forge", reason=git.scrub(str(exc)))
    return {"repo": repo.name, "base": base, "branch": branch, "head": head,
            "number": pr.get("number"), "opened": opened}


def train_land(bench, args):
    """Lands the train through one pull request from its branch into the base,
    merged with a merge commit at head, while the base is still where the
    train was built on."""
    repo = bench.repo(args.get("repo"))
    base = _train_base(repo, args)
    branch = _train_branch(args)
    expect = _text(args, "expect_base_head", required=True).strip().lower()
    if len(expect) != 40 or not all(c in "0123456789abcdef" for c in expect):
        raise Refusal("input", field="expect_base_head",
                      reason="a whole sha of 40 hex characters is necessary")
    head = _text(args, "head", required=True)
    with bench.lock(repo.name):
        bare = bench.fetch(repo)
        now = git.rev_parse("refs/remotes/origin/" + base, cwd=bare)
        if now != expect:
            raise Refusal("base_moved", repo=repo.name, base=base, base_head=now,
                          reason="the base is %s, not %s: build the train again" % (now, expect))
        remote = "refs/remotes/origin/" + branch
        train = git.rev_parse(remote, cwd=bare) if git.ref_exists(remote, cwd=bare) else None
        if train != head:
            raise Refusal("head_moved", repo=repo.name, branch=branch, head=train,
                          reason="the train branch is not at head")
        code = git.run(["merge-base", "--is-ancestor", expect, head], cwd=bare, check=False)[0]
        if code != 0:
            raise Refusal("not_fast_forward", repo=repo.name, base=base,
                          reason="the head does not hold the base")
        # the riders, from the merge commits train_build made
        riders = _train_riders(bare, expect, head)
    answer = {"repo": repo.name, "base": base, "branch": branch, "head": head}
    client = None
    try:
        client = forge.client(repo)
        # one pull request per train: a retry finds the one it opened
        pr, _ = _train_pull_request(client, branch, base, riders)
        answer["number"] = pr.get("number")
        # a merge commit, never squash or rebase: every rider stays reachable and merged
        landed = client.land_pull_request(pr.get("number"), head)
    except forge.ForgeError as exc:
        said = git.scrub(str(exc))
        if "base branch was modified" in said.lower():
            with bench.lock(repo.name):
                now = git.rev_parse("refs/remotes/origin/" + base, cwd=bench.fetch(repo))
            raise Refusal("base_moved", repo=repo.name, base=base, base_head=now,
                          number=answer.get("number"), reason=said[:400])
        if "required status check" in said.lower() and answer.get("number"):
            return dict(answer, state="waiting", waits_on="checks",
                        pending=_train_pending(client, head), reason=said[:400])
        raise Refusal("merge_refused", repo=repo.name, base=base,
                      number=answer.get("number"), reason=said[:400])
    if landed.get("state") == "waiting":
        return dict(answer, state="waiting", waits_on=landed.get("waits_on"),
                    pending=_train_pending(client, head), reason=landed.get("reason"))
    return dict(answer, landed=True, sha=landed.get("sha"))


def _train_pending(client, head):
    """Names the checks still pending on head, or none when the forge will not say."""
    try:
        states = client.check_states(head)
    except forge.ForgeError:
        return []
    return sorted(name for name, state in states.items() if state == "pending")


def train_delete(bench, args):
    """Deletes one train/* branch on the remote; refuses any other branch."""
    repo = bench.repo(args.get("repo"))
    branch = _train_branch(args)
    with bench.lock(repo.name):
        bare = bench.ensure_bare(repo)
        code, text, err = git.run(["push", "origin", ":refs/heads/" + branch],
                                  cwd=bare, check=False, timeout=120)
        git.run(["branch", "-D", branch], cwd=bare, check=False)
    if code != 0:
        raise Refusal("delete_refused", repo=repo.name, branch=branch,
                      reason=(err or text).strip()[:400])
    return {"repo": repo.name, "branch": branch, "deleted": True}


# ---------------------------------------------------------------- schemas

_REPO = {"type": "string", "description": "The repository name in bench.json, as the forge spells it: owner/name, or a plain name."}
_BRANCH = {"type": "string", "description": "The work branch. Use only A-Z a-z 0-9 . _ / -"}
_MAX_BYTES = {
    "type": "integer",
    "description": "The cap on the answer in bytes. The default is 16384. The ceiling is 65536.",
}
_ALLOW = {
    "type": "array",
    "items": {"type": "string"},
    "description": "The globs that the call may touch. A path that no glob matches is refused.",
}
_REPO_NAME = {"type": "string",
              "description": "The repository name, as the forge spells it: owner/name, or a plain name."}
_SEAT = {"type": "string", "description": "The seat that makes the call. The rig writes it in its log."}
_SITTING = {"type": "string",
            "description": "The sitting that makes the call. The rig writes it in its log."}

TOOL_SPECS = [
    {
        "name": "prepare",
        "function": prepare,
        "description": (
            "Makes the clone and the worktree for one branch. Fetches first. "
            "Call prepare one time before the other tools. It is safe to call it again. "
            "A clean worktree whose branch has no commits of its own beyond the base is "
            "fast-forwarded to the base (fast_forwarded: true); any other worktree is not "
            "moved: behind and behind_remote give the "
            "commits the worktree lacks, and note names the pull that brings it forward. "
            "When bench.json gives the repository a setup step (npm ci), prepare runs it in "
            "the worktree until it succeeds once, and setup answers {ran, ok, exit_code, "
            "output}; a failed setup is reported, and the next prepare tries it again. "
            "One step runs in a worktree at a time: while it runs, prepare answers setup "
            "{ran: false, ok: null, pending: true, started_at}, call it again for the "
            "result, and submit refuses while setup is pending or failed."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "base": {"type": "string",
                         "description": "The branch to start from. The default is the repository default branch."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "status",
        "function": status,
        "description": (
            "Gives the state of the worktree: the head, the base, the count of changed "
            "paths, the changed paths, and the commits ahead of and behind the base. "
            "During a merge, markers gives each conflicted path with the line ranges "
            "{start, end} of its conflict markers. since_push gives what the worktree "
            "holds since its last push, against origin/<branch>: {merges_of_base, "
            "other_commits, dirty_paths}, the clean merges of the base, every other "
            "commit and the uncommitted paths; null when the branch was never pushed. "
            "It does no fetch. With wait, a "
            "running landing is waited for first, up to that many seconds; the answer "
            "comes as soon as the landing ends."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "wait": {"type": "integer",
                         "description": "The seconds to wait for a running landing to end "
                                        "before answering. The default is 0; the ceiling is "
                                        "25, under the engine's 30 s limit on a call. "
                                        "Follow a landing with wait 25, not with fast calls."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find",
        "function": find,
        "description": (
            "Looks in the worktree. Mode tree gives the files under a path to a depth "
            "with their sizes. Mode glob gives the paths that match a pattern. Mode grep "
            "gives the count of matches for each file first, then the lines. Mode diff "
            "gives the change of the worktree against the base. The symbols tool gives the "
            "definitions. Modes glob and grep require pattern. Mode tree takes a directory: "
            "a file is refused with the way to read it. Every answer has a cap. "
            "With allow, the answer holds only the paths that a glob of the list matches."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "mode": {"type": "string", "enum": ["tree", "glob", "grep", "diff"],
                         "default": "tree",
                         "description": ("The kind of look. The default is tree. "
                                         "With a pattern and no mode, the mode is grep.")},
                "path": {"type": "string", "description": "The path to look in."},
                "depth": {"type": "integer",
                          "description": "The depth for mode tree. The default is 2."},
                "pattern": {"type": "string",
                            "description": (
                                "The glob for mode glob, or the pattern for mode grep. A grep "
                                "pattern is a Perl regular expression: a|b, (?i), \\b and .? "
                                "all work. A pattern git cannot read is refused, not empty.")},
                "ignore_case": {"type": "boolean",
                                "description": "For mode grep: match without regard to case."},
                "context": {"type": "integer",
                            "description": "The count of lines around each match for mode grep."},
                "max_matches": {"type": "integer",
                                "description": "The cap on the lines for mode grep. The default is 200."},
                "max_bytes": _MAX_BYTES,
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read",
        "function": read,
        "description": (
            "Gives the lines of one file with their numbers. Use offset and limit for a "
            "range. Use ref to read the file at a git ref, for example base. A ref is read "
            "as the last fetch left it; prepare and pull fetch. Give if_hash "
            "with the hash of your last read: if the file did not change, the answer is "
            "unchanged and the hash, and not the bytes. To read one definition by its name, "
            "use read_symbol. A directory is refused with the way to list it. "
            "With allow, a path that no glob of the list matches is refused."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "path": {"type": "string", "description": "The path in the repository."},
                "offset": {"type": "integer",
                           "description": (
                               "The number of the first line to give. The lines start at 1, "
                               "and the default is 1. There is no start and no end: the "
                               "window is offset and limit.")},
                "limit": {"type": "integer",
                          "description": (
                              "The count of lines to give from offset, and not the number of "
                              "the last line. The default is 120, and a read gives 120 at most.")},
                "ref": {"type": "string",
                        "description": "A git ref to read instead of the worktree. Use base for the base branch."},
                "if_hash": {"type": "string",
                            "description": "The hash from your last read of this file."},
                "max_bytes": _MAX_BYTES,
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "symbols",
        "function": list_symbols,
        "description": (
            "Gives the top-level definitions of the Clojure and Python files under a path, "
            "each with its name, kind, path, line and end_line, e.g. "
            "{\"path\": \"lib/core.clj\", \"pattern\": \"\"} or "
            "{\"path\": \"lib\", \"pattern\": \"^(area|top)$\"}. pattern is required: the empty "
            "pattern gives every definition. Read one with read_symbol. "
            "The answer has a cap. With allow, the answer holds only the paths that a glob of "
            "the list matches."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "path": {"type": "string",
                         "description": "A file or a directory. The default is the whole worktree."},
                "pattern": {"type": "string",
                            "description": "A Python regular expression over the names; \"\" for all."},
                "max_matches": {"type": "integer",
                                "description": "The cap on the definitions. The default is 200."},
                "max_bytes": _MAX_BYTES,
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_symbol",
        "function": read_symbol,
        "description": (
            "Gives one definition of a Clojure or Python file by its name, e.g. "
            "{\"path\": \"lib/core.clj\", \"symbol\": \"greet\"} or {\"path\": \"a.py\", "
            "\"symbol\": \"Thing.method\"}. Each match comes with its range and its numbered "
            "lines, up to 20 under max_bytes; a name the file does not define is refused with "
            "the close names. Use ref to read the file at a git ref, for example base. With "
            "allow, a path that no glob of the list matches is refused."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "path": {"type": "string", "description": "The path in the repository."},
                "symbol": {"type": "string",
                           "description": "The name of a definition to read, e.g. greet, "
                                          "Thing.method or a defmethod's multi."},
                "ref": {"type": "string",
                        "description": "A git ref to read instead of the worktree. Use base for the base branch."},
                "max_bytes": _MAX_BYTES,
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "path", "symbol"],
            "additionalProperties": False,
        },
    },
    {
        "name": "history",
        "function": history,
        "description": (
            "Gives the commits of the branch, newest first, each with its sha, date and subject: "
            "git log. path keeps the commits that touched it, pickaxe the commits that added or "
            "removed that text (git log -S), and all reads every branch instead of this one, e.g. "
            "{\"path\": \"src/app.py\", \"all\": true} or {\"pickaxe\": \"MARKER\"}. For a search "
            "of the content use find mode grep. With allow, a path is necessary, and a path that "
            "no glob of the list matches is refused."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "path": {"type": "string",
                         "description": "A file or a directory, which may be gone from the worktree."},
                "pickaxe": {"type": "string",
                            "description": "A text: the commits that changed how many times it occurs."},
                "all": {"type": "boolean",
                        "description": "Read every branch and remote branch, not only this one."},
                "limit": {"type": "integer",
                          "description": "The count of commits. The default is 20, and 100 at most."},
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check",
        "function": check,
        "description": (
            "Lints the files a change touched, before submit. With no paths it checks every "
            "file the branch changed against its base. Clojure files (.clj .cljs .cljc .edn) "
            "get a balance check of their forms, and clj-kondo's errors when the rig has it; "
            "Python files get a compile check; .js and .mjs files get node --check. Other "
            "files are listed as skipped. The answer "
            "is ok, the findings with path, line, col and message, skipped and unavailable. "
            "When the repository has a check step, check starts it and waits up to `wait` "
            "seconds: a step that has not ended answers pending: true, ok: null, a check_id, "
            "started_at and running_seconds. A branch whose changed files are all Markdown "
            "(*.md) does not start the step: it answers the lint in one call. "
            "Call check again with that check_id until it is not pending; the finished answer "
            "carries state (finished, or timed_out past the step's timeout), exit_code and "
            "the step's findings. It also carries warnings, one {kind, field, sentence} for "
            "each `usability warning [check] ...` line the step printed, and warning_counts, "
            "the count of those lines by check; a warning does not change ok. It never writes."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "paths": {"type": "array", "items": {"type": "string"},
                          "description": "The paths to check. The default is every file the "
                                         "branch changed."},
                "check_id": {"type": "string",
                             "description": "The check_id a pending answer gave: answers that "
                                            "check step, pending or ended. It lints nothing again."},
                "wait": {"type": "integer",
                         "description": "The seconds to wait for the check step. The default is 5; "
                                        "the ceiling is 20, under the engine's 30 s limit on a call."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "edit",
        "function": edit,
        "description": (
            "Changes one path with exactly one operation. Replace: "
            "old with new, and old must be in the file one time, e.g. {\"path\": \"a.py\", "
            "\"old\": \"x = 1\", \"new\": \"x = 2\"}. Create: new with create: true, e.g. "
            "{\"path\": \"b.py\", \"new\": \"print(1)\\n\", \"create\": true}; content is "
            "taken as a spelling of new for a new file. Delete: delete: true, e.g. {\"path\": \"c.py\", "
            "\"delete\": true}. Move: move_to, e.g. {\"path\": \"c.py\", \"move_to\": "
            "\"d.py\"}. For many edits in one call, use edit_many. A write under .github/ or .claude/ is "
            "refused when the scope does not name the path. With allow, a path that no glob "
            "of the list matches is refused."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "path": {"type": "string", "description": "The path in the repository."},
                "old": {"type": "string",
                        "description": "The text to replace. It must be in the file one time. "
                                       "An empty old on a path that is not there makes the file."},
                "new": {"type": "string",
                        "description": "The new text with old, or the content of a new file "
                                       "with create: true."},
                "content": {"type": "string",
                            "description": "A spelling of new for a new file: create true or "
                                           "absent, and no old."},
                "create": {"type": "boolean",
                           "description": "True to make a new file. The file's content goes in "
                                          "new, not here: new with create: true."},
                "delete": {"type": "boolean",
                           "description": "True to remove the file: delete: true, with no other "
                                          "operation."},
                "move_to": {"type": "string", "description": "The new path of the file."},
                "allow_protected": {"type": "boolean",
                                    "description": "True to permit a write under .github/ or .claude/."},
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "edit_many",
        "function": edit_many,
        "description": (
            "Changes many paths in one call. edits is a list of up to 50 objects, each shaped "
            "as one edit of the edit tool: path with old and new, new with create: true, "
            "delete: true, or move_to. They apply in order and together or not at all, e.g. "
            "{\"edits\": [{\"path\": \"a.py\", \"old\": \"x = 1\", \"new\": \"x = 2\"}, "
            "{\"path\": \"c.py\", \"delete\": true}]}; a refusal names the edit by its number, "
            "from 1, in item. To create a file give path, new and create: true, and no old. "
            "An old that is not in the file is refused with nearest and block: block.text is "
            "the file's lines where old would stand, verbatim, to copy into old. An old found "
            "more than once is refused with found and the lines each copy starts on. "
            "The answer gives each edit's path and hash. A write under .github/ "
            "or .claude/ is refused when the scope does not name the path. With allow, a path "
            "that no glob of the list matches is refused."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "edits": {
                    "type": "array", "minItems": 1, "maxItems": 50,
                    "description": "The edits, each shaped as one edit: path with old and new, "
                                   "new with create: true, delete: true, or move_to. They apply "
                                   "in order, and one refused edit writes none.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old": {"type": "string"},
                            "new": {"type": "string"},
                            "content": {"type": "string"},
                            "create": {"type": "boolean"},
                            "delete": {"type": "boolean"},
                            "move_to": {"type": "string"},
                        },
                        "required": ["path"],
                    },
                },
                "allow_protected": {"type": "boolean",
                                    "description": "True to permit a write under .github/ or .claude/."},
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "edits"],
            "additionalProperties": False,
        },
    },
    {
        "name": "copy",
        "function": copy_tree,
        "description": (
            "Copies files from one enrolled repository at a ref into the worktree of another's "
            "branch, without the bytes passing through the caller. paths and exclude are globs "
            "of the source's paths (a directory name takes all under it); each file lands at "
            "to_path/<its source path>. The source is only read. The files are left uncommitted, "
            "as an edit's are: submit makes the one commit. Every file is judged before a byte "
            "is written: a binary over 1 MiB, more than 5000 files, a path the target's deny or "
            "allow refuses, a write under .github/ or .claude/ without allow_protected, or more "
            "lines than max_lines refuses the whole copy. The answer gives files, lines and "
            "bytes copied, and the source commit."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "from_repo": {"type": "string", "description": "The enrolled repository to copy from."},
                "from_ref": {"type": "string",
                             "description": "A branch, tag or commit of from_repo; its default "
                                            "branch when left out."},
                "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                          "description": "Globs of the source paths to copy; a directory name "
                                         "takes all under it."},
                "exclude": {"type": "array", "items": {"type": "string"},
                            "description": "Globs of the source paths to leave out."},
                "repo": _REPO,
                "branch": _BRANCH,
                "to_path": {"type": "string",
                            "description": "The target directory the files land under; the root "
                                           "when left out."},
                "max_lines": {"type": "integer",
                              "description": "The target's line ceiling: a copy of more lines is refused."},
                "allow_protected": {"type": "boolean",
                                    "description": "True to permit a write under .github/ or .claude/."},
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "from_repo", "paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "diff",
        "function": diff,
        "description": (
            "Gives the uncommitted edits of the worktree against HEAD, one entry per path: "
            "its status (changed or untracked), its diff text, its size in bytes, and "
            "truncated when the text was cut at max_bytes or at the answer's max_total. No fetch."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "paths": {"type": "array", "items": {"type": "string"},
                          "description": "Only these paths: a path, a directory, or a glob."},
                "max_bytes": {"type": "integer",
                              "description": "The cap of one path's text (default 4096)."},
                "max_total": {"type": "integer",
                              "description": "The cap of all the texts together (default 16384)."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pull",
        "function": pull,
        "description": (
            "Fetches, then brings the worktree forward. From head moves the branch to the "
            "remote branch. From base merges the base branch in. On a conflict the markers "
            "stay in the files and the answer gives the paths. A dirty worktree's edits are "
            "put aside and put back after; reapplied gives each path restored, conflicted "
            "(the markers stay in the file) or held (kept aside until a later pull). "
            "A conflicted pull gives markers: each conflicted path with the line ranges "
            "{start, end} of its conflict markers. abort: true gives up a merge in progress "
            "instead: the worktree goes back to its head before the merge, the edits a "
            "pull held are put back, and the answer gives the head and the dirty paths; "
            "with no merge in progress it says so and moves nothing."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "from": {"type": "string", "enum": ["base", "head", "branch"],
                         "description": ("base merges the base branch in. head moves to the remote "
                                         "branch. branch merges source_branch in, as base does: "
                                         "to bring a moved branch of a stack up into this one.")},
                "source_branch": {"type": "string",
                                  "description": ("With from branch: the plain name of another "
                                                  "branch of this repository's remote, merged in "
                                                  "with a merge commit. Not a URL, a ref or the "
                                                  "worktree's own branch.")},
                "abort": {"type": "boolean",
                          "description": "True aborts the merge in progress; from is then not read."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "conflicts",
        "function": conflicts,
        "description": (
            "Fetches, trial-merges the base branch into the worktree, gives the unmerged "
            "paths ([] when it merges clean), and aborts the merge: the worktree is left "
            "as it was. A dirty worktree is refused (dirty). The engine calls this tool; "
            "put it in no powers entry."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "base": {"type": "string",
                         "description": "The branch to merge in. Default the repo's default branch."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit",
        "function": submit,
        "description": (
            "Commits every change of the worktree with the message and the trailers. Then, "
            "for a repository without a land block, it pushes the branch. For a repository "
            "with a land block, it lands: it rebases onto the target, runs the configured "
            "steps (setup, format, test...), pushes, and opens the pull request. The landing "
            "runs in the background, and submit answers at once with the landing running: "
            "follow it with status or feedback until landing.running is false. Give wait to "
            "have submit wait up to that many seconds instead. landing.steps gives the output "
            "of each step, and a failed step is a refusal landing_failed with the output: fix "
            "the worktree and submit again. A clean worktree is refused, unless a "
            "landing is still owed. The default branch is refused. While a landing runs, edit, "
            "pull and discard are refused; use status or feedback to follow it. Without "
            "trailers, the rig writes the seat and the sitting as the trailers Waymark-Seat "
            "and Waymark-Sitting."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "message": {"type": "string", "description": "The commit message."},
                "trailers": {"type": "array", "items": {"type": "string"},
                             "description": "The git trailers, each one as 'Key: value'."},
                "max_lines": {"type": "integer",
                              "description": "The ceiling on the added lines plus the removed lines, "
                                             "counted against the merge base with the target: "
                                             "a merge of the base the change carries does not count."},
                "wait": {"type": "integer",
                         "description": "The seconds to wait for the landing. The default is 0: it answers at once, and status gives the landing's state. "
                                        "The ceiling is 28, under the engine's 30 s limit on a call: a larger wait is cut to it. "
                                        "Zero gives the answer at once."},
                "pull_request": {"type": "boolean",
                                 "description": "False to land without opening the pull request. "
                                                "The default is true."},
                "title": {"type": "string",
                          "description": "The title of the pull request. The default is the first "
                                         "line of the message."},
                "description": {"type": "string", "description": "The body of the pull request."},
                "for": {"type": "string",
                        "description": "The id of the row this landing answers, for example the "
                                       "routing verdict you walked. The landing record keeps it "
                                       "with the seat, so the seat woken by its outcome can find "
                                       "the work."},
                "max_bytes": _MAX_BYTES,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "feedback",
        "function": feedback,
        "description": (
            "Gathers what a change caused, after submit: the landing with its steps, the pull "
            "request and its state, the newest pipelines with the log of each failed step, the "
            "commit statuses (a quality gate is one), and the review comments. Every item also "
            "comes as one finding in findings, with a source (landing, pipeline, status, review, "
            "pull_request), a severity, a message, and the path:line locations it names. Read "
            "findings, fix the worktree, submit again. A run whose jobs were cancelled, timed "
            "out, stopped in setup or died fetching a dependency (a registry 403, 429 or 5xx "
            "before any test ran), with no red test step, is severity interrupted, not "
            "error, and its message starts ci: interrupted: call rerun for it. Sources the "
            "rig cannot reach are named in unavailable."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "max_bytes": _MAX_BYTES,
                "log_bytes": {"type": "integer",
                              "description": "The tail of each failed pipeline log to give. "
                                             "The default is 4096. The ceiling is 32768."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "log",
        "function": log,
        "description": (
            "Reads the log of one job of the newest run on a branch's head, a small answer at a "
            "time, for when feedback's excerpt does not show why a check failed. Without job it "
            "lists the run's jobs with their result and, for a failed job, its line count. With "
            "job (the name feedback reports): mode markers (the default) gives the lines of the "
            "test report (FAIL in, ERROR in, the exception, the summary) with context around "
            "them; mode grep gives the lines a regex pattern finds, with context, the found ones "
            "marked hit; mode range gives limit lines from offset, counting from 1. A pattern "
            "with no mode means grep, and a pattern with another mode is refused. When markers "
            "finds no line in a failed job, the answer has no matches: it gives lines, the 60 "
            "that end at the job's ##[error] or its last 60, with a note. Every line "
            "comes without colors and without GitHub's timestamp, cut at width characters; a "
            "cut line ends in '… (+N)'. The rig keeps a log an hour, so paging does not fetch "
            "it again. With run_id the jobs are those of that run of the branch, not of the "
            "newest run of each workflow; an id the branch's newest runs do not hold is "
            "refused run. The branch can be any branch of the repository, the base branch "
            "too: a branch with no landing reads the newest run of each workflow. With runs "
            "(and no job, no run_id) it reads no log: it lists the newest runs of the branch, "
            "those of workflow when it is given, as {runs: [{run_id, number, workflow, state, "
            "result, commit, created, url, jobs: [{job, result}]}], green_in_a_row, "
            "workflows, truncated}. green_in_a_row counts the runs with result success from the newest "
            "until the first that is not; a workflow with no run among the branch's newest "
            "hundred is refused workflow, with the names that have one. truncated is true when "
            "that hundred was full and held fewer runs of workflow than runs asks: the list is "
            "short because the rig read no further, not because the workflow ran no more."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "job": {"type": "string", "description": "The job's name, as feedback reports it."},
                "run_id": {"type": "integer",
                           "description": "The run to read, as feedback and rerun name it. "
                                          "Without it: the newest run of each workflow."},
                "runs": {"type": "integer",
                         "description": "List this many of the newest runs, each with its jobs' "
                                        "results, and read no log. From 1 to 20."},
                "workflow": {"type": "string",
                             "description": "With runs: the workflow's name, as a job list "
                                            "reports it. Without it: the runs of every workflow."},
                "mode": {"type": "string", "enum": list(LOG_MODES),
                         "description": "markers (the default), grep or range."},
                "pattern": {"type": "string", "description": "The regex of mode grep."},
                "offset": {"type": "integer", "description": "The first line of mode range, from 1."},
                "limit": {"type": "integer",
                          "description": "Lines of a range (default 60, ceiling 200), or "
                                         "matches of grep and markers (default 20, ceiling 100)."},
                "context": {"type": "integer",
                            "description": "Lines before and after each match. The default is 2. "
                                           "The ceiling is 10."},
                "width": {"type": "integer",
                          "description": "Characters of a line. The default is 200, from 80 to 400."},
                "max_bytes": _MAX_BYTES,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "discard",
        "function": discard,
        "description": (
            "Puts the worktree back to the branch head and removes every change. With "
            "drop_branch true it also removes the worktree and the branch."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "drop_branch": {"type": "boolean",
                                "description": "True to remove the worktree and the branch."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "restore",
        "function": restore,
        "description": (
            "Puts one path back as the base branch has it: git checkout <base> -- <path>, "
            "so a binary file a test rewrote comes back byte for byte. When the base has no "
            "such path, the path is removed. The next submit carries the revert. A write "
            "under .github/ or .claude/ is refused when the scope does not name the path. "
            "With allow, a path that no glob of the list matches is refused."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "path": {"type": "string", "description": "The path in the repository."},
                "allow_protected": {"type": "boolean",
                                    "description": "True to permit a write under .github/ or .claude/."},
                "allow": _ALLOW,
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "branch", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "merge",
        "function": merge,
        "description": (
            "Merges one pull request when every required check is green on its head. For a "
            "GitHub repository where the forge's auto-merge cannot run (a private repository "
            "on a free plan). The rig reads the pull request, then the check runs AND the "
            "commit statuses on head_sha, and merges only when each name in required_checks "
            "is success; the merge names head_sha, so GitHub refuses it if the head moved. "
            "Call it again until the state is merged, red or closed; after interrupted, call "
            "rerun and then call it again. The answers: "
            "merged - the pull request is merged, now or before, e.g. "
            "{\"state\": \"merged\", \"sha\": \"9f1c...\"}; "
            "closed - it was closed without a merge, e.g. {\"state\": \"closed\"}; "
            "waiting - with waits_on, which says on what: checks - a required check is "
            "missing or still running, also when another is already red (no verdict yet), "
            "e.g. {\"state\": \"waiting\", \"waits_on\": "
            "\"checks\", \"pending\": [\"tests\"]}; github - every check is green and GitHub "
            "has not yet computed mergeability, e.g. {\"state\": \"waiting\", \"waits_on\": "
            "\"github\", \"pending\": [], \"reason\": \"...\"}; "
            "red - a required check failed, e.g. {\"state\": \"red\", \"failed\": [\"tests\"]}, "
            "or a check named in advisory_checks failed: an advisory check holds the merge "
            "only when it is red, and a pending or missing one changes nothing; "
            "interrupted - no required check failed and one was cancelled, stale or "
            "action_required (GitHub) or STOPPED (Bitbucket) before it judged the change, "
            "with interrupted, the list of their names: nothing was merged and the change is "
            "not red; the remedy is rerun, then merge again, e.g. "
            "{\"state\": \"interrupted\", \"interrupted\": [\"tests\"]}; "
            "a refusal - nothing was merged, e.g. {\"refused\": \"head_moved\", \"reason\": "
            "\"the head is b2..., not a1...: something was pushed since\"}. The refusals are "
            "head_moved, draft, not_mergeable (a conflict), no_required_checks (the list is "
            "empty: the rig never merges a change nothing has tested), merge_refused (GitHub "
            "refused the merge call) and forge (no forge, no credential, or not GitHub). "
            "behind - the checks are green but the branch is behind its base and GitHub "
            "wants it up to date: call update_branch, e.g. {\"state\": \"behind\"}."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": {"type": "string",
                           "description": "The work branch of the pull request. Optional: "
                                          "the rig writes it in its log."},
                "number": {"type": "integer", "minimum": 1,
                           "description": "The pull request number, e.g. 7."},
                "head_sha": {"type": "string",
                             "description": "The head commit the checks were judged on. A "
                                            "pull request whose head is another commit is "
                                            "refused with head_moved."},
                "required_checks": {"type": "array", "items": {"type": "string"},
                                    "minItems": 1,
                                    "description": "The names of the check runs or commit "
                                                   "status contexts that must be success, "
                                                   "e.g. [\"tests\"]. An empty list is "
                                                   "refused."},
                "advisory_checks": {"type": "array", "items": {"type": "string"},
                                    "description": "Optional. The names of checks that "
                                                   "hold the merge only when they failed, "
                                                   "e.g. [\"wiz\"]: a red one answers red, "
                                                   "a pending or missing one changes "
                                                   "nothing."},
                "method": {"type": "string", "enum": list(MERGE_METHODS),
                           "description": "The merge method. The default is merge."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "number", "head_sha", "required_checks"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_branch",
        "function": update_branch,
        "description": (
            "Brings one pull request's branch up to date with its base, so branch protection "
            "lets it merge: GitHub merges the base into the branch (never a rebase, never a "
            "force). The call names head_sha, so GitHub refuses it if the head moved. The "
            "answers: updated - GitHub is merging the base in; the head will move and the "
            "checks run again, e.g. {\"state\": \"updated\"}; current - the branch is already "
            "up to date, e.g. {\"state\": \"current\"}; a refusal - nothing changed. The "
            "refusals are head_moved, not_mergeable (a conflict), update_refused (GitHub "
            "refused for another reason), unsupported (not GitHub) and forge (no forge or no "
            "credential)."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "number": {"type": "integer", "minimum": 1,
                           "description": "The pull request number, e.g. 7."},
                "head_sha": {"type": "string",
                             "description": "The head commit the engine saw. A pull request "
                                            "whose head is another commit is refused with "
                                            "head_moved."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "number", "head_sha"],
            "additionalProperties": False,
        },
    },
    {
        "name": "close_pull_request",
        "function": close_pull_request,
        "description": (
            "Closes one pull request without merging it, e.g. one emptied or superseded by "
            "another: never a merge, never a force-push. The comment, when given, is posted on "
            "the pull request first, so the reason is on GitHub. The answers: closed - it is "
            "closed, now or before, e.g. {\"state\": \"closed\", \"number\": 7}; merged - it "
            "was merged and nothing changed, e.g. {\"state\": \"merged\"}. With delete_branch, "
            "the head branch is deleted only when it is in the same repository, starts with "
            "bench/ and is not a default branch; the answer says branch_deleted, and "
            "kept_because when it was kept. A write: a gate should hold it for a person's "
            "tap. The refusals are repo (not enrolled), input, head_moved and forge (no "
            "credential, or not GitHub)."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "number": {"type": "integer", "minimum": 1,
                           "description": "The pull request number, e.g. 7."},
                "head_sha": {"type": "string",
                             "description": "Optional. The head commit the engine saw. An "
                                            "open pull request whose head is another commit "
                                            "is refused with head_moved."},
                "comment": {"type": "string",
                            "description": "Optional. Posted on the pull request before it "
                                           "is closed, e.g. \"Superseded by #8.\""},
                "delete_branch": {"type": "boolean", "default": False,
                                  "description": "True deletes the head branch too, when it is "
                                                 "in this repository and starts with bench/."},
                "why": {"type": "string", "description": "One sentence: why this pull request "
                        "is closed. Optional: a gate in front of this server may hold the why "
                        "itself."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "number"],
            "additionalProperties": False,
        },
    },
    {
        "name": "compare_heads",
        "function": compare_heads,
        "description": (
            "Tells if a moved head is the approved head merged with its base, carrying the "
            "same own diff, so a yes given to the approved head may carry over. The rig "
            "fetches, then reads head's parents and the stable patch-id of git diff "
            "base...approved and of git diff base...head, base being the base branch's head "
            "now. merged_with_base: head's parents are exactly [approved, base_head]; "
            "same_own_diff: the two patch-ids are equal; carries: both. e.g. {\"carries\": "
            "true, \"parents\": [\"<approved>\", \"<base_head>\"], ...}. The refusals are "
            "input, no_base (the base branch is not on the remote) and unknown_commit."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "base": {"type": "string",
                         "description": "The base branch. The default is the repository's "
                                        "default branch."},
                "approved": {"type": "string",
                             "description": "The head commit a person approved, hex."},
                "head": {"type": "string",
                         "description": "The head commit the branch has now, hex."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "approved", "head"],
            "additionalProperties": False,
        },
    },
    {
        "name": "rerun",
        "function": rerun,
        "description": (
            "Starts the interrupted CI of the branch's pushed head again. The rig reads the "
            "newest finished run of each workflow on that head: a job that was cancelled, "
            "timed out, failed with no step past setup (checkout, set up, containers, "
            "network, services), or died fetching a dependency (its log ends on a registry "
            "403, 429 or 5xx before any test ran) is interrupted, and the rig asks GitHub to re-run the "
            "failed jobs of its run, e.g. {\"run_id\": 11, \"runs\": [...]}. Use it when "
            "feedback gives a finding whose message starts ci: interrupted. One time per "
            "head. The refusals are not_pushed, red (a job failed in a test step: fix it), "
            "nothing_interrupted, already_rerun (this head was re-run once) and forge. With "
            "run_id it re-runs the failed jobs of that one finished run, a red test step "
            "too, for a failure in a path the change does not touch. One time per run: "
            "already_rerun after, because a second failure is real. The run must be on the "
            "branch's pushed head (not_own_head), ended (not_finished) and hold a failed "
            "job (nothing_failed)."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO, "branch": _BRANCH,
                "run_id": {"type": "integer",
                           "description": "The workflow run whose failed jobs to start again. "
                                          "It must be on the branch's pushed head."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "secret_set",
        "function": secret_set,
        "description": (
            "Writes one GitHub Actions secret of an enrolled repository: the rig seals the "
            "value with the repository's Actions public key and PUTs it, and answers "
            "{repo, name, updated_at}, never the value. The value is an engine secret "
            "reference: the engine hands the rig the real value and keeps only the "
            "reference. The refusals are repo (not enrolled), input, not_github and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "name": {"type": "string", "description": "The secret's name, e.g. TS_OAUTH_SECRET."},
                "value": {"type": "string", "x-secret-ref": True,
                          "description": "The engine secret that holds the value."},
                "why": {"type": "string", "description": "One sentence: why this secret is set. "
                        "Optional: a gate in front of this server may hold the why itself."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "name", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "secret_list",
        "function": secret_list,
        "description": (
            "Lists a repository's GitHub Actions secrets as {repo, secrets: [{name, "
            "updated_at}]}: names only, as GitHub never answers a value. The refusals are "
            "repo, not_github and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {"repo": _REPO, "seat": _SEAT, "sitting": _SITTING},
            "required": ["repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fork",
        "function": fork,
        "description": (
            "Forks a public GitHub repository into the rig's account (BENCH_REPO_OWNER, "
            "never an argument), its default branch only unless all_branches is true, "
            "waits up to a minute for the fork, and answers {full_name, url, private, "
            "existed}. A fork of source_repo already there is the answer, existed: true. "
            "A write: a gate should hold it for a person's tap. The refusals are input, "
            "no_repo_token, token_lacks_repo_create, name_taken, fork_pending and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "source_repo": {"type": "string", "description": "The repository to fork, owner/name, "
                                                                "e.g. ashmerra/wehavephones."},
                "name": {"type": "string", "description": "The fork's name. The default is the "
                                                         "source's name."},
                "all_branches": {"type": "boolean", "default": False,
                                 "description": "True forks every branch, not the default one only."},
                "why": {"type": "string", "description": "One sentence: why this fork is made. "
                        "Optional: a gate in front of this server may hold the why itself."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["source_repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_repo",
        "function": create_repo,
        "description": (
            "Makes an empty GitHub repository in the rig's account (BENCH_REPO_OWNER, "
            "never an argument), with an initial commit on main so it can be cloned and "
            "enrolled, and answers {full_name, url, private, existed}. A repository of the "
            "name already there is the answer, existed: true, and nothing changes. A write: "
            "a gate should hold it for a person's tap. The refusals are input, "
            "no_repo_token, token_lacks_repo_create, name_taken and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The repository's name, e.g. marco-orgs."},
                "private": {"type": "boolean", "default": True,
                            "description": "False makes it public. The default is private."},
                "description": {"type": "string", "description": "The repository's description on GitHub."},
                "why": {"type": "string", "description": "One sentence: why this repository is made. "
                        "Optional: a gate in front of this server may hold the why itself."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dispatch",
        "function": dispatch,
        "description": (
            "Starts one workflow_dispatch workflow of an enrolled repository on a ref "
            "(the default branch when none is given) with these inputs, and answers "
            "{repo, workflow, ref, run_id, run_url, dispatched_at}. The rig looks for the "
            "run about ten seconds; run_id is null when it did not show. Read the run "
            "with run_status. The refusals are repo (not enrolled), input, "
            "token_lacks_actions_write (GitHub answered 403) and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "workflow": {"type": "string", "description": "The workflow file under "
                             ".github/workflows, e.g. runner-image.yml, or its id."},
                "ref": {"type": "string", "description": "The branch or tag the workflow "
                        "runs on. The default branch when it is not given."},
                "inputs": {"type": "object", "description": "The workflow's inputs: name to value."},
                "why": {"type": "string", "description": "One sentence: why this workflow is started. "
                        "Optional: a gate in front of this server may hold the why itself."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "workflow"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_status",
        "function": run_status,
        "description": (
            "Reads one workflow run of an enrolled repository: {repo, run_id, run_url, "
            "workflow, ref, status, conclusion, failed_steps: [{job, steps}]}. conclusion "
            "is null while the run is not done. The refusals are repo, input and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "run_id": {"type": "integer", "description": "The run, as dispatch answers it."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "run_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "test",
        "function": test,
        "description": (
            "Dispatches one test selection of the branch on the repository's own CI and "
            "answers at once. The rig pushes the worktree's head to the scratch ref "
            "bench-test/<branch> (never the pull request's branch), dispatches the test "
            "workflow bench.json names with select as its input, and answers {run_id, run_url, "
            "conclusion: pending, head, dispatched_at}. When no run shows within about 15 s, "
            "run_id is null: give test_result the branch, head and dispatched_at instead. "
            "Read the result with test_result. While a run of the branch is not completed and "
            "its scratch ref is still there, test refuses test_running with that run's run_id, "
            "run_url and elapsed_s and pushes nothing: read it with test_result, then test "
            "again. A run not completed 1800 s after the forge made it no longer blocks: test "
            "cancels it, lists its id in superseded, and dispatches a new run. "
            "The refusals are no_test_workflow, test_running, git and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "branch": _BRANCH,
                "select": {"type": "string",
                           "description": "The test selection. It must match the test block's "
                                          "select_pattern when bench.json gives one (a Python "
                                          "module such as tests.test_bench_test); without it, "
                                          "a test namespace, dotted and ending in -test "
                                          "(factory10.merge-line-test), or namespace/test-name. "
                                          "Anything else is refused before dispatch."},
                "order": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                          "description": "Instead of select: namespaces to run in this order "
                                         "in one run. Each must pass the select check; they "
                                         "are joined with spaces and dispatched as the test "
                                         "block's order_input (default order). Giving both "
                                         "select and order is refused."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "test_result",
        "function": test_result,
        "description": (
            "Reads one run that test started, every 5 s for up to wait_seconds (default 25, "
            "at most 28), and answers {conclusion: success or cancelled, run_url, duration_s}, "
            "{conclusion: failure, run_url, duration_s, failures: [{test, job, lines}]} or "
            "{conclusion: pending, run_url, elapsed_s, status, jobs, waiting_on}. status is the "
            "run's own (queued, in_progress), jobs counts its jobs by status, and waiting_on: "
            "{job, status, elapsed_s} names the job that has run longest, or the first queued "
            "one. It never dispatches: ask again while it answers pending. A run not done 1800 s "
            "after the forge made it refuses test_overdue with the same fields and a remedy: "
            "stop asking and submit. When the forge does not answer inside the wait, it answers "
            "pending with a note, not a refusal. It deletes the scratch ref when the run is done. A run "
            "that is done also answers tests: {ran, failures, errors, skipped, skips: "
            "[{test, reason}]}, the counts the runner printed and the first 5 skips, with "
            "assertions when the runner printed them, or null with tests_missing, one sentence "
            "that says why: no job log holds a 'Ran N tests' line or kaocha's 'N tests, N "
            "assertions' line, a test job ran and printed no count, or no job log was read. "
            "tests_ran says it plainly: true when a test ran, false when none did (a success "
            "with tests_ran false is not a pass), null when a job log was not read or a test "
            "job printed no count. "
            "jobs_skipped names the jobs the run skipped; their logs are not asked for. "
            "The log reads end inside the call's 28 seconds. With "
            "pattern, a run that is done, green or red, also answers the lines of its job "
            "logs the regex matches: {matches: [{job, line, text}], count, truncated}; ask "
            "again with another pattern at any time. The refusals are no_test_workflow, "
            "input, test_overdue and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "run_id": {"type": "integer", "description": "The run test answered."},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": CEILING_TEST_WAIT,
                                 "description": "Seconds to wait for the run. Default 25."},
                "branch": _BRANCH,
                "head": {"type": "string",
                         "description": "With no run_id: the head test answered."},
                "dispatched_at": {"type": "string",
                                  "description": "With no run_id: the dispatched_at test answered."},
                "pattern": {"type": "string",
                            "description": "A regex: answer the job log lines it matches."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100,
                          "description": "With pattern: the most matches. Default 40."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "enroll",
        "function": enroll,
        "description": (
            "Puts one repository on the rig. Give the clone URL. The rig writes the entry "
            "in repos.json under the data directory, and it makes the bare clone one time. "
            "An enroll for a name the rig holds replaces the entry and keeps the clone: "
            "the answer gives cloned false. A clone that fails is a refusal clone_failed, "
            "and the rig writes no entry. The engine calls this tool; put it in no powers "
            "entry."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO_NAME,
                "clone_url": {"type": "string",
                              "description": "The URL that git clones: https or ssh."},
                "default_branch": {"type": "string",
                                   "description": "The default branch. The default is main."},
                "deny": {"type": "array", "items": {"type": "string"},
                         "description": "The globs that the rig never serves. The default is "
                                        "*.pem, *.key, .env* and **/secrets/**."},
                "land": {"type": "object",
                         "description": "The landing block, as bench.json spells it: target, "
                                        "rebase, stages, env and pull_request."},
                "test": {"type": "object",
                         "description": "The test block, as bench.json spells it: workflow, "
                                        "the CI workflow the test tool dispatches, and input, "
                                        "the name of its input that takes the selection, and "
                                        "select_pattern (optional), the regex a selection must "
                                        "match, and order_input (optional, default order), the "
                                        "input that takes an ordered namespace list. Without it "
                                        "the test tool refuses no_test_workflow."},
                "check": {"type": "object",
                          "description": "The check step, as bench.json spells it: command, "
                                         "the command the check tool runs in the worktree "
                                         "after its lint, prepare (optional), a command run "
                                         "before it, and timeout (optional), in seconds, "
                                         "the budget both share. Without it the check tool "
                                         "runs lint only."},
                "hosted_workflows": {"type": ["array", "null"], "items": {"type": "string"},
                                     "description": "The workflow paths, relative to the "
                                                    "repository, that may use a GitHub-hosted "
                                                    "runs-on. Without it no workflow may."},
                "hosted_ok": {"type": ["boolean", "null"],
                              "description": "True lets every workflow of the repository use "
                                             "a GitHub-hosted runs-on: a repository with no "
                                             "house runners. Without it only hosted_workflows may."},
                "seat": _SEAT,
                "sitting": _SITTING,
            },
            "required": ["repo", "clone_url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "repos",
        "function": repos,
        "description": (
            "Gives every repository on the rig, by name. Each one gives its entry, "
            "bare_exists for the clone on the disk, and source: file for a repository from "
            "enroll, config for a repository from bench.json, and credential: the check of "
            "the GitHub token against what the rig needs ({ok, missing, ...}; "
            "docs/credential.md). The engine calls this tool; "
            "put it in no powers entry."
        ),
        "schema": {
            "type": "object",
            "properties": {"seat": _SEAT, "sitting": _SITTING},
            "additionalProperties": False,
        },
    },
    {
        "name": "unenroll",
        "function": unenroll,
        "description": (
            "Takes one repository off the rig. The rig removes the entry from repos.json, "
            "and it keeps the clone and the worktrees on the disk. A repository from "
            "bench.json is a refusal config_repo: remove it from bench.json. The engine "
            "calls this tool; put it in no powers entry."
        ),
        "schema": {
            "type": "object",
            "properties": {"repo": _REPO_NAME, "seat": _SEAT, "sitting": _SITTING},
            "required": ["repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "train_build",
        "function": train_build,
        "description": (
            "Builds a merge train. The rig resets branch (it must start with train/) at the "
            "base's current head, merges each pull request's head into it in the order of "
            "prs with a merge commit, and force-pushes the train branch (never the base). A "
            "pull request that does not merge cleanly is skipped and its merge aborted. "
            "Answers {branch, base_head, head, merged: [n...], conflicted: [n...]}. The "
            "refusals are not_train, input, forge and git."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO, "branch": _BRANCH,
                "base": {"type": "string", "description": "The base branch. Default the repo's."},
                "prs": {"type": "array", "items": {"type": "integer", "minimum": 1},
                        "minItems": 1, "description": "The pull request numbers, in order."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "branch", "prs"],
            "additionalProperties": False,
        },
    },
    {
        "name": "train_checks",
        "function": train_checks,
        "description": (
            "Dispatches the check workflow on a pushed train branch, as test does but with "
            "no narrowing, and answers {workflow, run_id, head}: workflow is the one it "
            "dispatched, the given one or the test block's. run_id is null when no run "
            "showed within about 15 s: give train_status the branch, head and workflow "
            "instead. The "
            "refusals are not_train, not_pushed, no_test_workflow and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO, "branch": _BRANCH,
                "workflow": {"type": "string", "description": "The workflow file, e.g. "
                             "tests.yml. Default the test block's."},
                "input": {"type": "object", "description": "The workflow inputs, if any."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "train_open",
        "function": train_open,
        "description": (
            "Finds the train's one open pull request from branch into the base, or opens "
            "it, with the pushed train branch at head, and never merges it: its "
            "pull_request run is the train's check, which train_status reads. Answers "
            "{number, opened, head}; opened is false when the pull request was there. The "
            "refusals are not_train, input, not_pushed, head_moved and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO, "branch": _BRANCH,
                "base": {"type": "string", "description": "The base branch. Default the repo's."},
                "head": {"type": "string", "description": "The head train_build answered."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "branch", "head"],
            "additionalProperties": False,
        },
    },
    {
        "name": "train_status",
        "function": train_status,
        "description": (
            "Reads one train check run, once, and answers {run_id, state: pending, success, "
            "failure or cancelled, head, url}. Give run_id, or with a null run_id the "
            "branch and head (and workflow): the rig then reads the newest run of the "
            "workflow on the branch at head, of any event, so the pull_request run of "
            "train_open counts as a train_checks run does; by branch, skip_run_id passes "
            "over that run (a cancelled run a retry left behind). The answer always names "
            "run_id, null only while no run has the head. The refusals are "
            "not_train and forge."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO,
                "run_id": {"type": "integer", "description": "The run train_checks answered."},
                "branch": _BRANCH,
                "head": {"type": "string", "description": "With no run_id: the head."},
                "workflow": {"type": "string", "description": "With no run_id: the workflow."},
                "skip_run_id": {"type": "integer", "description": (
                    "With no run_id: a run to pass over, the stale run a retry left behind. "
                    "Ignored when absent.")},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "train_land",
        "function": train_land,
        "description": (
            "Lands a merge train through one pull request: when the base is still at "
            "expect_base_head and the train branch at head, the rig opens (or, on a retry, "
            "reuses) a pull request from the train branch into the base, titled 'Merge train: "
            "#a #b', and merges it at sha head with a merge commit (never squash or rebase), "
            "so branch protection stays on and GitHub shows each rider merged. Answers "
            "{landed: true, number, sha}, or {state: waiting, waits_on, number, pending} while "
            "GitHub has not computed mergeability (waits_on github) or a required check is "
            "pending (waits_on checks): ask again later. "
            "The refusals are base_moved (the base is not at expect_base_head, or GitHub says "
            "the base was modified, with base_head: build the train again), merge_refused "
            "(any other GitHub refusal, with its words in reason), head_moved, "
            "not_fast_forward, not_train, and input when expect_base_head is not a sha of 40 "
            "hex characters."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "repo": _REPO, "branch": _BRANCH,
                "base": {"type": "string", "description": "The base branch. Default the repo's."},
                "expect_base_head": {"type": "string",
                                     "description": "The base_head train_build answered."},
                "head": {"type": "string", "description": "The head train_build answered."},
                "seat": _SEAT, "sitting": _SITTING,
            },
            "required": ["repo", "branch", "expect_base_head", "head"],
            "additionalProperties": False,
        },
    },
    {
        "name": "train_delete",
        "function": train_delete,
        "description": (
            "Deletes one train/* branch on the remote and answers {deleted: true}. Any other "
            "branch is refused not_train. The other refusal is delete_refused."
        ),
        "schema": {
            "type": "object",
            "properties": {"repo": _REPO, "branch": _BRANCH, "seat": _SEAT, "sitting": _SITTING},
            "required": ["repo", "branch"],
            "additionalProperties": False,
        },
    },
]

TOOLS = {spec["name"]: spec for spec in TOOL_SPECS}


def call(bench, name, args):
    """Calls one tool by name. Gives (answer, refused)."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {"refused": "input", "reason": "the arguments must be an object"}, True
    spec = TOOLS.get(name)
    if spec is None:
        answer = {"refused": "unknown_tool", "tool": name, "known": sorted(TOOLS)}
    else:
        try:
            answer = spec["function"](bench, args)
            log_call(name, args)
            return answer, False
        except Refusal as exc:
            answer = exc.data
        except git.GitError as exc:
            answer = {"refused": "git", "command": " ".join(exc.argv[:3]),
                      "reason": git.scrub(str(exc.stderr))[:600]}
        except Exception as exc:  # A fault is an answer, and never a stack trace.
            answer = {"refused": "error",
                      "reason": git.scrub("%s: %s" % (type(exc).__name__, exc))[:600]}
    # A refusal gives the seat and the sitting of the call back.
    answer.update(marks_of(args))
    log_call(name, args, answer["refused"])
    return answer, True
