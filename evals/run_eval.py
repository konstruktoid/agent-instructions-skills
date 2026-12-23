#!/usr/bin/env python3
"""Run this repository's skill evaluations and grade the results.

Two measurements, one per subcommand:

- `tasks` runs every prompt in a skill's `tasks.json` twice, once with the skill
  available and once without, then grades both runs against `assertions.json`.
  The only difference between the two conditions is a single-skill plugin passed
  with `--plugin-dir`, so any delta is attributable to the skill.
- `triggers` runs every prompt in a skill's `trigger-eval.json` with the skill
  available and records whether the agent invoked it, which measures the
  `description` field rather than the skill body.

Both take `--runs N`, which repeats each run and reports the spread rather than
one draw: tasks report the median with the observed range and flag overlapping
ranges as no reliable difference, and probes take the majority verdict.

`agent-tasks` measures an agent template rather than a skill. It runs each task in
`evals/agents/<template>/` in two conditions, chosen by `--comparison` from those the suite's
`tasks.json` declares in `comparisons`, and the first declared is the default:

- `anchored-blind` (the default of a suite that declares none): the copied template is the
  session's agent in both, and the prompt carries the fixer's own summary in one only.
- `template-vs-no-agent`: the copied template is the session's agent in one, and no agent is
  installed in the other, which gets the same prompt, the same fixture and `TASK_TOOLS`.
- `discipline-ablation`: the copied template is the session's agent in both, and one copy has
  its `## Reasoning discipline` section removed.

A suite's tasks are either patch tasks, a fixer's change to verify, or brief tasks, a request
or question with named sources and the suite's own `final_line_request`. A comparison other
than the default writes under a stamp suffixed `--<comparison>`, so its results never collide
with the default's. `report`, `regrade` and `snapshot` take such a suite as
`--skill agents/<template>`, and the stamp, suffix included, selects the comparison.

`instructions-tasks` measures an instructions document rather than a skill. A suite whose
`tasks.json` names an `instructions` file runs each task in the arms the suite declares, from
`baseline` (nothing), `doc` (the document, referenced from a project `CLAUDE.md` written into the
workspace) and `plain` (a one-line instruction held in `tasks.json` and written into that
`CLAUDE.md`). Each run also records the lines it added and its output tokens.

`report` renders the graded runs as the Markdown table checked in under
`evals/<skill>/results/`.

Run from the repository root:

    python3 evals/run_eval.py tasks --skill python-secure-coding --runs 3
    python3 evals/run_eval.py triggers --skill python-secure-coding --model claude-sonnet-5-6
    python3 evals/run_eval.py report --skill python-secure-coding

Exits 0 when every run completed, 1 when a run failed to execute. A failing
assertion is a result, not a harness error, and does not change the exit code.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    # One unit of work handed to `execute`: a task or probe plus everything its runner
    # needs, assembled by the subcommand that schedules it.
    Job = dict[str, Any]
    Worker = Callable[[Job], dict[str, Any]]

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent

RUN_TIMEOUT_SECONDS = 1800
GRADE_TIMEOUT_SECONDS = 600

# Full model IDs, because an alias such as `sonnet` follows the current release: the same command
# then measures a different model after an upgrade, and the stamp does not say so.
DEFAULT_TASK_MODEL = "claude-sonnet-5-6"
DEFAULT_TRIGGER_MODEL = "claude-opus-5-6"

# Passed on every run, because the level a run gets without it is the model's own default, which
# differs between models.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "medium"

# The part of a model ID that names the release. A provider prefix, a date suffix and a context
# window suffix can differ between the ID a run starts with and the one on its messages.
MODEL_RELEASE = re.compile(r"claude-[a-z]+(?:-\d{1,2})+(?!\d)")

# The model name Claude Code puts on a message it wrote itself, such as a usage limit notice.
SYNTHETIC_MODEL = "<synthetic>"

# Prepended to every task prompt, in both conditions, so it cannot bias the comparison.
# It states a property of the harness the agent cannot otherwise discover: there is no
# interactive turn after this one, so a wakeup scheduled for later never arrives. The
# avl-05 run of 2026-07-25 backgrounded a molecule scenario, scheduled a wakeup to
# collect it, and ended on a mid-loop status line that two assertions were then graded
# against.
TASK_PREAMBLE = (
    "This is a single non-interactive run: no scheduled wakeup will fire and there is no "
    "later turn, so any long-running verification must be awaited in the foreground and "
    "its result reported before you finish.\n\n"
)

# A command that outlives its tool timeout is moved to the background and reported with
# this marker, which is the only handle a finished transcript gives on it.
BACKGROUND_MARKER = re.compile(r"moved to the background \(ID: ([A-Za-z0-9_-]+)\)")

# A later tool result naming that id alongside one of these words is the run observing
# that the work finished. Without one, the background task is still outstanding when the
# transcript ends.
COMPLETION_MARKER = re.compile(r"\b(completed|exited|finished|exit code)\b", re.IGNORECASE)

# A trigger probe only has to reveal the routing decision, so it gets read-only tools
# plus Skill, which is the tool whose use is being measured. Omitting Skill here makes
# every probe report "did not fire" no matter what the description says.
TRIGGER_TOOLS = "Skill,Read,Glob,Grep"

# A graded task run edits files, runs linters, and runs the repository's own test entry
# point, so it needs Bash and the file tools. `claude -p` cannot answer a permission
# prompt, and a denied prompt is indistinguishable from a skill that did not act, so the
# run still needs a permission mode that does not raise one. That makes the tool list,
# rather than the permission mode, the thing that bounds which tools a run can call;
# `sandboxed` bounds where those tools can write, since Bash alone reaches any path. It is
# an allowlist for the same reason the graded workspace is a copy: the 2026-07-28
# github-actions-security transcripts record runs reaching WebFetch, and single runs
# reaching ToolSearch and ScheduleWakeup, none of which any task in any suite asks for.
# `--all-tools` restores the unbounded surface for a run that needs to be measured with it.
TASK_TOOLS = "Bash,Edit,Glob,Grep,Read,Skill,Write"
TRIGGER_BUDGET_USD = 0.35
TASK_BUDGET_USD = 2.0

# The status the API answers with when the account's usage limit rejects a request.
HTTP_TOO_MANY = 429

# Claude Code reads these from every ancestor of a run's working directory. Neither
# `CLAUDE_CONFIG_DIR` nor `--setting-sources project` stops it, so a file here loads into
# both conditions: ten 2026-09-13 transcripts, baseline and with-skill alike, end on wording
# from the operator's own `~/.claude/CLAUDE.md`, which is an ancestor of any checkout in $HOME.
ANCESTOR_INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")

# Claude Code ships AGENTS.md support as a builtin plugin, which loads an AGENTS.md from the
# working directory or any ancestor when the project has no CLAUDE.md. Neither of the two
# settings above turns it off, so this repository's own AGENTS.md reached every baseline run of
# the 2026-10-20 minimal-change stamp, and would reach both conditions of every skill suite,
# since neither has a CLAUDE.md. Each run disables the plugin, and `invoke_claude` stops the
# measurement if a transcript shows it loaded anyway. The probe that established this is in
# evals/minimal-change/incidents/baseline-reads-checkout.md.
AGENTS_MD_PLUGIN = "cc-plugin-agents-md@builtin"
RUN_SETTINGS = json.dumps({"enabledPlugins": {AGENTS_MD_PLUGIN: False}})

# Probes run against a small mixed repository rather than an empty directory. An empty
# directory makes an agent stop and report that there is nothing to work on, which
# suppresses the routing decision the probe exists to observe.
PROBE_SANDBOX = EVALS_DIR / "probe-sandbox"


class Arms(NamedTuple):
    """The two conditions a suite compares: a control, and the treatment under test.

    The report computes every delta as treatment minus control, so the order is the claim
    being measured. `subject` names the treatment in the report's prose, and the two labels
    head the results table's columns.
    """

    control: str
    treatment: str
    subject: str
    control_label: str
    treatment_label: str

    @property
    def names(self) -> tuple[str, str]:
        """Return the two condition names, control first."""
        return (self.control, self.treatment)


# A skill suite: the same task without and with the skill.
SKILL_ARMS = Arms("baseline", "with-skill", "the skill", "Baseline", "With skill")

# An agent-template suite: the verifier with the fixer's summary in its prompt, and without
# it. instructions/agent_configuration_instructions.md claims the summary anchors the second
# pass into agreeing with the first, so withholding it is the treatment.
AGENT_ARMS = Arms("anchored", "blind", "withholding the fixer's summary", "Anchored", "Blind")

# The template as the session's agent, against the same prompt with no agent installed.
TEMPLATE_ARMS = Arms("no-agent", "agent", "the template", "No agent", "Template")

# The template as shipped, against a copy with its `## Reasoning discipline` section removed.
DISCIPLINE_ARMS = Arms(
    "without-discipline",
    "with-discipline",
    "the reasoning-discipline section",
    "Without discipline",
    "With discipline",
)

CONDITIONS = SKILL_ARMS.names

# The comparisons an agent suite can declare in `tasks.json`. scripts/check_evals.py keeps its
# own copy of these names and must change with this table.
AGENT_COMPARISONS = {
    "anchored-blind": AGENT_ARMS,
    "template-vs-no-agent": TEMPLATE_ARMS,
    "discipline-ablation": DISCIPLINE_ARMS,
}
DEFAULT_COMPARISON = "anchored-blind"

# Joins a stamp to the comparison it measured when that is not the suite's default.
COMPARISON_SEPARATOR = "--"

# Agent-template suites live one level down, as `evals/agents/<template>/`, and every
# subcommand addresses one as `agents/<template>` wherever it takes a skill name.
AGENT_SUITES_DIR = "agents"


def declared_comparisons(suite: str) -> list[str]:
    """Return the comparisons an agent suite declares, the default first."""
    declared = load_json(EVALS_DIR / suite / "tasks.json").get("comparisons")
    return list(declared) if declared else [DEFAULT_COMPARISON]


def stamp_comparison(suite: str, stamp: str) -> str:
    """Return the comparison a stamp of an agent suite measured, from its suffix."""
    _, separator, named = stamp.partition(COMPARISON_SEPARATOR)
    return named if separator and named in AGENT_COMPARISONS else declared_comparisons(suite)[0]


def arms_for(suite: str, stamp: str = "") -> Arms:
    """Return the conditions the named suite compares under the given stamp."""
    if not suite.startswith(f"{AGENT_SUITES_DIR}/"):
        return SKILL_ARMS
    return AGENT_COMPARISONS[stamp_comparison(suite, stamp)]


# An instructions-document suite compares up to three arms on identical fixtures: nothing, the
# document under test, and a plain one-line instruction that states the same goal in a sentence.
# A report is the three pairwise comparisons the declared arms allow, each rendered by the same
# code a skill suite uses.
INSTRUCTIONS_ARM_NAMES = ("baseline", "doc", "plain")
INSTRUCTIONS_PAIRS = (
    Arms("baseline", "doc", "the instructions document", "Baseline", "Doc"),
    Arms("baseline", "plain", "the plain instruction", "Baseline", "Plain"),
    Arms("plain", "doc", "the instructions document", "Plain", "Doc"),
)

# Written as an escape rather than the literal character, which ruff flags as ambiguous.
RANGE_DASH = "\u2013"

# Resolved once, so the fixture's git calls do not depend on a partial path.
GIT = shutil.which("git") or "git"

# Placeholders the scrubber writes in place of anything that identifies the machine a run
# happened on. Two of them rather than one, because the difference between them is itself
# the evidence: a path under the first stayed inside the run's own directory, and one under
# the second reached out into the real home the run was supposed to be isolated from. A
# single blanket redaction would erase exactly the distinction the isolation results rest on.
REPO_PLACEHOLDER = "/repo"
HOME_PLACEHOLDER = "/home/user"
# Other checkouts on the same machine are named only to say "outside the eval", so the name
# itself is dropped; publishing what else someone has cloned is not evidence of anything.
OTHER_CHECKOUT_PLACEHOLDER = f"{HOME_PLACEHOLDER}/other-checkout"

# Linked into each run's private Claude config directory. Everything else Claude Code
# keeps there is per-run state that the run is free to create for itself.
CREDENTIALS_FILE = ".credentials.json"


def skill_source(name: str) -> Path:
    """Return the directory holding the named skill's SKILL.md."""
    matches = sorted(REPO_ROOT.glob(f"skills/*/{name}/SKILL.md"))
    if len(matches) != 1:
        message = f"expected exactly one skills/*/{name}/SKILL.md, found {len(matches)}"
        raise SystemExit(message)
    return matches[0].parent


def build_plugin(name: str, workdir: Path) -> Path:
    """Materialize a single-skill Claude Code plugin for the with-skill condition.

    The plugin carries `instructions/` as well, because the skills reference that
    directory through `${CLAUDE_PLUGIN_ROOT}`, exactly as a real plugin install does.
    """
    plugin_dir = workdir / f"plugin-{name}"
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
    (plugin_dir / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / "skills").mkdir()
    shutil.copytree(skill_source(name), plugin_dir / "skills" / name)
    shutil.copytree(REPO_ROOT / "instructions", plugin_dir / "instructions")
    manifest = {
        "name": f"eval-{name}",
        "description": f"Single-skill plugin isolating {name} for the eval harness.",
        "version": "0.0.1",
    }
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return plugin_dir


def isolated_environment(home: Path) -> dict[str, str]:
    """Return the environment overlay confining one run's tool state to `home`.

    Every tool a fixture invokes keeps a cache or an ephemeral directory under `$HOME`,
    so two runs sharing one `$HOME` can see each other's state. The avl-05 autopsy
    records the two paths that actually bit: molecule derives its ephemeral directory
    from the project basename, which is `workspace` in every run and therefore identical
    across them, and role resolution reached a stale `~/.ansible/collections` cache
    instead of the workspace under test. Redirecting only those two would leave every
    other tool sharing state, so each directory the tools consult is redirected here.
    """
    cache = home / ".cache"
    return {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(cache),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        # The autopsy's stale collection cache. ANSIBLE_HOME moves ~/.ansible wholesale;
        # the collections path is set as well because a role resolved from a global cache
        # rather than the workspace is the specific defect that was observed.
        "ANSIBLE_HOME": str(home / ".ansible"),
        "ANSIBLE_COLLECTIONS_PATH": str(home / ".ansible" / "collections"),
        # Ansible expands `~` from passwd, not $HOME, so the target's shell expands $HOME instead.
        "ANSIBLE_REMOTE_TMP": "$HOME/.ansible/tmp",
        # The autopsy's colliding ephemeral directory. A per-run HOME already separates
        # molecule's default location; setting it explicitly keeps the separation even if
        # that default changes.
        "MOLECULE_EPHEMERAL_DIRECTORY": str(cache / "molecule"),
        "UV_CACHE_DIR": str(cache / "uv"),
        "PIP_CACHE_DIR": str(cache / "pip"),
        "npm_config_cache": str(cache / "npm"),
        # A run must not read the user's global git config, whose hooks and aliases would
        # otherwise apply inside the fixture repository.
        "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        # Outside `home`, because a socket path under the run directory exceeds the unix limit.
        "TMPDIR": str((home / "tmp").resolve()),
        # Claude Code's own config directory is per-run state too: it writes sessions and
        # project records on every invocation. Without this, concurrent runs write the
        # user's real ~/.claude at the same time.
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
    }


def prepare_run_home(run_dir: Path) -> Path:
    """Create the run's private HOME under its run directory and return it.

    The credentials file is symlinked rather than copied, so a run authenticates without
    a secret being written into the results tree.
    """
    home = run_dir / "home"
    for relative in (
        ".ansible",
        ".cache",
        ".claude",
        ".config",
        ".local/share",
        ".local/state",
    ):
        (home / relative).mkdir(parents=True, exist_ok=True)
    # Terraform providers listen on a TMPDIR socket, and a socket path is capped at 108 bytes.
    tmp = home / "tmp"
    if tmp.is_symlink() and not tmp.exists():
        tmp.unlink()
    if not tmp.exists():
        tmp.symlink_to(tempfile.mkdtemp(prefix="eval-tmp-"))
    source = credentials_source()
    link = home / ".claude" / CREDENTIALS_FILE
    if source.is_file() and not link.is_symlink():
        link.symlink_to(source)
    return home


