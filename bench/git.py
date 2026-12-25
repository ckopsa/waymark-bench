"""Thin wrappers around the git command.

Every call has a timeout and a working directory. The git credential
comes from the setting BENCH_GIT_TOKEN (see settings.py) through a
credential helper that reads it from the environment of the git call.
The rig never writes the credential to disk, and it removes the
credential from every message that it gives back.
"""

import os
import subprocess

from . import settings


DEFAULT_TIMEOUT = 120

def identity(config=None):
    """Gives the -c flags of the commit identity: BENCH_GIT_NAME and BENCH_GIT_EMAIL."""
    config = config or settings.load()
    return ["-c", "user.name=" + config.git_name, "-c", "user.email=" + config.git_email]

# The helper reads the token from the environment at the time of the call.
CREDENTIAL_HELPER = (
    "!f() { "
    'echo "username=x-access-token"; '
    'echo "password=$BENCH_GIT_TOKEN"; '
    "}; f"
)


class GitError(Exception):
    """A git command failed."""

    def __init__(self, argv, returncode, stderr):
        self.argv = list(argv)
        self.returncode = returncode
        self.stderr = stderr
        Exception.__init__(
            self, "git %s failed (%s): %s" % (" ".join(argv[:2]), returncode, stderr)
        )


def scrub(text):
    """Removes every secret from a text."""
    return settings.scrub(text)


def config_args(token=None, config=None):
    """Gives the -c flags for every call."""
    args = identity(config) + ["-c", "advice.detachedHead=false"]
    # The repository's own hooks never run: the landing runs its checks as
    # steps, and a hook a setup step turned on (husky) only fails a commit.
    args += ["-c", "core.hooksPath=/dev/null"]
    if token:
        # An empty value first: it drops the helpers of the system.
        args += ["-c", "credential.helper=", "-c", "credential.helper=" + CREDENTIAL_HELPER]
    return args


def environment(token=None):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    env["LC_ALL"] = "C"
    if token:
        env["BENCH_GIT_TOKEN"] = token  # The helper reads it here, wherever it came from.
    else:
        env.pop("BENCH_GIT_TOKEN", None)
    return env


def run(argv, cwd=None, timeout=DEFAULT_TIMEOUT, check=True, stdin=None):
    """Runs one git command, with stdin as its input when given. Gives (returncode, stdout,
    stderr)."""
    config = settings.load()
    token = config.secret("git_token")
    command = ["git"] + config_args(token, config) + list(argv)
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            env=environment(token),
            input=stdin,
            timeout=timeout,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise GitError(list(argv), -1, "timeout after %s seconds" % timeout)
    out = scrub(proc.stdout)
    err = scrub(proc.stderr)
    if check and proc.returncode != 0:
        raise GitError(list(argv), proc.returncode, err.strip() or out.strip())
    return proc.returncode, out, err


def failure(err, text, limit=2000):
    """Gives the end of a failed command's output: a hook prints its progress first and its
    error last, so the head alone hides the cause. Marks a cut with a leading ellipsis."""
    reason = (err or text).strip()
    if len(reason) <= limit:
        return reason
    return "…" + reason[-limit:]


def out(argv, cwd=None, timeout=DEFAULT_TIMEOUT):
    """Runs one git command and gives the standard output."""
    return run(argv, cwd=cwd, timeout=timeout)[1]


def blob(sha, cwd, timeout=DEFAULT_TIMEOUT):
    """Gives the bytes of one blob as they are: no text decoding, so a binary file survives."""
    config = settings.load()
    command = ["git"] + config_args(None, config) + ["cat-file", "blob", sha]
    try:
        proc = subprocess.run(command, cwd=cwd, env=environment(None), timeout=timeout,
                              capture_output=True)
    except subprocess.TimeoutExpired:
        raise GitError(["cat-file", "blob"], -1, "timeout after %s seconds" % timeout)
    if proc.returncode != 0:
        raise GitError(["cat-file", "blob", sha], proc.returncode,
                       scrub(proc.stderr.decode("utf-8", "replace")).strip())
    return proc.stdout


def line(argv, cwd=None, timeout=DEFAULT_TIMEOUT):
    """Runs one git command and gives the first line of the output."""
    return out(argv, cwd=cwd, timeout=timeout).strip()


def ref_exists(ref, cwd):
    """Tells if a ref is in the repository."""
    code = run(["rev-parse", "--verify", "--quiet", ref + "^{commit}"], cwd=cwd, check=False)[0]
    return code == 0


def rev_parse(ref, cwd):
    """Gives the object name of a ref."""
    return line(["rev-parse", ref], cwd=cwd)