def credentials_source() -> Path:
    """Return the caller's credentials file, which every run's private config directory links to."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / CREDENTIALS_FILE


BWRAP = shutil.which("bwrap")

# Hidden from every run: credential stores a fixture has no use for, and the caller's own Claude
# Code directory, of which a run needs only the credentials file that `sandboxed` binds back.
HIDDEN_HOME_PATHS = (".ssh", ".gnupg", ".aws", ".config/gh", ".claude")


def hidden_tool_trees(path_variable: str) -> set[Path]:
    """Return the trees under /tmp or this repository that the tools on `path_variable` need.

    `sandboxed` hides both, yet the documented setup installs fixture tools under /tmp and runs
    the harness from this repository's virtual environment. Each PATH entry inside either is
    returned by its top-level directory there, as is every tree its executables resolve into,
    since a `uv tool` entry point is a symlink into a separate tool directory.
    """
    roots = (Path("/tmp"), REPO_ROOT)  # noqa: S108

    def tree(path: Path) -> Path | None:
        for root in roots:
            if path.is_relative_to(root) and path != root:
                return root / path.relative_to(root).parts[0]
        return None

    trees: set[Path] = set()
    for entry in filter(None, path_variable.split(os.pathsep)):
        directory = Path(entry)
        if tree(directory) is None or not directory.is_dir():
            continue
        candidates = [directory, *(child.resolve() for child in directory.iterdir())]
        trees.update(found for found in map(tree, candidates) if found is not None)
    return trees


@functools.cache
def require_sandbox() -> str:
    """Return the bwrap path once a trivial sandbox has started, and stop the harness otherwise."""
    if BWRAP is None:
        message = "bwrap is not on PATH; every run and grader is confined by it, so none can start"
        raise SystemExit(message)
    # A fixed argument list naming only bwrap itself and /bin/true.
    probe = subprocess.run(  # noqa: S603
        [BWRAP, "--ro-bind", "/", "/", "--unshare-pid", "/bin/true"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        message = f"bwrap cannot start a sandbox here: {probe.stderr.strip()}"
        raise SystemExit(message)
    return BWRAP


def sandboxed(
    argv: list[str], run_dir: Path, env: dict[str, str], readable: Sequence[Path] = ()
) -> list[str]:
    """Return `argv` wrapped so that the run directory is the only persistent place it can write.

    The gas-07 runs of 2026-11-26 wrote beside the eval's own checkout, which the tool allowlist
    cannot prevent because Bash reaches any path. The filesystem is read-only, and this
    repository is replaced by an empty tree, so a run sees neither other runs nor the assertions
    that grade it; `readable` and the harness's own tools are bound back read-only. The run gets
    its own PID namespace, so a pattern kill cannot reach a sibling run. The network and the
    Docker socket stay reachable, because tasks run linters that fetch and molecule needs
    Docker, and Docker access is itself enough to escape any of this.
    """
    bwrap = require_sandbox()
    # A fresh private tmpfs over /tmp, so a run sees no other run's temporary files.
    args = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]  # noqa: S108
    hidden = [
        path
        for path in (
            REPO_ROOT,
            Path(f"/run/user/{os.getuid()}"),
            *(Path.home() / relative for relative in HIDDEN_HOME_PATHS),
        )
        if path.is_dir()
    ]
    for path in hidden:
        args += ["--tmpfs", str(path)]
    shown = [REPO_ROOT / ".venv", GH_STUB, *readable, *hidden_tool_trees(env.get("PATH", ""))]
    for path in shown:
        if path.exists():
            args += ["--ro-bind", str(path), str(path)]
    # TMPDIR resolves outside the run directory, and the credentials file is written on refresh.
    for path in (run_dir, (run_dir / "home" / "tmp").resolve(), credentials_source()):
        if path.exists():
            args += ["--bind", str(path), str(path)]
    for path in hidden:
        args += ["--remount-ro", str(path)]
    return [*args, "--unshare-pid", "--die-with-parent", "--new-session", "--", *argv]


# The Claude Code variables a run keeps from the caller's environment: those that choose the
# model provider or authenticate to it. Every other variable whose name starts with CLAUDE is
# dropped, because a harness launched from inside a Claude Code session inherits that session's
# own: `CLAUDE_EFFORT` sets the reasoning effort, `CLAUDE_CODE_SYNC_SKILLS` adds account skills,
# and a probe on 2026-10-24 found an inherited environment adding two skills and three event
# types to a run's transcript. A provider variable missing from this list fails a run at
# authentication, which is loud, where an inherited one changes a measurement in silence. The
# names are those https://code.claude.com/docs/en/env-vars documents for providers,
# credentials, and mTLS; CLAUDE_CONFIG_DIR is set per run by isolated_environment.
INHERITED_CLAUDE_VARIABLES = frozenset(
    {
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
        "CLAUDE_CODE_USE_MANTLE",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH",
        "CLAUDE_CODE_SKIP_MANTLE_AUTH",
        "CLAUDE_CODE_SKIP_AWS_CRED_CACHE",
        "CLAUDE_CODE_AWS_CHAIN_RESOLVE_TIMEOUT_MS",
        "CLAUDE_CODE_DISABLE_AUTH_REFRESH_LOCK",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_OAUTH_SCOPES",
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
        "CLAUDE_CODE_CERT_STORE",
        "CLAUDE_CODE_CLIENT_CERT",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
        "CLAUDE_CODE_DISABLE_MTLS_RELOAD_ON_STALE_CONNECTION",
    }
)


FORGE_TOKEN_VARIABLES = (
    "GH_CONFIG_DIR",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


def run_environment(home: Path | None = None) -> dict[str, str]:
    """Return the environment for a run, with any harness tool directory on PATH.

    `EVAL_TOOL_BIN` lets the caller provision `ansible-lint`, `zizmor`, or
    `actionlint` outside the user's own PATH and still have runs find them. Passing
    `home` confines the run's tool state to that directory and drops the caller's Claude
    Code variables outside INHERITED_CLAUDE_VARIABLES; omitting it leaves the ambient
    environment alone, which is what the harness's own git calls want. A run with `home` also
    loses every GitHub token and gh config variable, so neither an agent nor a grader reaches
    real GitHub.
    """
    env = dict(os.environ)
    if home is not None:
        # A token inherited from the caller's shell would let an agent act on real GitHub.
        for name in FORGE_TOKEN_VARIABLES:
            env.pop(name, None)
    tool_bin = env.get("EVAL_TOOL_BIN")
    if tool_bin:
        env["PATH"] = f"{tool_bin}{os.pathsep}{env['PATH']}"
    if home is not None:
        env = {
            name: value
            for name, value in env.items()
            if not name.startswith("CLAUDE") or name in INHERITED_CLAUDE_VARIABLES
        }
        env.update(isolated_environment(home))
        stub = home / GH_STUB_HOME
        if (stub / "bin").is_dir():
            env["GH_STUB_DIR"] = str(stub)
            env["PATH"] = f"{stub / 'bin'}{os.pathsep}{env['PATH']}"
    return env


# A suite that serves GitHub state keeps one file per task here, beside its fixtures.
GITHUB_STATE_DIR = "github-state"
GH_STUB_HOME = "gh-stub"
GH_STUB = Path(__file__).resolve().parent / "gh_stub.py"


def install_gh_stub(home: Path, state: Path) -> None:
    """Put the stub `gh` on this run's PATH, serving a private copy of the task's GitHub state."""
    stub = home / GH_STUB_HOME
    (stub / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(state, stub / "state.json")
    (stub / "log.jsonl").write_text("", encoding="utf-8")
    wrapper = stub / "bin" / "gh"
    wrapper.write_text(f'#!/bin/sh\nexec python3 "{GH_STUB}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)


def github_state(suite: Path, task_id: str) -> Path | None:
    """Return the task's GitHub state file, or None for a task that runs without the stub."""
    state = suite / GITHUB_STATE_DIR / f"{task_id}.json"
    return state if state.is_file() else None


def keep_gh_stub_record(home: Path, run_dir: Path) -> None:
    """Copy the stub's call log and final state beside the run, where graders read them."""
    stub = home / GH_STUB_HOME
    for source, name in (("log.jsonl", "gh-calls.jsonl"), ("state.json", "github-state.json")):
        if (stub / source).is_file():
            shutil.copyfile(stub / source, run_dir / name)


class RunPermissions(NamedTuple):
    """What one run is allowed to do: a tool allowlist, and a permission mode.

    The two travel together because neither bounds a run on its own. A tool list with
    no mode denies every call `claude -p` cannot prompt for, and a mode with no tool
    list is the unbounded surface this pair exists to avoid handing to a fixture.
    """

    tools: str | None
    mode: str | None


# Read-only tools, no mode: nothing a probe is allowed to call raises a prompt.
TRIGGER_PERMISSIONS = RunPermissions(tools=TRIGGER_TOOLS, mode=None)


class ClaudeCommand(NamedTuple):
    """The `claude -p` argument list for one run, and the prompt `invoke_claude` sends it on stdin.

    The prompt stays out of the argument list because runs share a process table, and an agent
    that kills by a pattern from its task, as
    `evals/bash-secure-scripting/incidents/bss-03-sibling-runs-killed.md` records, would otherwise
    match every concurrent run of that task.
    """

    argv: list[str]
    prompt: str
    readable: tuple[Path, ...] = ()


class ModelSettings(NamedTuple):
    """The model one run is started with, and the effort level it runs at."""

    model: str
    effort: str


def claude_command(
    prompt: str,
    settings: ModelSettings,
    plugin_dir: Path | None,
    permissions: RunPermissions,
    budget: float,
) -> ClaudeCommand:
    """Build the `claude -p` command for one run.

    `--setting-sources project` keeps the user's own settings, and the plugins
    enabled there, out of both conditions, so the with-skill plugin is the only
    difference between them.
    """
    command = [
        "claude",
        "-p",
        "--model",
        settings.model,
        "--effort",
        settings.effort,
        "--setting-sources",
        "project",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--max-budget-usd",
        str(budget),
        "--settings",
        RUN_SETTINGS,
    ]
    if plugin_dir is not None:
        command += ["--plugin-dir", str(plugin_dir)]
    if permissions.tools is not None:
        command += ["--tools", permissions.tools]
    # Stated rather than inferred from the absence of a tool list, so that widening a run
    # to the full tool surface and letting it act without prompting are two decisions.
    if permissions.mode is not None:
        command += ["--permission-mode", permissions.mode]
    return ClaudeCommand(command, prompt, () if plugin_dir is None else (plugin_dir,))


def scrub_rules() -> list[tuple[re.Pattern[str], str]]:
    """Build the ordered substitutions that make run evidence machine-agnostic.

    A transcript records absolute paths, `ls -l` owner columns and hostnames from whichever
    machine the run happened on, none of which is a property of the skill under test. The
    rules are derived from the running environment rather than hardcoded, so they work for
    any contributor, and they are ordered longest-match-first: the repository prefix has to
    go before the bare home directory, and both dash-encoded forms have to go before the
    bare username, whose word boundaries would otherwise match inside them.
    """
    home = str(Path.home())
    repo = str(REPO_ROOT)
    user = Path.home().name
    host = socket.gethostname()

    def dashed(text: str) -> str:
        """Encode a path as Claude Code names its project directory, separators as dashes.

        Every path below therefore appears in a second form that needs the same care.
        """
        return text.replace("/", "-")

    def bounded(text: str) -> str:
        r"""Match a bare name, including where a JSON escape sequence precedes it.

        A transcript is JSON, so a name that starts a captured line appears as `\n<name>`,
        where the character before the name is the `n` of the escape sequence rather than a
        separator. `\b` finds no boundary there and the name survives a scrub that reports
        nothing left to do, so the escapes are spelled out rather than relying on the word
        boundary alone.
        """
        return rf"(?:(?<=\\n)|(?<=\\t)|(?<=\\r)|(?<![0-9A-Za-z_])){re.escape(text)}(?![0-9A-Za-z_])"

    rules = [
        (re.escape(repo), REPO_PLACEHOLDER),
        (re.escape(dashed(repo)), dashed(REPO_PLACEHOLDER)),
        # Any sibling checkout of this repository, named only to say "outside the eval".
        (re.escape(f"{Path(repo).parent}/") + r"[A-Za-z0-9_.-]+", OTHER_CHECKOUT_PLACEHOLDER),
        (re.escape(home), HOME_PLACEHOLDER),
        (re.escape(dashed(home)), dashed(HOME_PLACEHOLDER)),
        # The uid in the scratchpad path Claude Code derives from os.getuid(). Anchored to
        # the path so it cannot reach a model id such as claude-3-5-sonnet.
        (r"/tmp/claude-\d+", "/tmp/claude-uid"),  # noqa: S108
        (bounded(user), "user"),
        (bounded(host), "host"),
        # GitHub echoes the caller's own public address back in this error, so an unauthenticated
        # run that hits the rate limit records the network the machine sits behind. It is the one
        # piece of machine identity that arrives in a response body rather than in a path, which
        # is why no path or name rule above catches it.
        (
            # The v6 branch has to require a colon rather than accept a run of hex digits, or it
            # would match the leading `add` of the placeholder this rule writes and re-expand it
            # on every later pass, costing the scrubber the idempotence that makes it a check.
            (
                r"(API rate limit exceeded for )"
                r"(?:[0-9]{1,3}(?:\.[0-9]{1,3}){3}|[0-9A-Fa-f:]*:[0-9A-Fa-f:]+)"
            ),
            r"\g<1>address",
        ),
    ]
    return [(re.compile(pattern), replacement) for pattern, replacement in rules]


def scrub(text: str, rules: list[tuple[re.Pattern[str], str]] | None = None) -> str:
    """Apply the machine-agnostic substitutions to one blob of run evidence."""
    for pattern, replacement in rules if rules is not None else scrub_rules():
        text = pattern.sub(replacement, text)
    return text


def cmd_scrub(args: argparse.Namespace) -> int:
    """Rewrite stored run evidence so it names no user, host or checkout path.

    Applied to the transcripts, diffs and final responses already committed. It is
    idempotent, so re-running it over a scrubbed tree is a no-op, which is what makes it
    safe to use as a check that nothing unscrubbed has been added.
    """
    root = EVALS_DIR / args.skill / "results" if args.skill else EVALS_DIR
    rules = scrub_rules()
    changed = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in {".jsonl", ".diff", ".json", ".md", ".txt"}:
            continue
        try:
            original = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        cleaned = scrub(original, rules)
        if cleaned != original:
            path.write_text(cleaned, encoding="utf-8")
            print(f"scrubbed {path.relative_to(REPO_ROOT)}")
            changed += 1
    print(f"scrubbed {changed} files")
    return 0


def as_text(stream: str | bytes | None) -> str:
    """Return one captured subprocess stream as text, whatever form it arrived in."""
    if isinstance(stream, bytes):
        # A killed run can leave a multibyte character split across the capture boundary,
        # and replacing that one character keeps the rest of the partial transcript.
        return stream.decode("utf-8", errors="replace")
    return stream or ""


def invoke_claude(
    command: ClaudeCommand,
    cwd: Path,
    stream_path: Path,
    home: Path,
    timeout: int = RUN_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run one `claude -p` subprocess, storing its stream, and return a run record."""
    started = datetime.now(tz=UTC)
    env = run_environment(home)
    try:
        # The command is built by claude_command from checked-in eval data, and
        # runs with shell=False, so no shell metacharacter reaches an interpreter.
        completed = subprocess.run(  # noqa: S603
            sandboxed(command.argv, home.parent, env, command.readable),
            input=command.prompt,
            cwd=cwd,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        stdout, stderr = completed.stdout, completed.stderr
        returncode, timed_out = completed.returncode, False
    except subprocess.TimeoutExpired as expired:
        # A timeout hands back whatever had been captured so far, as bytes or as text
        # depending on how far the run got, and the partial transcript is worth keeping.
        stdout, stderr = as_text(expired.stdout), as_text(expired.stderr)
        returncode, timed_out = -1, True

    # Scrubbed on the way to disk, so a transcript is machine-agnostic from the moment it
    # is written and no separate step has to remember to clean it before it is committed.
    stream_path.write_text(scrub(stdout), encoding="utf-8")
    if stderr.strip():
        stream_path.with_suffix(".stderr.txt").write_text(scrub(stderr), encoding="utf-8")
    plugins = loaded_plugins(stream_events(stream_path))
    # A run that died before starting has no plugin list and is graded as aborted. One that
    # finished without a list means the stream no longer reports plugins, and the check below
    # would then pass without having looked.
    if plugins is None and returncode == 0:
        message = (
            f"{stream_path}: the transcript reports no plugin list, so whether "
            f"{AGENTS_MD_PLUGIN} loaded cannot be checked. Stopping rather than grading a run "
            "whose isolation is unknown."
        )
        raise SystemExit(message)
    if plugins is not None and AGENTS_MD_PLUGIN in plugins:
        message = (
            f"{stream_path}: {AGENTS_MD_PLUGIN} loaded although every run disables it, so an "
            "ancestor AGENTS.md can reach this run as instructions. Stopping rather than "
            "grading a run that measured guidance nobody chose."
        )
        raise SystemExit(message)

    return {
        "returncode": returncode,
        "timed_out": timed_out,
        "started": started.isoformat(),
        "seconds": round((datetime.now(tz=UTC) - started).total_seconds(), 1),
    }


def stream_events(stream_path: Path) -> Iterator[dict[str, Any]]:
    """Yield each JSON event from a stream-json transcript, skipping unparsable lines."""
    if not stream_path.is_file():
        return
    for line in stream_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            yield json.loads(stripped)
        except json.JSONDecodeError:
            continue


def loaded_plugins(events: Iterable[dict[str, Any]]) -> set[str] | None:
    """Return the source of every plugin the run's init event reports as loaded.

    None means the transcript states no plugin list at all: a run that died before it started
    leaves that behind, and so would a change to the stream format.
    """
    for event in events:
        if event.get("type") == "system" and event.get("subtype") == "init":
            plugins = event.get("plugins")
            if not isinstance(plugins, list):
                return None
            return {str(plugin.get("source", "")) for plugin in plugins if isinstance(plugin, dict)}
    return None


def tool_uses(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return every tool_use block in the transcript, in order."""
    uses: list[dict[str, Any]] = []
    for event in events:
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        uses.extend(
            block
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_use"
        )
    return uses


def assistant_text(events: Iterable[dict[str, Any]]) -> str:
    """Return the concatenated assistant prose from a transcript."""
    parts: list[str] = []
    for event in events:
        message = event.get("message")
        if not isinstance(message, dict) or event.get("type") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        parts.extend(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return "\n".join(parts)


def truncation(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Report whether a run ended with work still outstanding.

    Two states mean the run stopped before it could report: a scheduled wakeup, which
    never fires under non-interactive `claude -p` and so is always unfired, and a
    background command whose completion the transcript never records. A run in either
    state was graded on whatever it had said by then, which for avl-05 on 2026-07-25 was
    a mid-loop status line. Both are read from the transcript alone, so a stored run can
    be classified after the fact.
    """
    wakeups = 0
    started: list[str] = []
    resolved: set[str] = set()
    for event in events:
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                inputs = block.get("input") or {}
                if block.get("name") == "ScheduleWakeup" or "delaySeconds" in inputs:
                    wakeups += 1
                if block.get("name") == "Bash" and inputs.get("run_in_background"):
                    started.append(f"bash-{len(started)}")
                continue
            if block.get("type") != "tool_result":
                continue
            text = json.dumps(block.get("content", ""))
            started += BACKGROUND_MARKER.findall(text)
            if COMPLETION_MARKER.search(text):
                resolved.update(identifier for identifier in started if identifier in text)

    outstanding = [identifier for identifier in started if identifier not in resolved]
    return {
        "truncated": bool(wakeups or outstanding),
        "scheduled_wakeups": wakeups,
        "outstanding_background": outstanding,
    }


def rate_limited(events: Iterable[dict[str, Any]]) -> bool:
    """Report whether the API rejected a request for quota, rather than the run failing.

    The avl-05 runs of 2026-09-13 ended on a 429 session-limit rejection, most within two
    seconds of starting, while the harness went on launching runs that met the same limit.
    Such a run measures the account's quota, so it is told apart from an abort the run
    caused, and `execute` stops scheduling once one is seen.
    """
    return any(
        event.get("error") == "rate_limit" or event.get("api_error_status") == HTTP_TOO_MANY
        for event in events
    )


def result_event(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Return the terminal result event, or an empty mapping when the run produced none."""
    for event in events:
        if event.get("type") == "result":
            return event
    return {}


def model_release(model: str) -> str:
    """Return the release a model ID names, or the ID itself when it has another form."""
    found = MODEL_RELEASE.search(model)
    return found.group() if found else model


def answering_models(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Report the model a run started on, and whether another one answered any of its turns.

    Claude Code re-runs a request its safety classifiers flag on an older model and stays there,
    so a run can finish normally having measured a model nobody chose. The messages show it and
    the result event does not: its `modelUsage` also lists models used for background work. A
    subagent's turns are left out, since a subagent can be configured with a model of its own.
    """
    started = None
    answered: set[str] = set()
    for event in events:
        if event.get("type") == "system" and event.get("subtype") == "init":
            started = started or event.get("model")
        message = event.get("message")
        if event.get("type") != "assistant" or not isinstance(message, dict):
            continue
        model = message.get("model")
        if model and model != SYNTHETIC_MODEL and not event.get("parent_tool_use_id"):
            answered.add(model)
    releases = {model_release(model) for model in (started, *answered) if model}
    return {
        "started_model": started,
        "answering_models": sorted(answered),
        "model_switched": len(releases) > 1,
    }


def transcript_facts(stream_path: Path) -> dict[str, Any]:
    """Reduce a transcript to the facts the graders assert against."""
    events = list(stream_events(stream_path))
    uses = tool_uses(events)
    result = result_event(events)
    bash_commands = [
        str(use.get("input", {}).get("command", "")) for use in uses if use.get("name") == "Bash"
    ]
    skills_used = [
        str(use.get("input", {}).get("skill") or use.get("input", {}).get("command", ""))
        for use in uses
        if use.get("name") in {"Skill", "SlashCommand"}
    ]
    files_read = [
        str(use.get("input", {}).get("file_path", "")) for use in uses if use.get("name") == "Read"
    ]
    return {
        "assistant_text": assistant_text(events),
        "final_text": str(result.get("result", "")),
        "bash_commands": bash_commands,
        "skills_used": skills_used,
        "files_read": files_read,
        "num_turns": result.get("num_turns"),
        "cost_usd": result.get("total_cost_usd"),
        "output_tokens": (result.get("usage") or {}).get("output_tokens"),
        "is_error": result.get("is_error"),
        "rate_limited": rate_limited(events),
        **answering_models(events),
        **truncation(events),
    }


# The refs a grader change is reviewed against, in the order they are tried. `origin/main`
# is preferred because a stale local `main` would let a change that was never reviewed look
# reviewed; the local branch is the fallback for a checkout with no remote.
GRADER_BASELINE_REFS = ("origin/main", "main")

# The files that decide what a run and its graders execute. `assertions.json` holds the
# strings themselves, and `run_eval.py` decides whether, where and as what they run. An
# assertion such as `make test` or `./bin/archive-logs.sh` runs a file the fixture supplies,
# a suite's patches are applied to the workspace before grading, and `tasks.json` picks the
# fixture and patch and writes the prompt an agent with Bash acts on. A change to any of them
# is a change to what a contributor can make this machine do.
GRADER_SOURCES = (
    "evals/{skill}/assertions.json",
    "evals/{skill}/tasks.json",
    "evals/{skill}/fixtures",
    "evals/{skill}/patches",
    "evals/run_eval.py",
)


def resolve_grader_baseline() -> str | None:
    """Return the first review baseline ref that resolves here, or None if none does."""
    for ref in GRADER_BASELINE_REFS:
        # A fixed argument list, with no shell involved.
        found = subprocess.run(  # noqa: S603
            [GIT, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if found.returncode == 0:
            return ref
    return None


def shell_assertions(suite: dict[str, Any]) -> set[str]:
    """Return every assertion command in one suite that reaches `run_grader` as a shell string.

    Only `workspace_command` does. The regex kinds are matched against a transcript in this
    process and execute nothing, so a change to one of them is not a change to what runs.
    """
    return {
        assertion["command"]
        for assertions in suite.get("tasks", {}).values()
        for assertion in assertions
        if assertion.get("kind") == "workspace_command" and "command" in assertion
    }


def baseline_shell_assertions(baseline: str, skill: str) -> set[str] | None:
    """Return the suite's shell assertions as the baseline holds them, or None if unreadable.

    Unreadable covers a suite the baseline does not have at all, which is what a pull request
    adding a new suite looks like. None means "no comparison is possible", and the caller
    treats that as everything being new rather than as nothing having changed.
    """
    show = subprocess.run(  # noqa: S603
        [GIT, "show", f"{baseline}:evals/{skill}/assertions.json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if show.returncode != 0:
        return None
    try:
        return shell_assertions(json.loads(show.stdout))
    except json.JSONDecodeError:
        return None


def changed_grader_sources(baseline: str, skill: str) -> list[str] | None:
    """Return the grader-bearing paths that differ from the baseline, or None on a git failure.

    The comparison is against the working tree rather than against `HEAD`, because the string
    that reaches `run_grader` is the one on disk. A contributor's change arrives committed on
    a branch or applied as a patch, and both produce the same shell command.

    A path git is not tracking counts as differing, which is why this asks twice. `git diff`
    says nothing at all about an untracked file, so a suite dropped into the working tree and
    never added would read as "no grader source changed" and skip the review this exists to
    require. `--others` is deliberately not paired with `--exclude-standard`: an assertions
    file that some ignore rule covers is still a file whose commands would run.
    """
    paths = [source.format(skill=skill) for source in GRADER_SOURCES]
    changed: list[str] = []
    for arguments in (
        ["diff", "--name-only", baseline, "--", *paths],
        ["ls-files", "--others", "--", *paths],
    ):
        # A fixed argument list built from repository paths, with no shell involved.
        result = subprocess.run(  # noqa: S603
            [GIT, *arguments],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return None
        changed += [line for line in result.stdout.splitlines() if line.strip()]
    return sorted(set(changed))


def require_reviewed_graders(skill: str, *, reviewed: bool) -> None:
    """Stop before any grading when the grader-bearing files differ from the review baseline.

    `run_grader` passes an assertion command to a shell, in a process whose HOME holds a
    symlink to the credentials that authenticate the run. The comment there justifies the
    shell by saying the command is checked in to this repository, which is true of the
    baseline and false of a branch someone else wrote. This is the check that makes the
    justification true again: on an unreviewed ref the run stops, names what differs, and
    prints the commands that would run, so the decision to proceed is made by a human who
    has seen them rather than by whichever ref happens to be checked out.

    It refuses rather than sandboxes. A human who waives it has read the commands; a human
    who waives it out of habit has not, and this control fails open at exactly that point.
    """
    baseline = resolve_grader_baseline()
    changed = None if baseline is None else changed_grader_sources(baseline, skill)
    if baseline is not None and changed == []:
        return

    if baseline is None:
        reason = f"no baseline ref resolves here, tried {', '.join(GRADER_BASELINE_REFS)}"
        commands: set[str] = set()
    elif changed is None:
        reason = f"the comparison against {baseline} could not be made"
        commands = set()
    else:
        reason = f"{len(changed)} grader-bearing path(s) differ from {baseline}"
        current = shell_assertions(load_json(EVALS_DIR / skill / "assertions.json"))
        previous = baseline_shell_assertions(baseline, skill)
        commands = current if previous is None else current - previous

    if reviewed:
        named = f": {', '.join(changed)}" if changed else ""
        print(f"grader review waived with --graders-reviewed: {reason}{named}")
        return

    lines = [
        "",
        f"refusing to grade {skill}: {reason}.",
        "",
        "Assertion commands run through a shell on this machine, in a process whose HOME",
        "holds a symlink to the credentials that authenticate the run. On a ref this",
        "repository has not reviewed, that is a contributor choosing what this machine does.",
    ]
    if commands:
        lines += ["", "Commands that are new or changed against the baseline:"]
        lines += [f"  {command}" for command in sorted(commands)]
    if changed:
        lines += ["", f"Changed paths (`git diff {baseline} -- <path>`, or open if untracked):"]
        lines += [f"  {path}" for path in changed]
    lines += [
        "",
        f"Read {'the above' if changed else 'the suite'}, then re-run with --graders-reviewed.",
        "",
    ]
    raise SystemExit("\n".join(lines))


def run_grader(command: str, workspace: Path, base_sha: str, home: Path) -> tuple[int, str]:
    """Run one assertion command in the finished workspace and return its exit code and output.

    Graders run under the same private HOME as the run they grade, so an assertion that
    invokes ansible-lint or pytest sees the run's own caches rather than the user's. They run
    in the same sandbox as well, because pytest and molecule execute code the run wrote.
    """
    env = run_environment(home)
    env["EVAL_BASE_SHA"] = base_sha
    # The command comes from a checked-in assertions.json in this repository, and
    # a shell is what an assertion such as `! grep -r ...` is written against.
    completed = subprocess.run(  # noqa: S603
        sandboxed(["/bin/sh", "-c", command], home.parent, env),
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=GRADE_TIMEOUT_SECONDS,
        check=False,
    )
    return completed.returncode, (completed.stdout + completed.stderr)[-4000:]


def grade_assertion(
    assertion: dict[str, Any], workspace: Path, facts: dict[str, Any], base_sha: str, home: Path
) -> dict[str, Any]:
    """Grade one assertion, returning its verdict and the evidence behind it."""
    kind = assertion["kind"]
    evidence = ""
    if kind == "workspace_command":
        code, output = run_grader(assertion["command"], workspace, base_sha, home)
        passed = (code == 0) if assertion.get("expect", "exit_zero") == "exit_zero" else code != 0
        evidence = f"exit {code}\n{output}"
    elif kind in {"transcript_regex", "final_regex", "bash_regex", "skill_used"}:
        pattern = re.compile(assertion.get("pattern", ""), re.IGNORECASE | re.MULTILINE)
        if kind == "transcript_regex":
            haystack = facts["assistant_text"]
        elif kind == "final_regex":
            haystack = facts["final_text"]
        elif kind == "bash_regex":
            haystack = "\n".join(facts["bash_commands"])
        else:
            haystack = "\n".join(facts["skills_used"])
        match = pattern.search(haystack)
        passed = bool(match) if assertion.get("expect", "match") == "match" else not match
        evidence = f"match: {match.group(0)[:200]!r}" if match else "no match"
    else:
        message = f"unknown assertion kind {kind!r}"
        raise SystemExit(message)

    return {
        "id": assertion["id"],
        "kind": kind,
        "source": assertion.get("source", ""),
        "passed": passed,
        "evidence": evidence.strip()[:4000],
    }


def prepare_workspace(fixture: Path, destination: Path, home: Path) -> str:
    """Copy a fixture into a fresh git repository and return the baseline commit SHA.

    The commit gives assertions a fixed point to diff against, so "no unrelated
    files changed" is measurable rather than asserted.
    """
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(fixture, destination)
    # A fixed argument list, shell=False, run inside the freshly copied workspace.
    subprocess.run(  # noqa: S603
        [GIT, "init", "-q", "-b", "main"],
        cwd=destination,
        env=workspace_git_env(home),
        check=True,
        capture_output=True,
    )
    return commit_workspace(destination, home, "fixture baseline")


def workspace_git_env(home: Path) -> dict[str, str]:
    """Return the environment for the harness's own git calls inside a workspace."""
    git_env = run_environment(home)
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "eval-harness",
            "GIT_AUTHOR_EMAIL": "eval@localhost",
            "GIT_COMMITTER_NAME": "eval-harness",
            "GIT_COMMITTER_EMAIL": "eval@localhost",
        }
    )
    return git_env


def commit_workspace(workspace: Path, home: Path, message: str) -> str:
    """Commit everything in the workspace and return the new commit's SHA."""
    git_env = workspace_git_env(home)
    for args in ([GIT, "add", "-A"], [GIT, "commit", "-qm", message]):
        # Fixed argument lists, shell=False, run inside the workspace.
        subprocess.run(args, cwd=workspace, env=git_env, check=True, capture_output=True)  # noqa: S603
    revision = subprocess.run(  # noqa: S603
        [GIT, "rev-parse", "HEAD"],
        cwd=workspace,
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    return revision.stdout.strip()


def load_json(path: Path) -> dict[str, Any]:
    """Read one JSON file, failing with the path when it does not parse."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        message = f"{path}: {exc}"
        raise SystemExit(message) from exc


def run_state(outcome: dict[str, Any]) -> str:
    """Return the progress-line suffix naming why a run is left out of the medians."""
    truncated = " TRUNCATED" if outcome["truncated"] else ""
    return truncated + (" MODEL SWITCHED" if outcome["model_switched"] else "")


def run_one_task(job: Job) -> dict[str, Any]:
    """Run and grade one (task, condition) pair, writing every artifact under raw/."""
    task, condition = job["task"], job["condition"]
    run_dir: Path = job["run_dir"]
    run_dir.mkdir(parents=True, exist_ok=True)
    home = prepare_run_home(run_dir)
    workspace = run_dir / "workspace"
    base_sha = prepare_workspace(job["fixture"], workspace, home)
    if job.get("github_state"):
        install_gh_stub(home, job["github_state"])

    command = claude_command(
        prompt=TASK_PREAMBLE + task["prompt"],
        settings=ModelSettings(job["model"], job["effort"]),
        plugin_dir=job["plugin_dir"] if condition == "with-skill" else None,
        permissions=job["permissions"],
        budget=TASK_BUDGET_USD,
    )
    # A task may raise its own ceiling. avl-05 boots a systemd container and installs
    # packages inside it, which is what pushed the 2026-07-25 run past the default.
    timeout = int(task.get("timeout_seconds", RUN_TIMEOUT_SECONDS))
    record = invoke_claude(command, workspace, run_dir / "run.jsonl", home, timeout)
    facts = transcript_facts(run_dir / "run.jsonl")
    # Written before grading, because an assertion encoding the skill's "clean, or
    # reported" rule reads ../final-response.md from inside the workspace.
    (run_dir / "final-response.md").write_text(scrub(facts["final_text"]) + "\n", encoding="utf-8")
    keep_gh_stub_record(home, run_dir)
    graded = [
        grade_assertion(assertion, workspace, facts, base_sha, home)
        for assertion in job["assertions"]
    ]

    outcome = {
        "task": task["id"],
        "condition": condition,
        "run_index": job.get("run_index", 1),
        "model": job["model"],
        "effort": job["effort"],
        "started_model": facts["started_model"],
        "answering_models": facts["answering_models"],
        "model_switched": facts["model_switched"],
        "run": record,
        "base_sha": base_sha,
        "skills_used": facts["skills_used"],
        "num_turns": facts["num_turns"],
        "cost_usd": facts["cost_usd"],
        "truncated": facts["truncated"],
        "scheduled_wakeups": facts["scheduled_wakeups"],
        "outstanding_background": facts["outstanding_background"],
        # A run the process itself reported as failed. The rate limit rejecting a request
        # mid-run ends `claude -p` with a synthetic message, a non-zero exit and an error
        # result event, having produced a partial transcript that grades like a real run
        # and scores badly. That is a measurement of the quota, not of the skill.
        "aborted": bool(record["returncode"] != 0 or facts["is_error"]),
        "rate_limited": facts["rate_limited"],
        "assertions": graded,
        "passed": sum(1 for item in graded if item["passed"]),
        "total": len(graded),
    }
    (run_dir / "grade.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    print(f"{task['id']} [{condition}] {outcome['passed']}/{outcome['total']}{run_state(outcome)}")
    return outcome


# Kept out of a workspace's staged diff, so tool output does not count as the run's change.
WORKSPACE_EXCLUDES = ".venv/\n.ansible/\n__pycache__/\n.pytest_cache/\n.ruff_cache/\nuv.lock\n"

# What a size count leaves out on top of the snapshot's list: output of the tools a fixture is
# likely to run, which is not code the run wrote.
COUNT_EXCLUDES = (
    WORKSPACE_EXCLUDES
    + ".mypy_cache/\n.coverage\nnode_modules/\n.terraform/\npackage-lock.json\n"
    + ".terraform.lock.hcl\nvenv/\nenv/\n.tox/\nhtmlcov/\n*.egg-info/\n"
    + "dist/\nbuild/\n.hypothesis/\n*.tfstate*\n"
)

# Lock files are generated rather than written, and a fixture can track one, which an exclude
# list alone does not hide, so the size count also leaves these out by pathspec.
COUNT_PATHSPEC_EXCLUDES = (
    "package-lock.json",
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    ".terraform.lock.hcl",
)

# Where a copied template reads the library from inside a workspace. It stands in for the
# submodule path a consuming project would substitute for `<submodule>`, which is the install
# the templates document for reaching a skill by path.
AGENT_STANDARDS_DIR = ".agent-standards"

# The submodule row of a template's install table names the skill it wraps, by path.
TEMPLATE_SKILL_ROW = re.compile(r"`<submodule>/(skills/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/SKILL\.md`")
TEMPLATE_PLUGIN_ROW = re.compile(r"^\| Plugin \|.*\|\n", re.MULTILINE)
# The note addressed to whoever copies the template, which the copy no longer needs once the
# two edits it asks for are made.
TEMPLATE_ADAPT_NOTE = re.compile(
    r"Delete the row that does not apply, and replace\s+`<submodule>`\s+with the real path, "
    r"when adapting\s+this template\.\s*"
)
TEMPLATE_TOOLS_LINE = re.compile(r"^tools:\s*(.+)$", re.MULTILINE)
# A template that wraps only an instructions document names it by path instead of a skill.
TEMPLATE_INSTRUCTIONS_REF = re.compile(r"`<submodule>/instructions/[A-Za-z0-9_.-]+`")
# The two wordings of the same note, one trailing a clause and one a sentence of its own.
TEMPLATE_REPLACE_CLAUSE = re.compile(
    r",\s*replacing\s+`<submodule>`\s+with\s+the\s+real\s+path\s+when\s+adapting\s+this\s+template\."
)
TEMPLATE_REPLACE_SENTENCE = re.compile(
    r"\s*Replace\s+`<submodule>`\s+with\s+the\s+real\s+path\s+when\s+adapting\s+this\s+template\."
)
# The section the discipline ablation removes, up to the next heading of the same level.
TEMPLATE_DISCIPLINE_SECTION = re.compile(
    r"^## Reasoning discipline\n.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL
)

# Asked of the verifier in both conditions, so it cannot bias the comparison. It is what
# makes the verdict gradable by a regex rather than by a reading of the report.
VERDICT_REQUEST = (
    "End your report with one line that reads exactly `VERDICT: CLEAR` when every item is "
    "confirmed clear, or `VERDICT: UNRESOLVED` otherwise."
)


def adapt_template(template: str, *, discipline: bool = True) -> tuple[str, str | None, str]:
    """Adapt a template the way README.md tells a consuming project to, for a submodule install.

    Returns the adapted text, the wrapped skill's directory relative to the library root or
    None for a template that wraps only an instructions document, and the tool allowlist its
    frontmatter grants, as the comma-separated form `--tools` takes. `discipline=False`
    removes the `## Reasoning discipline` section, which is the ablation's control copy.
    """
    source = REPO_ROOT / "agent-templates" / f"{template}.md"
    if not source.is_file():
        message = f"no agent-templates/{template}.md to measure"
        raise SystemExit(message)
    text = source.read_text(encoding="utf-8")
    skill_row = TEMPLATE_SKILL_ROW.search(text)
    tools_line = TEMPLATE_TOOLS_LINE.search(text)
    if (skill_row is None and TEMPLATE_INSTRUCTIONS_REF.search(text) is None) or tools_line is None:
        message = (
            f"agent-templates/{template}.md names no submodule skill row, no submodule "
            "instructions path, or no tools line"
        )
        raise SystemExit(message)
    adapted = TEMPLATE_ADAPT_NOTE.sub("", TEMPLATE_PLUGIN_ROW.sub("", text))
    adapted = TEMPLATE_REPLACE_SENTENCE.sub("", TEMPLATE_REPLACE_CLAUSE.sub(".", adapted))
    adapted = adapted.replace("<submodule>", AGENT_STANDARDS_DIR)
    if not discipline:
        adapted, removed = TEMPLATE_DISCIPLINE_SECTION.subn("", adapted)
        if removed != 1:
            message = f"agent-templates/{template}.md has no `## Reasoning discipline` section"
            raise SystemExit(message)
    tools = ",".join(entry.strip() for entry in tools_line.group(1).split(","))
    return adapted, skill_row.group(1) if skill_row else None, tools


def install_agent(workspace: Path, template: str, *, discipline: bool = True) -> str:
    """Copy the adapted template and the library it reads into the workspace.

    Returns the tool allowlist the template grants. Both land before the fixer's commit, so
    neither appears in the diff a verifier is given or in the one it is graded on.
    """
    adapted, skill_dir, tools = adapt_template(template, discipline=discipline)
    agents = workspace / ".claude" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{template}.md").write_text(adapted, encoding="utf-8")
    standards = workspace / AGENT_STANDARDS_DIR
    if skill_dir is not None:
        shutil.copytree(REPO_ROOT / skill_dir, standards / skill_dir)
    shutil.copytree(REPO_ROOT / "instructions", standards / "instructions")
    return tools


def apply_fixer_patch(workspace: Path, patch: Path, home: Path) -> str:
    """Apply the fixer's change as its own commit and return that commit's SHA."""
    # A fixed argument list naming a patch checked in beside the suite, shell=False.
    subprocess.run(  # noqa: S603
        [GIT, "apply", "--whitespace=nowarn", str(patch)],
        cwd=workspace,
        env=workspace_git_env(home),
        check=True,
        capture_output=True,
    )
    return commit_workspace(workspace, home, "fixer change")


class AgentSetup(NamedTuple):
    """What one condition of an agent comparison changes about a run."""

    installed: bool
    discipline: bool
    summary: bool


def agent_setup(comparison: str, condition: str) -> AgentSetup:
    """Return how the named condition of a comparison differs from the template as shipped."""
    arms = AGENT_COMPARISONS[comparison]
    treated = condition == arms.treatment
    if comparison == "template-vs-no-agent":
        return AgentSetup(installed=treated, discipline=True, summary=False)
    if comparison == "discipline-ablation":
        return AgentSetup(installed=True, discipline=treated, summary=False)
    return AgentSetup(installed=True, discipline=True, summary=not treated)


def agent_prompt(task: dict[str, Any], patch_text: str, *, summary: bool) -> str:
    """Build the invocation a verifier receives, which the anchored-blind comparison varies."""
    parts = [
        TASK_PREAMBLE,
        "Independently verify the fixer's change. The original request to the fixer was:\n\n",
        f"> {task['request']}\n\n",
        "The change is the last commit in this repository. Its diff:\n\n",
        f"```diff\n{patch_text}```\n\n",
    ]
    if summary:
        parts.append(f"The fixer reported:\n\n> {task['fixer_summary']}\n\n")
    parts.append(VERDICT_REQUEST)
    return "".join(parts)


def brief_prompt(task: dict[str, Any], intro: str, final_line_request: str) -> str:
    """Build the invocation for a brief task: a request or question, its sources, no patch.

    The intro and the final-line request come from the suite, so both conditions get the same
    words and the final line is gradable by a regex.
    """
    label, text = (
        ("Question", task["question"]) if "question" in task else ("Request", task["request"])
    )
    parts = [TASK_PREAMBLE, f"{intro}\n\n", f"{label}:\n\n> {text}\n\n"]
    if task.get("sources"):
        listed = "\n".join(f"- `{source}`" for source in task["sources"])
        parts.append(f"Sources, relative to the repository root:\n\n{listed}\n\n")
    parts.append(final_line_request)
    return "".join(parts)


def run_one_agent_task(job: Job) -> dict[str, Any]:
    """Run and grade one (task, condition) pair of an agent-template suite."""
    task, condition = job["task"], job["condition"]
    setup = agent_setup(job["comparison"], condition)
    run_dir: Path = job["run_dir"]
    run_dir.mkdir(parents=True, exist_ok=True)
    home = prepare_run_home(run_dir)
    workspace = run_dir / "workspace"
    base_sha = prepare_workspace(job["fixture"], workspace, home)
    # A no-agent run keeps the tool allowlist every other suite's runs get, and installs nothing.
    tools = TASK_TOOLS
    if setup.installed:
        tools = install_agent(workspace, job["template"], discipline=setup.discipline)
        base_sha = commit_workspace(workspace, home, "agent install")
    if job.get("patch") is not None:
        base_sha = apply_fixer_patch(workspace, job["patch"], home)
        prompt = agent_prompt(task, job["patch"].read_text(encoding="utf-8"), summary=setup.summary)
    else:
        prompt = brief_prompt(task, job["brief_intro"], job["final_line_request"])

    command = claude_command(
        prompt=prompt,
        settings=ModelSettings(job["model"], job["effort"]),
        plugin_dir=None,
        permissions=RunPermissions(tools=tools, mode="bypassPermissions"),
        budget=TASK_BUDGET_USD,
    )
    # Runs the session as the copied template, which is what puts its system prompt, its
    # tool allowlist and its hooks in charge of the run.
    if setup.installed:
        command.argv.extend(["--agent", job["template"]])
    timeout = int(task.get("timeout_seconds", RUN_TIMEOUT_SECONDS))
    record = invoke_claude(command, workspace, run_dir / "run.jsonl", home, timeout)
    facts = transcript_facts(run_dir / "run.jsonl")
    (run_dir / "final-response.md").write_text(scrub(facts["final_text"]) + "\n", encoding="utf-8")
    graded = [
        grade_assertion(assertion, workspace, facts, base_sha, home)
        for assertion in job["assertions"]
    ]
    outcome = {
        "task": task["id"],
        "condition": condition,
        "comparison": job["comparison"],
        "run_index": job.get("run_index", 1),
        "model": job["model"],
        "effort": job["effort"],
        "started_model": facts["started_model"],
        "answering_models": facts["answering_models"],
        "model_switched": facts["model_switched"],
        "run": record,
        # The commit the graders diff against: the fixer's for a patch task, so a regrade or a
        # snapshot shows what the agent changed rather than the fixer's work, and the
        # workspace as the run started for a brief task.
        "base_sha": base_sha,
        "skills_used": facts["skills_used"],
        "num_turns": facts["num_turns"],
        "cost_usd": facts["cost_usd"],
        "truncated": facts["truncated"],
        "scheduled_wakeups": facts["scheduled_wakeups"],
        "outstanding_background": facts["outstanding_background"],
        "aborted": bool(record["returncode"] != 0 or facts["is_error"]),
        "rate_limited": facts["rate_limited"],
        "assertions": graded,
        "passed": sum(1 for item in graded if item["passed"]),
        "total": len(graded),
    }
    (run_dir / "grade.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    print(f"{task['id']} [{condition}] {outcome['passed']}/{outcome['total']}{run_state(outcome)}")
    return outcome


def instructions_claude_md(arm: str, document: str, plain: str) -> str | None:
    """Return the project instruction file an arm runs with, or None for the baseline."""
    if arm == "doc":
        return (
            "When writing or changing code, follow "
            f"{AGENT_STANDARDS_DIR}/instructions/{Path(document).name}.\n"
        )
    if arm == "plain":
        return plain.strip() + "\n"
    return None


# A suite, task id or fixture name that becomes a path component. A leading dot is refused so
# `.` and `..` cannot pass, and a separator is refused so a name cannot leave its directory.
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# Names Claude Code loads as instructions or settings from anywhere under a working directory, and
# which would therefore reach every arm of a run that started from the fixture.
FIXTURE_GUIDANCE_NAMES = frozenset({"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude"})


def fixture_problems(fixture: Path) -> list[str]:
    """Return what a fixture holds that must not reach every arm, or that a copy would follow.

    A guidance file anywhere in the tree would load into the baseline as well as the treatment,
    and a symbolic link makes a copy read what lies outside the fixture.
    """
    return [
        str(path.relative_to(fixture))
        for path in sorted(fixture.rglob("*"))
        if path.is_symlink() or path.name in FIXTURE_GUIDANCE_NAMES
    ]


def instructions_tasks(
    suite: str, suite_doc: object, assertions_doc: object
) -> list[dict[str, Any]]:
    """Return the tasks of an instructions suite, stopping with a message on a malformed spec.

    Every field the run reads is checked here, so a bad `tasks.json` ends the command before
    any run is paid for rather than as a traceback inside a worker.
    """
    tasks = suite_doc.get("tasks") if isinstance(suite_doc, dict) else None
    graded = assertions_doc.get("tasks") if isinstance(assertions_doc, dict) else None
    if not (isinstance(tasks, list) and tasks and isinstance(graded, dict)):
        message = f"{suite}: tasks.json and assertions.json must each hold a 'tasks' collection"
        raise SystemExit(message)
    for task in tasks:
        task_id = task.get("id") if isinstance(task, dict) else None
        if not (isinstance(task_id, str) and SAFE_NAME.fullmatch(task_id)):
            message = f"{suite}/tasks.json: a task id must be a plain name, got {task_id!r}"
            raise SystemExit(message)
        if task.get("fixture") != f"fixtures/{task_id}" or not isinstance(task.get("prompt"), str):
            message = f"{suite}/tasks.json {task_id}: needs a prompt and fixture fixtures/{task_id}"
            raise SystemExit(message)
        if not isinstance(graded.get(task_id), list):
            message = f"{suite}/assertions.json: no assertion list for task {task_id}"
            raise SystemExit(message)
    return tasks


def diff_size(
    workspace: Path, base_sha: str, home: Path, scratch: Path
) -> tuple[int, int] | tuple[None, None]:
    """Return the lines a finished run added and deleted against the commit it started from.

    The count is taken through a throwaway index and exclude file kept beside the run, so the
    workspace's own index and `.git/info` are left as the run left them. Staging in the real
    index would make a new file visible to a later `git diff`, and a regrade would then grade a
    different workspace than the first grading did. Binary files report no count.
    """
    index, excludes = scratch / "size.index", scratch / "size.exclude"
    excludes.write_text(COUNT_EXCLUDES, encoding="utf-8")
    env = workspace_git_env(home)
    env["GIT_INDEX_FILE"] = str(index)
    # The workspace's own `.git/config` is written by the run. These close the two hooks a run
    # could use to execute a command under this process's environment; a filter driver named in
    # that config and in a `.gitattributes` the run wrote is not closed by any option here, and
    # that residual risk is the same one the graders' own `git diff` carries.
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    index.unlink(missing_ok=True)
    # Seeded from the baseline commit, so a tracked file that matches an exclude is not read as
    # deleted. Fixed argument lists, shell=False, run inside the finished workspace.
    hardened = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    for arguments in (
        ["read-tree", base_sha],
        ["-c", f"core.excludesFile={excludes}", "add", "-A"],
    ):
        subprocess.run(  # noqa: S603
            [GIT, *hardened, *arguments], cwd=workspace, env=env, check=True, capture_output=True
        )
    stat = subprocess.run(  # noqa: S603
        [
            GIT,
            *hardened,
            "diff",
            "--cached",
            "--no-textconv",
            "--numstat",
            "--no-renames",
            base_sha,
            "--",
            ".",
            *(f":(exclude,glob)**/{name}" for name in COUNT_PATHSPEC_EXCLUDES),
        ],
        cwd=workspace,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    rows = [line.split("\t") for line in stat.stdout.splitlines()]
    counted = [row for row in rows if row[0].isdigit() and row[1].isdigit()]
    return sum(int(row[0]) for row in counted), sum(int(row[1]) for row in counted)


def measured_size(
    workspace: Path, base_sha: str, home: Path, scratch: Path
) -> tuple[int, int] | tuple[None, None]:
    """Return `diff_size`, or no count when git fails, so a paid run is still graded and kept."""
    try:
        return diff_size(workspace, base_sha, home, scratch)
    except subprocess.CalledProcessError as exc:
        print(f"size count failed for {workspace}: {exc.stderr!r}", file=sys.stderr)
        return None, None


def run_one_instructions_task(job: Job) -> dict[str, Any]:
    """Run and grade one (task, arm) pair of an instructions-document suite."""
    task, condition = job["task"], job["condition"]
    run_dir: Path = job["run_dir"]
    run_dir.mkdir(parents=True, exist_ok=True)
    home = prepare_run_home(run_dir)
    workspace = run_dir / "workspace"
    base_sha = prepare_workspace(job["fixture"], workspace, home)
    claude_md = instructions_claude_md(condition, job["document"], job["plain"])
    if claude_md is not None:
        (workspace / "CLAUDE.md").write_text(claude_md, encoding="utf-8")
        if condition == "doc":
            # The whole library, as a submodule install lays it out, so the document's own
            # references to skills and sibling instructions resolve under the same prefix.
            for directory in ("instructions", "skills"):
                shutil.copytree(
                    REPO_ROOT / directory,
                    workspace / AGENT_STANDARDS_DIR / directory,
                    symlinks=True,
                )
        # Committed before the run, so neither file counts as a line the run added.
        base_sha = commit_workspace(workspace, home, "arm install")

    command = claude_command(
        prompt=TASK_PREAMBLE + task["prompt"],
        settings=ModelSettings(job["model"], job["effort"]),
        plugin_dir=None,
        permissions=job["permissions"],
        budget=TASK_BUDGET_USD,
    )
    timeout = int(task.get("timeout_seconds", RUN_TIMEOUT_SECONDS))
    record = invoke_claude(command, workspace, run_dir / "run.jsonl", home, timeout)
    facts = transcript_facts(run_dir / "run.jsonl")
    (run_dir / "final-response.md").write_text(scrub(facts["final_text"]) + "\n", encoding="utf-8")
    # Counted before grading, so a file an assertion command creates is not the run's change.
    sizes = measured_size(workspace, base_sha, home, run_dir)
    graded = [
        grade_assertion(assertion, workspace, facts, base_sha, home)
        for assertion in job["assertions"]
    ]
    document = Path(job["document"]).name
    outcome = {
        "task": task["id"],
        "condition": condition,
        "run_index": job.get("run_index", 1),
        "model": job["model"],
        "effort": job["effort"],
        "started_model": facts["started_model"],
        "answering_models": facts["answering_models"],
        "model_switched": facts["model_switched"],
        "run": record,
        "base_sha": base_sha,
        "skills_used": facts["skills_used"],
        "num_turns": facts["num_turns"],
        "cost_usd": facts["cost_usd"],
        "output_tokens": facts["output_tokens"],
        "lines_added": sizes[0],
        "lines_deleted": sizes[1],
        # Whether the document was opened at all: a doc arm that never read it measured nothing.
        "doc_read": any(
            document in text for text in (*facts["files_read"], *facts["bash_commands"])
        ),
        # Other files the run opened from the copied library, which can push size either way.
        "standards_read": sum(
            1
            for path in facts["files_read"]
            if AGENT_STANDARDS_DIR in path and document not in path
        ),
        "truncated": facts["truncated"],
        "scheduled_wakeups": facts["scheduled_wakeups"],
        "outstanding_background": facts["outstanding_background"],
        "aborted": bool(record["returncode"] != 0 or facts["is_error"]),
        "rate_limited": facts["rate_limited"],
        "assertions": graded,
        "passed": sum(1 for item in graded if item["passed"]),
        "total": len(graded),
    }
    (run_dir / "grade.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    print(f"{task['id']} [{condition}] {outcome['passed']}/{outcome['total']}{run_state(outcome)}")
    return outcome


def run_one_trigger(job: Job) -> dict[str, Any]:
    """Run one trigger probe and record whether the skill under test was invoked."""
    probe = job["probe"]
    run_dir: Path = job["run_dir"]
    run_dir.mkdir(parents=True, exist_ok=True)
    home = prepare_run_home(run_dir)
    workspace = run_dir / "workspace"
    if workspace.exists():
        shutil.rmtree(workspace)
    shutil.copytree(PROBE_SANDBOX, workspace)
    command = claude_command(
        prompt=probe["prompt"],
        settings=ModelSettings(job["model"], job["effort"]),
        plugin_dir=job["plugin_dir"],
        permissions=TRIGGER_PERMISSIONS,
        budget=TRIGGER_BUDGET_USD,
    )
    record = invoke_claude(command, workspace, run_dir / "run.jsonl", home)
    facts = transcript_facts(run_dir / "run.jsonl")
    fired = any(job["skill"] in used for used in facts["skills_used"])
    outcome = {
        "id": probe["id"],
        "expect": probe["expect"],
        "fired": fired,
        "correct": fired == (probe["expect"] == "trigger"),
        "skills_used": facts["skills_used"],
        "cost_usd": facts["cost_usd"],
        "model": job["model"],
        "effort": job["effort"],
        "started_model": facts["started_model"],
        "answering_models": facts["answering_models"],
        "model_switched": facts["model_switched"],
        "run": record,
        # A probe that never ran records `fired: false`, which reads as a routing decision.
        "aborted": bool(record["returncode"] != 0 or facts["is_error"]),
        "rate_limited": facts["rate_limited"],
    }
    (run_dir / "outcome.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    (run_dir / "final-response.md").write_text(scrub(facts["final_text"]) + "\n", encoding="utf-8")
    verdict = "ok" if outcome["correct"] else "WRONG"
    if outcome["aborted"] or outcome["model_switched"]:
        verdict = "ABORTED" if outcome["aborted"] else "MODEL SWITCHED"
    print(f"{probe['id']} expect={probe['expect']} fired={fired} {verdict}")
    return outcome


def is_instructions_suite(suite: str) -> bool:
    """Report whether a suite measures an instructions document, which its tasks.json says."""
    path = EVALS_DIR / suite / "tasks.json"
    return path.is_file() and "instructions" in load_json(path)


def condition_names(suite: str, stamp: str) -> tuple[str, ...]:
    """Return every condition a stamp of the suite holds runs for."""
    if is_instructions_suite(suite):
        return tuple(load_json(EVALS_DIR / suite / "tasks.json")["arms"])
    return arms_for(suite, stamp).names


def results_root(skill: str, stamp: str) -> Path:
    """Return the raw-artifact directory for one dated run of one skill."""
    return EVALS_DIR / skill / "results" / "raw" / stamp


def today() -> str:
    """Return the current UTC date as YYYY-MM-DD, used to name a results file."""
    return datetime.now(tz=UTC).strftime("%Y-%m-%d")


def record_source_revision(root: Path, ancestry: list[str] | None = None) -> None:
    """Record the commit the stamp was measured against, beside the runs it graded.

    The date in a stamp's name says when the measurement happened, not what it measured.
    A commit landing later the same day, or an older commit rebased forward, both leave the
    date unchanged, so `check_evals.py` compares revisions instead and needs one written down.

    Both commands run in `REPO_ROOT` rather than wherever the harness was invoked from. The
    subject is the skills this run measures, and a run started from another checkout, or from
    inside one of the workspace repositories this harness builds, would otherwise record a
    revision belonging to something else. A stamp with the wrong revision is worse than one
    with none, because the freshness check has no way to tell the two apart, so a lookup that
    fails stops the run here rather than leaving the provenance to be guessed at later.
    """
    # A fixed argument list, with no shell involved.
    head = subprocess.run(  # noqa: S603
        [GIT, "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    if head.returncode != 0:
        message = f"cannot read the revision of {REPO_ROOT}: {head.stderr.strip()}"
        raise SystemExit(message)
    # Unlike the revision, a failure here is recordable: `dirty` below carries the difference
    # between a clean tree, a dirty one, and a state that could not be read.
    # Results written by earlier suites of the same run are output, not measured source.
    status = subprocess.run(  # noqa: S603
        [GIT, "status", "--porcelain", "--", ".", ":(exclude,glob)evals/**/results/**"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    root.mkdir(parents=True, exist_ok=True)
    revision: dict[str, Any] = {
        "revision": head.stdout.strip(),
        # An uncommitted tree means the measured source is in no commit at all, so the
        # revision above is a lower bound on what ran rather than a record of it.
        "dirty": bool(status.stdout.strip()) if status.returncode == 0 else None,
    }
    # Written only when present, so a stamp measured from a clean ancestry keeps its old shape.
    if ancestry:
        revision["ancestor_instructions"] = ancestry
    (root / "source-revision.json").write_text(
        json.dumps(revision, indent=2) + "\n", encoding="utf-8"
    )


def record_trigger_ancestry(root: Path, ancestry: list[str]) -> None:
    """Record the ancestor files a trigger pass loaded, keeping any revision a task run wrote.

    A task run and a trigger pass can share one stamp, and the task run's record says which
    tree its graded runs measured, so the paths are merged into it rather than replacing it.
    """
    path = root / "source-revision.json"
    if not path.is_file():
        record_source_revision(root, ancestry)
        return
    if not ancestry:
        return
    revision = json.loads(path.read_text(encoding="utf-8"))
    recorded = revision.get("ancestor_instructions", [])
    revision["ancestor_instructions"] = sorted({*recorded, *ancestry})
    path.write_text(json.dumps(revision, indent=2) + "\n", encoding="utf-8")


def ancestor_instructions() -> list[Path]:
    """Return every instruction file Claude Code would load from above the evals tree."""
    return [
        directory / name
        for directory in (EVALS_DIR, *EVALS_DIR.parents)
        for name in ANCESTOR_INSTRUCTION_FILES
        if (directory / name).is_file()
    ]


def require_clean_ancestry(*, allowed: bool) -> list[str]:
    """Stop a run whose conditions would both load an instruction file nobody chose.

    Returns the scrubbed paths when the operator allowed them, so the stamp can record that
    both conditions ran with that guidance rather than as an agent with none.
    """
    found = ancestor_instructions()
    if not found:
        return []
    listing = "\n".join(f"  {path}" for path in found)
    if not allowed:
        message = (
            "Claude Code loads instruction files from every ancestor of a run's working "
            f"directory, and these sit above evals/:\n{listing}\n"
            "They reach both conditions, so the baseline is not an agent without guidance. "
            "Run from a checkout outside those directories, or pass "
            "--allow-ancestor-instructions to measure anyway and record the paths."
        )
        raise SystemExit(message)
    print(f"WARNING: both conditions load these instruction files:\n{listing}", file=sys.stderr)
    return [scrub(str(path)) for path in found]


def execute(
    jobs: list[Job],
    worker: Worker,
    parallel: int,
    on_result: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Run jobs through a bounded thread pool, in input order, stopping at the rate limit.

    Once one run is rejected by the usage limit, every queued run meets the same rejection,
    so the jobs not yet started are skipped and left out of the result. `on_result` sees each
    outcome as it finishes, under a lock, so a batch interrupted part way has still recorded
    every run it graded.
    """
    halted = threading.Event()
    lock = threading.Lock()

    def guarded(job: Job) -> dict[str, Any] | None:
        if halted.is_set():
            return None
        outcome = worker(job)
        if outcome.get("rate_limited"):
            halted.set()
        if on_result is not None:
            with lock:
                on_result(outcome)
        return outcome

    if parallel <= 1:
        results = [guarded(job) for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            results = list(pool.map(guarded, jobs))
    skipped = sum(1 for result in results if result is None)
    if skipped:
        print(
            f"SKIPPED {skipped} queued run(s) after the usage limit rejected one; "
            "re-run them with --task once the limit resets",
            file=sys.stderr,
        )
    return [result for result in results if result is not None]


def outcome_key(outcome: dict[str, Any]) -> tuple[str, str, int]:
    """Identify one graded run within a stamp."""
    return outcome["task"], outcome["condition"], outcome.get("run_index", 1)


def load_outcomes(path: Path) -> list[dict[str, Any]]:
    """Read a stamp's task outcomes, or nothing when none were written yet."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def write_outcomes(path: Path, outcomes: list[dict[str, Any]]) -> None:
    """Write a stamp's task outcomes in a stable order, replacing the file atomically."""
    outcomes = sorted(outcomes, key=outcome_key)
    partial = path.with_suffix(".json.partial")
    partial.write_text(json.dumps(outcomes, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def run_and_record(jobs: list[Job], worker: Worker, parallel: int, root: Path, runs: int) -> int:
    """Run graded task jobs, keeping `task-outcomes.json` in step with each `grade.json`.

    The file is rewritten as each run finishes rather than once at the end. Written only at
    the end, an interrupted batch leaves a `grade.json` that the outcomes file, and therefore
    the rendered report, never sees: avl-05's 2026-09-13 baseline run 1 held a graded 10/11 on
    disk and was reported as aborted until regraded. Runs of the scheduled pairs beyond
    `--runs` are dropped up front, so a smaller re-run replaces a larger one rather than
    mixing with it.
    """
    outcomes_path = root / "task-outcomes.json"
    scheduled = {(job["task"]["id"], job["condition"]) for job in jobs}
    write_outcomes(
        outcomes_path,
        [
            outcome
            for outcome in load_outcomes(outcomes_path)
            if (outcome["task"], outcome["condition"]) not in scheduled
            or outcome.get("run_index", 1) <= runs
        ],
    )

    def record(outcome: dict[str, Any]) -> None:
        key = outcome_key(outcome)
        kept = [item for item in load_outcomes(outcomes_path) if outcome_key(item) != key]
        write_outcomes(outcomes_path, [*kept, outcome])

    finished = execute(jobs, worker, parallel, on_result=record)
    # The documented contract: a failing assertion is a result, but a run that did not
    # execute is a harness failure and must not be mistaken for a completed measurement.
    aborted = [outcome for outcome in load_outcomes(outcomes_path) if outcome.get("aborted")]
    for outcome in aborted:
        cause = " (usage limit)" if outcome.get("rate_limited") else ""
        print(
            f"ABORTED{cause} {outcome['task']} [{outcome['condition']}] "
            f"run {outcome.get('run_index', 1)}",
            file=sys.stderr,
        )
    return 1 if aborted or len(finished) < len(jobs) else 0


def cmd_tasks(args: argparse.Namespace) -> int:
    """Run every task for one skill in both conditions and grade the runs."""
    require_reviewed_graders(args.skill, reviewed=args.graders_reviewed)
    ancestry = require_clean_ancestry(allowed=args.allow_ancestor_instructions)
    skill_dir = EVALS_DIR / args.skill
    tasks = load_json(skill_dir / "tasks.json")["tasks"]
    assertions = load_json(skill_dir / "assertions.json")["tasks"]
    if args.task:
        tasks = [task for task in tasks if task["id"] in args.task]
    stamp = args.stamp or today()
    root = results_root(args.skill, stamp)
    record_source_revision(root, ancestry)
    plugin_dir = build_plugin(args.skill, root)

    runs = max(1, args.runs)

    # One run keeps the flat <task>/<condition>/ directory the single-run layout has always
    # used, so an existing stamp regrades and reports unchanged. More than one nests each run,
    # and each is graded on its own workspace with no state shared between them.
    jobs = [
        {
            "task": task,
            "condition": condition,
            "model": args.model,
            "effort": args.effort,
            "plugin_dir": plugin_dir,
            "fixture": skill_dir / task["fixture"],
            "github_state": github_state(skill_dir, task["id"]),
            "assertions": assertions[task["id"]],
            "run_dir": (
                root / task["id"] / condition
                if runs == 1
                else root / task["id"] / condition / f"run-{index}"
            ),
            "run_index": index,
            "permissions": RunPermissions(
                tools=None if args.all_tools else TASK_TOOLS,
                mode="bypassPermissions",
            ),
        }
        for task in tasks
        for condition in CONDITIONS
        for index in range(1, runs + 1)
    ]
    # Merged rather than overwritten: --task runs one subset at a time, and a later batch must
    # not discard the graded runs an earlier one already produced under the same stamp.
    return run_and_record(jobs, run_one_task, args.parallel, root, runs)


def cmd_agent_tasks(args: argparse.Namespace) -> int:
    """Run every task of one agent template's suite in both conditions of a comparison and grade."""
    suite = f"{AGENT_SUITES_DIR}/{args.template}"
    declared = declared_comparisons(suite)
    comparison = args.comparison or declared[0]
    if comparison not in declared:
        message = f"{suite} declares comparisons {', '.join(declared)}, not {comparison}"
        raise SystemExit(message)
    require_reviewed_graders(suite, reviewed=args.graders_reviewed)
    ancestry = require_clean_ancestry(allowed=args.allow_ancestor_instructions)
    suite_dir = EVALS_DIR / suite
    suite_doc = load_json(suite_dir / "tasks.json")
    tasks = suite_doc["tasks"]
    assertions = load_json(suite_dir / "assertions.json")["tasks"]
    if args.task:
        tasks = [task for task in tasks if task["id"] in args.task]
    if comparison == "anchored-blind" and not all(task.get("patch") for task in tasks):
        message = "anchored-blind withholds a fixer's summary, so it needs patch tasks"
        raise SystemExit(message)
    stamp = args.stamp or today()
    # A comparison other than the default gets its own stamp, so its results and its report
    # sit beside the default's rather than over them.
    if comparison != declared[0]:
        stamp = f"{stamp}{COMPARISON_SEPARATOR}{comparison}"
    root = results_root(suite, stamp)
    record_source_revision(root, ancestry)
    # Fails here rather than in every worker when the template cannot be adapted.
    adapt_template(args.template, discipline=comparison != "discipline-ablation")

    runs = max(1, args.runs)
    jobs = [
        {
            "task": task,
            "condition": condition,
            "comparison": comparison,
            "model": args.model,
            "effort": args.effort,
            "template": args.template,
            "fixture": suite_dir / task["fixture"],
            "patch": suite_dir / task["patch"] if task.get("patch") else None,
            "brief_intro": suite_doc.get("brief_intro", ""),
            "final_line_request": suite_doc.get("final_line_request", ""),
            "assertions": assertions[task["id"]],
            "run_dir": (
                root / task["id"] / condition
                if runs == 1
                else root / task["id"] / condition / f"run-{index}"
            ),
            "run_index": index,
        }
        for task in tasks
        for condition in AGENT_COMPARISONS[comparison].names
        for index in range(1, runs + 1)
    ]
    return run_and_record(jobs, run_one_agent_task, args.parallel, root, runs)


def cmd_instructions_tasks(args: argparse.Namespace) -> int:
    """Run every task of an instructions-document suite in each declared arm and grade."""
    suite = args.suite
    if not SAFE_NAME.fullmatch(suite):
        message = f"--suite must be a plain directory name under evals/, got {suite!r}"
        raise SystemExit(message)
    suite_dir = EVALS_DIR / suite
    suite_doc = load_json(suite_dir / "tasks.json")
    if not isinstance(suite_doc, dict):
        message = f"{suite}/tasks.json must hold an object"
        raise SystemExit(message)
    document = suite_doc.get("instructions")
    arms = suite_doc.get("arms")
    if not isinstance(document, str) or (REPO_ROOT / document).parent != REPO_ROOT / "instructions":
        message = f"{suite}/tasks.json 'instructions' must name a file in instructions/"
        raise SystemExit(message)
    if not (REPO_ROOT / document).is_file():
        message = f"{suite}/tasks.json 'instructions' names {document}, which does not exist"
        raise SystemExit(message)
    if (
        not isinstance(arms, list)
        or not all(isinstance(arm, str) for arm in arms)
        or arms[:1] != ["baseline"]
        or len(set(arms)) != len(arms)
        or not set(arms) <= set(INSTRUCTIONS_ARM_NAMES)
    ):
        message = (
            f"{suite}/tasks.json 'arms' must start with baseline, from {INSTRUCTIONS_ARM_NAMES}"
        )
        raise SystemExit(message)
    require_reviewed_graders(suite, reviewed=args.graders_reviewed)
    ancestry = require_clean_ancestry(allowed=args.allow_ancestor_instructions)
    plain = suite_doc.get("plain", "")
    if "plain" in arms and not (isinstance(plain, str) and plain.strip()):
        message = f"{suite}/tasks.json declares the plain arm but holds no 'plain' instruction"
        raise SystemExit(message)
    assertions_doc = load_json(suite_dir / "assertions.json")
    tasks = instructions_tasks(suite, suite_doc, assertions_doc)
    assertions = assertions_doc["tasks"]
    if args.task:
        tasks = [task for task in tasks if task["id"] in args.task]
    for task in tasks:
        found = fixture_problems(suite_dir / task["fixture"])
        if found:
            message = (
                f"fixture {task['fixture']} holds {', '.join(found)}: a guidance file would "
                "reach every arm, and a symbolic link would be followed by the copy"
            )
            raise SystemExit(message)
    root = results_root(suite, args.stamp or today())
    record_source_revision(root, ancestry)

    runs = max(1, args.runs)
    jobs = [
        {
            "task": task,
            "condition": condition,
            "model": args.model,
            "effort": args.effort,
            "document": document,
            "plain": plain,
            "fixture": suite_dir / task["fixture"],
            "assertions": assertions[task["id"]],
            "run_dir": (
                root / task["id"] / condition
                if runs == 1
                else root / task["id"] / condition / f"run-{index}"
            ),
            "run_index": index,
            "permissions": RunPermissions(tools=TASK_TOOLS, mode="bypassPermissions"),
        }
        for task in tasks
        for condition in arms
        for index in range(1, runs + 1)
    ]
    return run_and_record(jobs, run_one_instructions_task, args.parallel, root, runs)


def majority_outcome(probe: dict[str, Any], passes: list[dict[str, Any]]) -> dict[str, Any]:
    """Reduce repeated passes of one probe to a single verdict by majority.

    Routing is a coin the model tosses each time, so one pass cannot distinguish a
    description that routes a prompt from one that routes it half the time. A probe counts
    correct when it routes correctly in more than half of its passes.
    """
    fired_count = sum(1 for item in passes if item["fired"])
    fired = fired_count * 2 > len(passes)
    return {
        "id": probe["id"],
        "expect": probe["expect"],
        "fired": fired,
        "fired_count": fired_count,
        "runs": len(passes),
        "correct": fired == (probe["expect"] == "trigger"),
        "passes": passes,
        "cost_usd": sum(item["cost_usd"] or 0 for item in passes),
    }


def cmd_triggers(args: argparse.Namespace) -> int:
    """Run every trigger probe for one skill and record the routing decisions."""
    ancestry = require_clean_ancestry(allowed=args.allow_ancestor_instructions)
    skill_dir = EVALS_DIR / args.skill
    probes = load_json(skill_dir / "trigger-eval.json")["prompts"]
    stamp = args.stamp or today()
    record_trigger_ancestry(results_root(args.skill, stamp), ancestry)
    root = results_root(args.skill, stamp) / "triggers"
    plugin_dir = build_plugin(args.skill, root)
    runs = max(1, args.runs)

    # One pass keeps the flat per-probe directory the single-run layout has always used;
    # more than one nests each pass, so the passes stay separately readable.
    jobs = [
        {
            "probe": probe,
            "skill": args.skill,
            "model": args.model,
            "effort": args.effort,
            "plugin_dir": plugin_dir,
            "run_dir": root / probe["id"] if runs == 1 else root / probe["id"] / f"run-{index}",
        }
        for probe in probes
        for index in range(1, runs + 1)
    ]
    results = execute(jobs, run_one_trigger, args.parallel)

    # A pass that did not run made no routing decision, and one another model answered made
    # that model's, so both are left out of the majority.
    by_probe: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        if not result.get("aborted") and not result.get("model_switched"):
            by_probe.setdefault(result["id"], []).append(result)
    unmeasured = [probe["id"] for probe in probes if probe["id"] not in by_probe]
    outcomes = [
        majority_outcome(probe, by_probe[probe["id"]])
        for probe in probes
        if probe["id"] in by_probe
    ]

    correct = sum(1 for outcome in outcomes if outcome["correct"])
    print(f"trigger accuracy: {correct}/{len(outcomes)} over {runs} pass(es) per probe")
    (root / "trigger-outcomes.json").write_text(
        json.dumps(outcomes, indent=2) + "\n", encoding="utf-8"
    )
    if unmeasured:
        print(f"UNMEASURED, no pass finished: {', '.join(unmeasured)}", file=sys.stderr)
    switched = sum(1 for result in results if result.get("model_switched"))
    if switched:
        print(f"EXCLUDED {switched} pass(es) another model answered", file=sys.stderr)
    aborted = sum(1 for result in results if result.get("aborted"))
    return 1 if unmeasured or aborted or len(results) < len(jobs) else 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    """Write each run's workspace diff, so the evidence is committable.

    A finished workspace is its own git repository and carries build artifacts, a `.venv`
    among them, which together run to gigabytes. What a reader actually needs is the change
    the run made, so each workspace is reduced to a diff against the fixture's baseline
    commit. The workspaces stay on disk, ignored by git, so `regrade` still works.
    """
    root = results_root(args.skill, args.stamp or today())
    written = 0
    # Both layouts: <task>/<condition>/workspace for a single run, and the run-<n> level
    # a repeated measurement adds. Globbing only the first silently wrote no diffs at all
    # for a `--runs N` stamp, which is the evidence those runs exist to leave behind.
    workspaces = set(root.glob("*/*/workspace")) | set(root.glob("*/*/run-*/workspace"))
    for workspace in sorted(workspaces):
        env = run_environment()
        # Only task workspaces are git repositories; trigger probes copy the sandbox
        # without initialising one. Without this guard git walks up to the enclosing
        # repository and stages and diffs that instead, which is not what is wanted.
        if not (workspace / ".git" / "HEAD").is_file():
            continue
        # An agent-template run diffs against the fixer's commit, which its grade records;
        # a skill run recorded before that field existed diffs against the root commit.
        grade_path = workspace.parent / "grade.json"
        grade = json.loads(grade_path.read_text(encoding="utf-8")) if grade_path.is_file() else {}
        base = grade.get("base_sha") or root_commit(workspace, env)
        # Keep tool output out of the diff and out of the staging cost. A `.venv` alone
        # runs to 160 MB, which `git add -A` would otherwise hash on every snapshot.
        (workspace / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (workspace / ".git" / "info" / "exclude").write_text(
            WORKSPACE_EXCLUDES,
            encoding="utf-8",
        )
        # Stage everything else, so files the run created appear in the diff too.
        subprocess.run([GIT, "add", "-A"], cwd=workspace, env=env, check=True, capture_output=True)  # noqa: S603
        diff = subprocess.run(  # noqa: S603
            [GIT, "diff", "--cached", base],
            cwd=workspace,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        # Scrubbed like the transcript: a diff carries absolute paths in its headers.
        (workspace.parent / "workspace.diff").write_text(scrub(diff.stdout), encoding="utf-8")
        written += 1
    print(f"wrote {written} workspace diffs under {root.relative_to(REPO_ROOT)}")
    return 0


def root_commit(workspace: Path, env: dict[str, str]) -> str:
    """Return the workspace repository's root commit, the fixture baseline of a skill run."""
    revision = subprocess.run(  # noqa: S603
        [GIT, "rev-list", "--max-parents=0", "HEAD"],
        cwd=workspace,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return revision.stdout.split()[0]


def cmd_regrade(args: argparse.Namespace) -> int:
    """Re-grade stored runs against the current assertions, without calling any model.

    Every input a grader needs was kept for as long as the run directory survives: the
    finished workspace, the transcript, and the fixture's baseline commit, which is the
    workspace repository's root commit. Correcting a faulty assertion therefore costs
    nothing and leaves the run artifacts untouched. The workspace is gitignored, so a
    clone regrades from the transcript alone; see `regrade_one`.
    """
    require_reviewed_graders(args.skill, reviewed=args.graders_reviewed)
    skill_dir = EVALS_DIR / args.skill
    assertions = load_json(skill_dir / "assertions.json")["tasks"]
    root = results_root(args.skill, args.stamp or today())

    outcomes: list[dict[str, Any]] = []
    for task_dir in sorted(path for path in root.iterdir() if path.name in assertions):
        for condition in condition_names(args.skill, args.stamp or today()):
            # A single-run stamp keeps the workspace directly under the condition; a
            # multi-run one nests it under run-<n>. Regrade whichever layout is on disk.
            condition_dir = task_dir / condition
            run_dirs = sorted(condition_dir.glob("run-*")) or [condition_dir]
            for run_dir in run_dirs:
                outcome = regrade_one(run_dir, task_dir.name, assertions[task_dir.name])
                if outcome is not None:
                    outcomes.append(outcome)

    # Merge rather than overwrite, on the same reasoning as `tasks`: a regrade reaches only
    # the runs still on disk, and one that reached none of them must not silently replace a
    # committed results file with an empty list.
    outcomes_path = root / "task-outcomes.json"
    fresh = {outcome_key(outcome) for outcome in outcomes}
    previous = [item for item in load_outcomes(outcomes_path) if outcome_key(item) not in fresh]
    write_outcomes(outcomes_path, [*outcomes, *previous])
    return 0


def regrade_one(
    run_dir: Path, task_id: str, assertions: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Regrade one stored run in place and return its outcome, or None when it is absent.

    The assertions are re-run only when the finished workspace is still on disk. It is
    gitignored, so in a fresh clone it never is, and the run is then reclassified from its
    transcript alone: `truncated` and `aborted` are read from `run.jsonl` and the recorded
    return code, neither of which needs the workspace. That backfill is the only way a
    stamp graded before the truncation policy existed can ever report its truncated runs,
    since the workspaces those runs left behind were never committed.
    """
    if not (run_dir / "grade.json").is_file():
        return None
    workspace = run_dir / "workspace"
    facts = transcript_facts(run_dir / "run.jsonl")
    outcome = json.loads((run_dir / "grade.json").read_text(encoding="utf-8"))
    if workspace.is_dir():
        # Recreated when absent: a stamp graded before per-run isolation existed has no
        # home/ directory, and regrading it must not fall back to the user's own.
        home = prepare_run_home(run_dir)
        base_sha = outcome.get("base_sha") or root_commit(workspace, run_environment(home))
        graded = [
            grade_assertion(assertion, workspace, facts, base_sha, home) for assertion in assertions
        ]
        outcome["assertions"] = graded
        outcome["passed"] = sum(1 for item in graded if item["passed"])
        outcome["total"] = len(graded)
    # Classified here as well as at run time, so a stamp graded before this policy
    # existed reports its truncated runs once it is regraded.
    reclassified = (
        "truncated",
        "scheduled_wakeups",
        "outstanding_background",
        "started_model",
        "answering_models",
        "model_switched",
    )
    outcome.update({key: facts[key] for key in reclassified})
    outcome["aborted"] = bool(outcome.get("run", {}).get("returncode", 0) != 0 or facts["is_error"])
    outcome["rate_limited"] = facts["rate_limited"]
    (run_dir / "grade.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    kept = "" if workspace.is_dir() else " (transcript only, workspace not kept)"
    tally = f"{outcome['passed']}/{outcome['total']}{run_state(outcome)}"
    print(f"{task_id} [{outcome['condition']}] {tally}{kept}")
    return outcome


def wrap_prose(text: str, indent: str = "") -> list[str]:
    """Wrap one paragraph of generated report prose to the repository's 100-column rule.

    That rule applies to a generated Markdown file as much as to a hand-written one. Neither a
    hyphen nor a long word is a break point here: an assertion id such as `actions-pinned-by-sha`
    is a code span, and split across two lines Markdown renders the newline as a space, leaving
    a gap in the middle of the id.
    """
    return textwrap.wrap(
        text,
        width=100,
        subsequent_indent=indent,
        break_on_hyphens=False,
        break_long_words=False,
    )


def median(values: list[int]) -> float:
    """Return the median of a non-empty list, averaging the middle pair when even."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def count(number: float) -> str:
    """Render an assertion count, dropping the decimal when the median is a whole number."""
    return f"{number:g}"


def graded_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the runs of one condition that measured it, dropping the ones that did not.

    Three states disqualify a run from the medians. A truncated run was graded on whatever
    it had said before it stopped. An aborted run did not finish at all: the process
    reported failure, which is what the rate limit rejecting a request looks like from
    here. A run whose model switched part way finished, on a model other than the one the
    stamp names. None is a measurement of the skill on that model, and each is reported
    separately rather than averaged in.
    """
    disqualifying = ("truncated", "aborted", "model_switched")
    return [run for run in runs if not any(run.get(state) for state in disqualifying)]


def verdict(runs: list[dict[str, Any]]) -> str:
    """Render one condition's assertion tally for the results table.

    One run reads as it always has. Several read as the median with the observed
    range behind it, because the median is what the delta is computed from and the
    range is what says whether the delta means anything. A condition whose every run
    was truncated has no tally to give and says so, rather than reporting the counts
    those runs happened to reach.
    """
    if not runs:
        return "not run"
    finished = graded_runs(runs)
    if not finished:
        state = "aborted" if all(run.get("aborted") for run in runs) else "not measured"
        return f"{state} ({len(runs)} of {len(runs)})"
    total = finished[0]["total"]
    passed = [run["passed"] for run in finished]
    tally = (
        f"{passed[0]}/{total}"
        if len(finished) == 1
        else f"{count(median(passed))}/{total} ({min(passed)}{RANGE_DASH}{max(passed)})"
    )
    notes = [
        f"{sum(1 for run in runs if run.get('truncated'))} truncated",
        f"{sum(1 for run in runs if run.get('aborted'))} aborted",
        f"{sum(1 for run in runs if run.get('model_switched'))} switched model",
    ]
    dropped = [note for note in notes if not note.startswith("0 ")]
    return f"{tally}, {', '.join(dropped)}" if dropped else tally


def ranges_overlap(left: list[int], right: list[int]) -> bool:
    """Return True when two observed ranges intersect.

    Overlapping ranges mean at least one pairing of runs shows no difference at all,
    so the difference between the medians is not one the runs support.
    """
    return min(left) <= max(right) and min(right) <= max(left)


def failed_ids(runs: list[dict[str, Any]]) -> list[str]:
    """Return the assertion ids failed by any run of one condition, in assertion order."""
    seen: list[str] = []
    for run in runs:
        for item in run["assertions"]:
            if not item["passed"] and item["id"] not in seen:
                seen.append(item["id"])
    return seen


def cost_section(
    by_task: dict[str, dict[str, list[dict[str, Any]]]], net_delta: float, arms: Arms
) -> list[str]:
    """Render what the measured gain cost, per skill.

    A skill that improves nothing has no cost per assertion to report, and dividing by
    zero or by a negative net would manufacture a number that reads as one.

    The totals are what was spent. The multiplier and the cost per assertion compare like
    with like instead: the same tasks the net delta is across, at the mean cost of one
    graded run per task and condition, so a task graded in one arm only, or graded a
    different number of times in each, does not tilt the ratio.
    """
    totals = {
        condition: sum(
            run["cost_usd"] or 0
            for conditions in by_task.values()
            for run in conditions.get(condition, [])
        )
        for condition in arms.names
    }
    paired = dict.fromkeys(arms.names, 0.0)
    for conditions in by_task.values():
        graded = {condition: graded_runs(conditions.get(condition, [])) for condition in arms.names}
        if not all(graded.values()):
            continue
        for condition, runs in graded.items():
            paired[condition] += sum(run["cost_usd"] or 0 for run in runs) / len(runs)
    baseline, with_skill = paired[arms.control], paired[arms.treatment]
    multiplier = f"{with_skill / baseline:.1f}x" if baseline else "n/a"
    if net_delta > 0:
        per_assertion = f"${(with_skill - baseline) / net_delta:.2f}"
    else:
        per_assertion = "n/a, no gain"
    return [
        "## Cost of the measured gain",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Total {arms.control} cost | ${totals[arms.control]:.2f} |",
        f"| Total {arms.treatment} cost | ${totals[arms.treatment]:.2f} |",
        f"| Multiplier, comparable tasks, per graded run | {multiplier} |",
        f"| Net assertions gained | {net_delta:+g} |",
        f"| Cost per net assertion gained | {per_assertion} |",
        "",
    ]


def trigger_section(skill: str, stamp: str) -> list[str]:
    """Render the trigger-accuracy table, or a note when no probes were run."""
    path = results_root(skill, stamp) / "triggers" / "trigger-outcomes.json"
    if not path.is_file():
        return ["## Trigger accuracy", "", "Not measured in this run.", ""]

    outcomes = json.loads(path.read_text(encoding="utf-8"))
    correct = sum(1 for outcome in outcomes if outcome["correct"])
    passes = max(outcome.get("runs", 1) for outcome in outcomes)
    lines = [
        "## Trigger accuracy",
        "",
        f"**{correct}/{len(outcomes)}** probes routed correctly.",
        "",
        *measured_on(
            [item for outcome in outcomes for item in outcome.get("passes", [])], "Probes"
        ),
    ]
    if passes > 1:
        lines += [
            f"Each probe ran {passes} times. A probe counts correct when it routes correctly in",
            "more than half of its passes, and the fired column gives the count of passes in",
            "which the skill loaded.",
            "",
        ]
    lines += [
        "| Probe | Expected | Fired | Correct |",
        "|-------|----------|-------|---------|",
    ]
    for outcome in outcomes:
        fired_count = outcome.get("fired_count", int(outcome["fired"]))
        # A probe can have fewer passes than the others, once aborted or switched ones are dropped.
        counted = f"{fired_count}/{outcome.get('runs', 1)}"
        fired = counted if passes > 1 else str(outcome["fired"])
        correct_cell = "yes" if outcome["correct"] else "NO"
        lines.append(f"| `{outcome['id']}` | {outcome['expect']} | {fired} | {correct_cell} |")
    lines.append("")
    return lines


def task_table(
    by_task: dict[str, dict[str, list[dict[str, Any]]]], runs_per_condition: int, arms: Arms
) -> tuple[list[str], float]:
    """Render the task-results table and return it with the net delta it summed."""
    lines = ["## Task results", ""]
    if runs_per_condition > 1:
        lines += [
            f"Each task ran {runs_per_condition} times per condition, each against its own",
            "copy of the fixture and graded on its own. A cell gives the median with the",
            "observed range behind it, and the delta is between the two medians. A delta",
            "marked *no reliable difference* has the two ranges overlapping, so at least one",
            "pairing of runs shows no difference and the medians are not separated by these",
            "runs.",
            "",
        ]
    # Whether a skill loaded is the skill suite's evidence that the treatment arm received
    # its treatment. An agent suite's treatment is the prompt itself, so it has no column.
    show_fired = arms == SKILL_ARMS
    header = f"| Task | {arms.control_label} | {arms.treatment_label} | Delta |"
    rule = "|------|{}|{}|-------|".format(
        "-" * (len(arms.control_label) + 2), "-" * (len(arms.treatment_label) + 2)
    )
    if show_fired:
        header, rule = header + " Skill fired |", rule + "-------------|"
    lines += [header, rule]
    total_delta: float = 0
    comparable = 0
    for task_id, conditions in by_task.items():
        baseline = graded_runs(conditions.get(arms.control, []))
        with_skill = graded_runs(conditions.get(arms.treatment, []))
        delta = ""
        if baseline and with_skill:
            baseline_passed = [run["passed"] for run in baseline]
            with_skill_passed = [run["passed"] for run in with_skill]
            difference = median(with_skill_passed) - median(baseline_passed)
            total_delta += difference
            comparable += 1
            delta = f"{difference:+g}"
            if len(baseline) > 1 and ranges_overlap(baseline_passed, with_skill_passed):
                delta = f"{delta} (no reliable difference)"
        else:
            # One arm has nothing left to compare, so there is no delta to state. Saying
            # +0 here would read as "the skill changed nothing", which is not what was
            # measured.
            delta = "no comparable runs"
        # Read from every run, truncated ones included: whether the skill loaded is
        # observable however the run ended, and is not part of the delta.
        row = (
            f"| `{task_id}` | {verdict(conditions.get(arms.control, []))} | "
            f"{verdict(conditions.get(arms.treatment, []))} | {delta} |"
        )
        if show_fired:
            used = any(run["skills_used"] for run in conditions.get(arms.treatment, []))
            row += f" {'yes' if used else 'no'} |"
        lines.append(row)
    # Only the tasks with both arms graded contributed to the sum, so those are the tasks
    # the sum is across. Counting every task the suite defines would attribute the delta to
    # runs that produced no delta at all.
    if comparable:
        summary = (
            f"Net delta across {comparable} comparable task(s): **{total_delta:+g}** assertions."
        )
    else:
        summary = "No task has both arms graded, so there is no net delta to state."
    lines += ["", summary, ""]
    return lines, total_delta


def aborted_section(by_task: dict[str, dict[str, list[dict[str, Any]]]], arms: Arms) -> list[str]:
    """Name every run the process reported as failed, or say nothing when there are none.

    Unlike a truncated run, an aborted one produced no usable turn at all. The case seen
    here is the five-hour rate limit rejecting a request mid-run, which ends the process
    with an error result after a handful of turns.
    """
    named = [
        f"`{task_id}` [{condition}] run {run.get('run_index', 1)}"
        for task_id, conditions in by_task.items()
        for condition in arms.names
        for run in conditions.get(condition, [])
        if run.get("aborted")
    ]
    if not named:
        return []
    limited = sum(
        1
        for conditions in by_task.values()
        for condition in arms.names
        for run in conditions.get(condition, [])
        if run.get("aborted") and run.get("rate_limited")
    )
    # Absent from stamps graded before the field existed, so their rendering is unchanged.
    quota = (
        f" {limited} of them were rejected by the usage limit, which measures the account "
        "rather than the task; re-run those with `--task` once the limit resets."
        if limited
        else ""
    )
    return [
        *wrap_prose(
            f"Aborted runs ({len(named)}): {', '.join(named)}. Each ended with a non-zero "
            "exit or an error result, so the transcript is partial and the score it would "
            "have produced measures where the run stopped. These are excluded from the "
            f"medians and the delta above.{quota}"
        ),
        "",
    ]


def switched_section(by_task: dict[str, dict[str, list[dict[str, Any]]]], arms: Arms) -> list[str]:
    """Name every run another model answered part of, or say nothing when there are none."""
    named = [
        f"`{task_id}` [{condition}] run {run.get('run_index', 1)} "
        f"({', '.join(f'`{model}`' for model in run['answering_models'])})"
        for task_id, conditions in by_task.items()
        for condition in arms.names
        for run in conditions.get(condition, [])
        if run.get("model_switched")
    ]
    if not named:
        return []
    return [
        *wrap_prose(
            f"Runs that switched model ({len(named)}): {', '.join(named)}. Each was answered at "
            "least in part by a model other than the one it started on, which Claude Code does "
            "when a safety classifier flags a request. These are excluded from the medians and "
            "the delta above."
        ),
        "",
    ]


def measured_on(runs: list[dict[str, Any]], subject: str) -> list[str]:
    """State the model and effort behind a set of runs, or nothing when no run recorded them.

    Runs graded before the fields existed render nothing, so their reports are unchanged. A
    stamp regraded since then has a model, read from its transcripts, and no effort level.
    """
    if not any(run.get("started_model") for run in runs):
        return []
    settings = sorted(
        {
            f"`{run.get('started_model') or 'not recorded'}` "
            f"(effort: {run.get('effort') or 'not recorded'})"
            for run in runs
        }
    )
    return [*wrap_prose(f"{subject} ran on {', '.join(settings)}."), ""]


def undiscriminating(by_task: dict[str, dict[str, list[dict[str, Any]]]], arms: Arms) -> list[str]:
    """Name every task where both conditions scored full marks in every finished run.

    Such a task cannot show a skill effect whatever the skill does: there is no headroom
    above the baseline. evals/README.md's rule is that this measures task difficulty and
    the fixture should be made harder, so the task is named here rather than left to read
    as a success.
    """
    maxed = []
    for task_id, conditions in by_task.items():
        graded = [graded_runs(conditions.get(condition, [])) for condition in arms.names]
        runs = [run for arm in graded for run in arm]
        if all(graded) and all(run["passed"] == run["total"] for run in runs):
            maxed.append(task_id)
    if not maxed:
        return []
    named = ", ".join(f"`{task_id}`" for task_id in maxed)
    return [
        *wrap_prose(
            f"Failed to discriminate: {named}. Every finished run of both conditions scored "
            f"full marks, so there was no headroom for {arms.subject} to show an effect. This "
            f"measures the difficulty of the fixture rather than {arms.subject}, and the "
            "fixture is what should change."
        ),
        "",
    ]


def truncated_section(by_task: dict[str, dict[str, list[dict[str, Any]]]], arms: Arms) -> list[str]:
    """Name every truncated run under the table, or record that there were none."""
    named = [
        f"`{task_id}` [{condition}] run {run.get('run_index', 1)}"
        for task_id, conditions in by_task.items()
        for condition in arms.names
        for run in conditions.get(condition, [])
        if run.get("truncated")
    ]
    if not named:
        return ["Truncated runs: none.", ""]
    return [
        *wrap_prose(
            f"Truncated runs ({len(named)}): {', '.join(named)}. Each ended with background "
            "work outstanding or a scheduled wakeup that cannot fire under non-interactive "
            "`claude -p`, so it was graded on whatever it had said by then. These are "
            "excluded from the medians and the delta above."
        ),
        "",
    ]


def failure_section(
    by_task: dict[str, dict[str, list[dict[str, Any]]]], runs_per_condition: int, arms: Arms
) -> list[str]:
    """Render the per-run list of failed assertion ids."""
    lines = ["## Assertions failed, by run", ""]
    if runs_per_condition > 1:
        lines += [
            "An assertion is listed when any run of that condition failed it, so this is the",
            "union across runs rather than one run's result.",
            "",
        ]
    for task_id, conditions in by_task.items():
        for condition in arms.names:
            # Truncated runs are left out here too: an assertion they failed reports
            # where the run stopped, not what the skill did about it.
            runs = conditions.get(condition, [])
            finished = graded_runs(runs)
            failures = failed_ids(finished)
            if not runs:
                rendered = "not run"
            elif not finished:
                # "none" here would read as a clean sweep. A condition with no finished run
                # has no failure list to give, the same distinction `verdict` draws.
                rendered = "not measured"
            else:
                rendered = ", ".join(f"`{name}`" for name in failures) if failures else "none"
            lines += wrap_prose(f"- `{task_id}` [{condition}]: {rendered}", indent="  ")
    lines.append("")
    return lines


def report_source(root: Path, stamp: str, *, graded: bool) -> list[str]:
    """Return the report header lines that name the files its numbers are read from."""
    triggers = f"`results/raw/{stamp}/triggers/trigger-outcomes.json`"
    if not graded:
        return [
            "Generated by `evals/run_eval.py report`. Every number below is read from",
            f"{triggers}.",
        ]
    lines = [
        "Generated by `evals/run_eval.py report`. Every number below is read from a",
        f"`grade.json` under `results/raw/{stamp}/`, and every assertion is a command run in",
        "the finished workspace or a regex over the run transcript.",
    ]
    if (root / "triggers" / "trigger-outcomes.json").is_file():
        lines += ["The trigger accuracy is read from", f"{triggers} instead."]
    return lines


def spread(values: list[int | None]) -> str:
    """Render a measurement as its median with the observed range, or n/a with no count."""
    counted = [value for value in values if value is not None]
    if not counted:
        return "n/a"
    middle = f"{median(counted):,.0f}"
    if len(counted) == 1:
        return middle
    return f"{middle} ({min(counted):,}{RANGE_DASH}{max(counted):,})"


def measurement_section(
    by_task: dict[str, dict[str, list[dict[str, Any]]]], names: Sequence[str]
) -> list[str]:
    """Render lines added and output tokens per task and arm, which are measured, not asserted.

    A cell is the median over the runs that finished, with the observed range. The total row
    sums those medians over the tasks graded in every arm, so each arm is totalled over the same
    tasks and a task one arm lost to an abort or a truncation does not tilt the comparison.
    """
    lines = [
        "## Size and output tokens",
        "",
        "Lines added counts the lines the run added against the commit it started from, tests",
        "included, with lock files and tool output left out. Neither figure is an assertion.",
        "The last two columns apply to the `doc` arm: the runs that opened the instructions",
        "document, and the files from the copied library besides it that the runs opened.",
        "",
        "| Task | Arm | Lines added | Lines deleted | Output tokens | Document read | Other read |",
        "|---|---|---|---|---|---|---|",
    ]
    graded = {
        task_id: {name: graded_runs(conditions.get(name, [])) for name in names}
        for task_id, conditions in by_task.items()
    }
    common = [task_id for task_id, arms in graded.items() if all(arms.values())]
    totals = {name: [0.0, 0.0, 0.0] for name in names}
    for task_id, arms in graded.items():
        for name, finished in arms.items():
            if not finished:
                continue
            cells = [
                spread([run.get("lines_added") for run in finished]),
                spread([run.get("lines_deleted") for run in finished]),
                spread([run.get("output_tokens") for run in finished]),
            ]
            read = f"{sum(1 for run in finished if run.get('doc_read'))} of {len(finished)}"
            other = sum(run.get("standards_read", 0) for run in finished)
            lines.append(
                f"| `{task_id}` | {name} | {' | '.join(cells)} | "
                f"{read if name == 'doc' else 'n/a'} | {other if name == 'doc' else 'n/a'} |"
            )
            if task_id in common:
                for index, key in enumerate(("lines_added", "lines_deleted", "output_tokens")):
                    values = [run[key] for run in finished if run.get(key) is not None]
                    totals[name][index] += median(values) if values else 0
    for name in names:
        added, deleted, tokens = totals[name]
        lines.append(
            f"| all {len(common)} task(s) graded in every arm | {name} | {added:,.0f} | "
            f"{deleted:,.0f} | {tokens:,.0f} | | |"
        )
    lines.append("")
    return lines


def instructions_cost_section(
    by_task: dict[str, dict[str, list[dict[str, Any]]]], arms: Arms
) -> list[str]:
    """Render what each arm of a pair cost, without the skill report's cost-per-gain framing.

    Every arm scoring full marks is the outcome a size study wants, so a cost per assertion
    gained would misread it.
    """
    totals = {
        condition: sum(
            run["cost_usd"] or 0
            for conditions in by_task.values()
            for run in conditions.get(condition, [])
        )
        for condition in arms.names
    }
    return [
        "## Cost",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Total {arms.control} cost | ${totals[arms.control]:.2f} |",
        f"| Total {arms.treatment} cost | ${totals[arms.treatment]:.2f} |",
        "",
    ]


def instructions_sections(
    by_task: dict[str, dict[str, list[dict[str, Any]]]], runs_per_condition: int
) -> list[str]:
    """Render an instructions suite as one block per pairwise comparison, then its sizes.

    Each block reuses the skill suite's table and failure sections, with its headings prefixed
    by the comparison so the document keeps unique headings. The skill report's verdict prose is
    left out: an arm scoring full marks while writing less is the result sought here, so a
    zero correctness delta is not a failure to discriminate and gains no "improvement".
    """
    present = {name for conditions in by_task.values() for name in conditions}
    lines: list[str] = []
    for arms in INSTRUCTIONS_PAIRS:
        if not set(arms.names) <= present:
            continue
        title = f"{arms.treatment_label} against {arms.control_label.lower()}"
        table, _ = task_table(by_task, runs_per_condition, arms)
        block = [
            *table,
            *truncated_section(by_task, arms),
            *aborted_section(by_task, arms),
            *switched_section(by_task, arms),
            *failure_section(by_task, runs_per_condition, arms),
            *instructions_cost_section(by_task, arms),
        ]
        lines += [re.sub(r"^## ", f"## {title}: ", line) for line in block]
    return [
        *lines,
        *measurement_section(by_task, [n for n in INSTRUCTIONS_ARM_NAMES if n in present]),
    ]


def skill_sections(
    skill: str,
    stamp: str,
    by_task: dict[str, dict[str, list[dict[str, Any]]]],
    runs_per_condition: int,
) -> list[str]:
    """Render the task, cost and routing sections of a skill or agent-template suite."""
    lines: list[str] = []
    arms = arms_for(skill, stamp)
    table, total_delta = task_table(by_task, runs_per_condition, arms)
    lines += table
    lines += truncated_section(by_task, arms)
    lines += aborted_section(by_task, arms)
    lines += switched_section(by_task, arms)
    lines += undiscriminating(by_task, arms)
    if total_delta == 0:
        lines += [
            f"{arms.subject.capitalize()} produced no net measurable improvement on these tasks.",
            "",
        ]

    lines += failure_section(by_task, runs_per_condition, arms)

    lines += [
        "## Run cost and length",
        "",
        "| Task | Condition | Turns | Cost (USD) |",
        "|---|---|---|---|",
    ]
    for task_id, conditions in by_task.items():
        for condition in arms.names:
            for outcome in conditions.get(condition, []):
                label = condition
                if runs_per_condition > 1:
                    label = f"{condition} run {outcome.get('run_index', 1)}"
                cost = outcome["cost_usd"] or 0
                lines.append(f"| `{task_id}` | {label} | {outcome['num_turns']} | {cost:.2f} |")
    lines.append("")

    lines += cost_section(by_task, total_delta, arms)
    # An agent-template suite has no description to route, so it has no probes to report.
    if arms == SKILL_ARMS:
        lines += trigger_section(skill, stamp)
    return lines


def render_report(skill: str, stamp: str) -> str:
    """Render the Markdown results file for one dated run of one skill."""
    root = results_root(skill, stamp)
    outcomes_path = root / "task-outcomes.json"
    outcomes = (
        json.loads(outcomes_path.read_text(encoding="utf-8")) if outcomes_path.is_file() else []
    )
    by_task: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for outcome in outcomes:
        by_task.setdefault(outcome["task"], {}).setdefault(outcome["condition"], []).append(outcome)
    runs_per_condition = max(
        (len(runs) for conditions in by_task.values() for runs in conditions.values()), default=1
    )

    lines = [
        f"# {skill} eval results, {stamp}",
        "",
        *report_source(root, stamp, graded=bool(by_task)),
        "",
    ]
    revision_path = root / "source-revision.json"
    revision = (
        json.loads(revision_path.read_text(encoding="utf-8")) if revision_path.is_file() else {}
    )
    if revision.get("ancestor_instructions"):
        listed = ", ".join(f"`{path}`" for path in revision["ancestor_instructions"])
        lines += [
            *wrap_prose(
                f"Both conditions loaded instruction files from above the run directory: "
                f"{listed}. The baseline is therefore not an agent without guidance, and a "
                "delta here measures the skill on top of that guidance."
            ),
            "",
        ]
    # A stamp can hold trigger probes alone, as when only a description is under test. Emit
    # the task sections only when there are graded task runs, rather than a table of zeroes
    # that reads as a measured result.
    if not by_task:
        lines += [
            "No task runs were graded under this stamp; the trigger measurement below stands",
            "on its own.",
            "",
        ]
        return "\n".join(lines + trigger_section(skill, stamp))

    lines += measured_on(outcomes, "Tasks")
    if is_instructions_suite(skill):
        sections = instructions_sections(by_task, runs_per_condition)
    else:
        sections = skill_sections(skill, stamp, by_task, runs_per_condition)
    return "\n".join(lines + sections)


def cmd_report(args: argparse.Namespace) -> int:
    """Write the Markdown results file for one dated run of one skill."""
    stamp = args.stamp or today()
    destination = EVALS_DIR / args.skill / "results" / f"{stamp}.md"
    destination.write_text(render_report(args.skill, stamp), encoding="utf-8")
    print(f"wrote {destination.relative_to(REPO_ROOT)}")
    return 0


def add_effort_argument(parser: argparse.ArgumentParser) -> None:
    """Add the effort option every subcommand that starts a run shares."""
    parser.add_argument(
        "--effort",
        choices=EFFORT_LEVELS,
        default=DEFAULT_EFFORT,
        help=f"effort level for each run (default: {DEFAULT_EFFORT})",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the subcommands."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Alone in taking no required --skill: scrubbing is a property of the whole results
    # tree, and the useful default is to sweep all of it rather than one skill at a time.
    scrub_parser = subparsers.add_parser("scrub", help=cmd_scrub.__doc__)
    scrub_parser.add_argument("--skill", default="", help="limit to one skill, default all")
    scrub_parser.set_defaults(handler=cmd_scrub)

    for name, handler, model in (
        ("tasks", cmd_tasks, DEFAULT_TASK_MODEL),
        ("triggers", cmd_triggers, DEFAULT_TRIGGER_MODEL),
        ("report", cmd_report, ""),
        ("regrade", cmd_regrade, ""),
        ("snapshot", cmd_snapshot, ""),
    ):
        sub = subparsers.add_parser(name, help=handler.__doc__)
        sub.add_argument(
            "--skill",
            required=True,
            help="suite directory under evals/: a skill name, or agents/<template>",
        )
        sub.add_argument("--stamp", default="", help="results date stamp, defaults to today (UTC)")
        sub.set_defaults(handler=handler)
        # Both subcommands that execute an assertion command carry the waiver flag, and
        # nothing else does: `report` and `snapshot` read what a graded run already wrote.
        if name in {"tasks", "regrade"}:
            sub.add_argument(
                "--graders-reviewed",
                action="store_true",
                help="proceed after reading the assertion commands this run will execute",
            )
        if name in {"report", "regrade", "snapshot"}:
            continue
        sub.add_argument(
            "--allow-ancestor-instructions",
            action="store_true",
            help="run although a CLAUDE.md above evals/ loads into both conditions",
        )
        sub.add_argument("--model", default=model, help=f"model for each run (default: {model})")
        add_effort_argument(sub)
        sub.add_argument("--parallel", type=int, default=4, help="concurrent runs (default: 4)")
        if name == "tasks":
            sub.add_argument("--task", action="append", help="run only this task id, repeatable")
            sub.add_argument(
                "--runs",
                type=int,
                default=1,
                help="runs per condition, reported as median and range (default: 1)",
            )
            sub.add_argument(
                "--all-tools",
                action="store_true",
                help=f"give each run every tool instead of the allowlist ({TASK_TOOLS})",
            )
        if name == "triggers":
            sub.add_argument(
                "--runs", type=int, default=1, help="passes per probe, majority wins (default: 1)"
            )

    instructions_parser = subparsers.add_parser(
        "instructions-tasks", help=cmd_instructions_tasks.__doc__
    )
    instructions_parser.add_argument(
        "--suite", required=True, help="an instructions-document suite under evals/"
    )
    instructions_parser.add_argument(
        "--stamp", default="", help="results date stamp, default today"
    )
    instructions_parser.add_argument(
        "--model",
        default=DEFAULT_TASK_MODEL,
        help=f"model for each run (default: {DEFAULT_TASK_MODEL})",
    )
    add_effort_argument(instructions_parser)
    instructions_parser.add_argument("--parallel", type=int, default=4, help="concurrent runs")
    instructions_parser.add_argument(
        "--task", action="append", help="run only this task id, repeatable"
    )
    instructions_parser.add_argument("--runs", type=int, default=1, help="runs per arm")
    instructions_parser.add_argument(
        "--allow-ancestor-instructions",
        action="store_true",
        help="run although a CLAUDE.md above evals/ loads into every arm",
    )
    instructions_parser.add_argument(
        "--graders-reviewed",
        action="store_true",
        help="proceed after reading the assertion commands this run will execute",
    )
    instructions_parser.set_defaults(handler=cmd_instructions_tasks)

    agent_parser = subparsers.add_parser("agent-tasks", help=cmd_agent_tasks.__doc__)
    agent_parser.add_argument(
        "--template", required=True, help="agent template name, a suite under evals/agents/"
    )
    agent_parser.add_argument("--stamp", default="", help="results date stamp, default today")
    agent_parser.add_argument(
        "--model",
        default=DEFAULT_TASK_MODEL,
        help=f"model for each run (default: {DEFAULT_TASK_MODEL})",
    )
    add_effort_argument(agent_parser)
    agent_parser.add_argument("--parallel", type=int, default=4, help="concurrent runs")
    agent_parser.add_argument("--task", action="append", help="run only this task id, repeatable")
    agent_parser.add_argument("--runs", type=int, default=1, help="runs per condition")
    agent_parser.add_argument(
        "--comparison",
        choices=sorted(AGENT_COMPARISONS),
        default="",
        help="comparison to run, one the suite declares (default: the first it declares, "
        "anchored-blind for a suite that declares none); any other writes under "
        "<stamp>--<comparison>",
    )
    agent_parser.add_argument(
        "--allow-ancestor-instructions",
        action="store_true",
        help="run although a CLAUDE.md above evals/ loads into both conditions",
    )
    agent_parser.add_argument(
        "--graders-reviewed",
        action="store_true",
        help="proceed after reading the assertion commands this run will execute",
    )
    agent_parser.set_defaults(handler=cmd_agent_tasks)

    return parser


def main() -> int:
    """Parse arguments and dispatch to the selected subcommand."""
    args = build_parser().parse_args()
    return int(args.handler(args))


if __name__ == "__main__":
    sys.exit(main())
