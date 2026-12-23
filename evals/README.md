# Evals

Measurements of whether the skills in this repository change what an agent produces, and
whether their `description` fields route the right tasks to them. A skill that is
structurally correct is not necessarily a skill that does anything; this directory exists to
tell the difference.

## Current state, 2026-11-27

`github-actions-security` was measured on 2026-11-26 at `2b32dee`, a net of 18 assertions over seven
tasks at 1.9x the cost, against 37 on 2026-10-24. Baseline scores rose on six of the seven tasks on
the same model, and the cause is not established. `gas-08-imposter-pin` was run on 2026-11-27 at
`159d056` and scored 7/7 in every run of both conditions, so it is a regression check rather than
evidence of an effect. `github-organization-governance` scored a net of 2 on 2026-11-26 at
`2b32dee`, against 4 on 2026-11-05. All ten trigger probes of both suites routed correctly.
`github-repository-security` has one stamp, 2026-11-05 at `fc9be01`, with a net of 11. The last two
suites run against `evals/gh_stub.py`, a stand-in `gh` serving each task's `github-state/` file.

The rest of this section describes the state on 2026-10-28, and later stamps of the other suites are
not summarized here. At that date every latest stamp was current.
`terraform-secure-iac` was re-measured on 2026-10-28 at `6c6960f`.
`bash-secure-scripting` was re-measured on 2026-10-25 at `9c1e137`, after the harness change that
sends the prompt on stdin. `github-actions-security`, `python-secure-coding`, `minimal-change`
and the `python-security-verifier` suite were re-measured on 2026-10-24 at `56262a6`. Every run
kept the checkout's `AGENTS.md` and the caller's Claude Code variables out. The other three skill
suites were measured on 2026-10-06 and 2026-10-07.
Each stamp comes from a fresh clone of a committed revision with no modified files and no ancestor
`CLAUDE.md`, and the checker reports no staleness.

`terraform-secure-iac` was first run on 2026-10-26 at `aa09ae6` and re-measured on 2026-10-28 at
`6c6960f`, three runs per condition both times. The second run, from a fresh clone, gives 18/18
against 18/18 on `tsi-01-remote-state`, 10/11 against 11/11 on `tsi-02-orders-database`, 10/12
against 11/12 on `tsi-03-network-modules` and 14/14 against 14/14 on `tsi-04-ci-apply-role`, a net
of 2 assertions. The first run's gaps of 1 on `tsi-01` and 3 on `tsi-03` did not repeat at that
size, so read the skill's effect here as small. Only `tsi-03` separates the conditions without
overlapping ranges. Two `tsi-04` graders failed the one run per condition that built the OIDC
condition key from a variable; they now accept an interpolated key, and neither fails in the second
run. All ten trigger probes routed correctly in all three passes after each description gained a
clause naming the other terraform skill; the first run misrouted two probes, formatting HCL in a
README and writing a `terraform test` file. `checkov` was not installed when the tasks ran, so
`iam-checks-clean` was regraded in the finished workspaces after installing it, with the agents'
output unchanged. Until 2026-11-01 no run could finish `terraform validate`, because the provider
socket path exceeded the 108-byte limit; the sandbox now sets a short `TMPDIR`, and `validate`
passes in the 2026-11-01 runs.

`terraform-testing` has a five-task suite and a stamp, `2026-11-05` at `966b828`, where the
skill scored 7 assertions better at 1.4x the cost and routed all ten probes correctly. Only `tt-03`
(+4) and `tt-04` (+1) separate, `tt-01` scores full marks in both conditions, and the skill did not
fire on `tt-05`. Of the twelve agent templates,
`python-security-verifier`, `requirements-analyst` and `evidence-synthesizer` have a suite, and
the last two were first run on 2026-10-26 at `52d4ed8`, where neither separated from its no-agent
arm. The verifier's 2026-10-08 stamp re-ran the same
tasks as 2026-10-07, unchanged, because adding `comparisons` to `tasks.json` invalidated the prior
stamp; it scored full marks in both conditions on every task, as the 2026-10-06 and 2026-10-07
stamps did, and the 2026-10-24 stamp did again. The claim it tests from
`instructions/agent_configuration_instructions.md`, that a fixer's summary anchors the verifier, is
therefore neither shown nor ruled out at the suite's present difficulty, and the suite cannot show
whether the reasoning discipline changes anything.
Its `discipline-ablation` comparison is implemented for that and has not been run.

`scripts/check_evals.py --strict` still fails, on the unmeasured templates and the stale stamps.

Open work, as of 2026-11-27:

- Two `terraform-secure-iac` graders, `trust-audience-pinned` and `apply-trust-pinned-to-main`,
  miss a condition key built from a variable. Fixing them invalidates the 2026-10-26 stamp.
- No eval measures the content-only gate. It has its own `--self-test`, which is not a measurement
  of a skill.

## Layout

```text
evals/
  run_eval.py            The harness: tasks, triggers, and report subcommands
  probe-sandbox/         A mixed repository the trigger probes run against
  <skill>/
    tasks.json           4 to 8 realistic multi-step task prompts
    assertions.json      Objective pass/fail checks per task, derived from the skill
    trigger-eval.json    10 routing probes, 5 in scope and 5 adjacent but out of scope
    fixtures/<task-id>/  The starting repository for one task
    results/<date>.md    The rendered results
    results/raw/<date>/  Transcripts, workspaces, and per-run grades
    incidents/<name>.md  An observed failure, its evidence, and what was done about it
  agents/<template>/     A suite for one agent template, described below
```

## How a task eval works

Each task runs twice against an identical copy of its fixture. The only difference between
the two runs is a single-skill plugin passed with `--plugin-dir`, built from the skill under
test plus `instructions/`, exactly as a real plugin install would resolve. Both runs load
`--setting-sources project` so the user's own settings and installed plugins stay out of
both arms. The result is that any difference is attributable to the skill, and `skills_used`
in each `grade.json` records whether it actually fired.

Neither that flag nor the per-run `CLAUDE_CONFIG_DIR` keeps out an instruction file sitting in
an ancestor of the run directory, because Claude Code walks up from its working directory and
loads `CLAUDE.md`, `CLAUDE.local.md` and `.claude/CLAUDE.md` wherever it finds them. A checkout
under `$HOME` has `~/.claude/CLAUDE.md` as such an ancestor, and ten transcripts across the
2026-09-13 stamps, in both conditions, end on wording taken from one. A probe on 2026-10-06,
with a private `CLAUDE_CONFIG_DIR` and `--setting-sources project`, quoted that file when run
from `evals/` and found nothing when run from `/tmp`. `tasks`, `triggers` and `agent-tasks`
therefore refuse to start while any of those files exists above `evals/`. Run from a checkout
outside those directories, or pass `--allow-ancestor-instructions` to measure anyway, in which
case the paths are recorded in `source-revision.json` and the rendered report states that the
baseline ran with that guidance.

`AGENTS.md` takes a different route. Claude Code loads it through a builtin plugin,
`cc-plugin-agents-md`, from the working directory or an ancestor, and only where the project has
no `CLAUDE.md`. That spares the `doc` and `plain` arms and exposes every other condition, so this
repository's own `AGENTS.md` was loaded into the baseline arm of the 2026-10-20 minimal-change
stamp. Refusing to start would rule out every run from a checkout of this repository, so each run
disables the plugin through `--settings` instead, and the harness stops when a transcript shows it
loaded anyway. `evals/minimal-change/incidents/baseline-reads-checkout.md` holds the evidence.

The caller's environment is the third route. A harness started from inside a Claude Code session
inherits that session's variables, and they reach every run: from a cloud session on 2026-10-24,
a run picked up two of the session's skills and three event types its transcript would not
otherwise contain. Each run therefore drops every variable whose name starts with `CLAUDE`, except
the provider, credential, and mTLS variables listed in `INHERITED_CLAUDE_VARIABLES` in
`run_eval.py`. A provider variable missing from that list fails a run at authentication rather
than changing it quietly. The stamps from 2026-09-13 to 2026-10-20 were all started from inside a
session and show neither effect, which rules out those two and not a setting a transcript does
not record, such as the reasoning effort.

Assertions are of two kinds, and neither asks for a judgment: a `workspace_command` runs in
the finished workspace and passes on exit 0, and a regex kind matches against the run's
transcript, its Bash commands, or its final message. Each carries a `source` field naming the
line of the skill it comes from. `$EVAL_BASE_SHA` is exported to every grading command as the
commit the fixture started at, so "which files did this run change" is answerable.

A task run acts on its workspace without a permission prompt, because `claude -p` cannot
answer one and a denied call would be recorded as a skill that did not act. What bounds the
run is therefore the tool list rather than the permission mode: `TASK_TOOLS` in
`run_eval.py` allows Bash, the file tools, and `Skill`, and nothing else. A fixture is
attacker-shaped input by construction, since every one of them plants the flaw its eval
measures, and the allowlist keeps a run that reads one from reaching the rest of the tool
surface. Pass `--all-tools` to measure a task against every tool the CLI offers instead.

Bash alone reaches any path, so the tool list does not bound where a run writes. Every run and
every grading command therefore runs under `bwrap`, which the harness requires and checks before
the first run. The filesystem is read-only except for the run's own directory and its `TMPDIR`.
This repository is replaced by an empty tree, so a run sees neither other runs nor its
assertions. `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.config/gh`, `/run/user/<uid>` and the caller's
`~/.claude` are hidden, except for the credentials file. Each run has its own process namespace,
so a pattern kill cannot reach a sibling run. The network and the Docker socket stay reachable.

## Agent-template suites

A skill suite asks whether a skill changes what an agent produces. An agent-template suite under
`evals/agents/<template>/` asks whether a template holds the rule it was written for or changes
what an agent produces, and its two conditions differ in the invocation or in what is installed.
Which two is a comparison, declared in the suite's `tasks.json` as `comparisons`. The first one
declared is the default, a suite that declares none gets `anchored-blind`, and
`agent-tasks --comparison <name>` runs another declared one.

| Comparison | Control | Treatment | Suites |
|---|---|---|---|
| `anchored-blind` | The template, and the fixer's summary in the prompt | The template, and the summary withheld | `python-security-verifier` |
| `template-vs-no-agent` | No agent, with `TASK_TOOLS` | The adapted template as the session's agent | `requirements-analyst`, `evidence-synthesizer` |
| `discipline-ablation` | The template with its `## Reasoning discipline` section removed | The template as shipped | `python-security-verifier`, available to any suite |

The delta in every report is treatment minus control. `anchored-blind` measures the claim that
"Splitting a Fixer from a Verifier" in `instructions/agent_configuration_instructions.md` makes:
that a verifier given the fixer's summary is anchored into agreeing with it.
`template-vs-no-agent` measures the whole template, so its treatment differs from its control in
the role text, the discipline section and the tool allowlist, the template's own `tools:` line
against `TASK_TOOLS`, and a difference between the two cannot be attributed to any one of them.
`discipline-ablation` isolates the section and gives both conditions the same prompt and the
same tools; on a patch task it uses the blind prompt.

A comparison other than a suite's default writes under the stamp `<date>--<comparison>`, so
`results/raw/2026-10-08--discipline-ablation/` and `results/2026-10-08--discipline-ablation.md`
sit beside the default's `2026-10-08` and never replace it. `report`, `regrade` and `snapshot`
read the comparison from that suffix, so they take the full stamp in `--stamp`.

A suite's tasks are all one of two shapes. A patch task names a fixture, which is the repository
before a fix, and a `patch` under `patches/<task-id>.patch`, which is the fix. `agent-tasks`
copies the fixture, installs the template (adapted as README.md tells a consuming project to
adapt it for a submodule install, which handles a template that reads a skill, one that reads
only `<submodule>/instructions/...`, or both), commits, applies the patch as the fixer's own
commit, and runs `claude -p --agent <template>` with the template's `tools:` line as the
allowlist. `$EVAL_BASE_SHA` is the fixer's commit, so a grader asking what the run changed sees
only what the verifier did. A brief task has a `request` or a `question`, and the `sources` it
names under its fixture, with no patch. The suite states a `brief_intro` and a
`final_line_request` in `tasks.json`, and the prompt is those two and the task, identical in both
conditions. Its `$EVAL_BASE_SHA` is the workspace as the run started.

```sh
python3 evals/run_eval.py agent-tasks --template python-security-verifier --runs 3
python3 evals/run_eval.py agent-tasks --template python-security-verifier --runs 3 \
    --comparison discipline-ablation
python3 evals/run_eval.py agent-tasks --template requirements-analyst --runs 3
python3 evals/run_eval.py report --skill agents/python-security-verifier
python3 evals/run_eval.py report --skill agents/python-security-verifier \
    --stamp 2026-10-08--discipline-ablation
```

`report`, `regrade` and `snapshot` take the suite as `--skill agents/<template>`. The grader review
gate applies unchanged, since the suite's `assertions.json`, `tasks.json`, `fixtures/` and
`patches/`, and `run_eval.py`, are the files it compares. `scripts/check_evals.py` holds these
suites to the same structural rules, with a patch task's `request` and `fixer_summary` or a brief
task's `request` or `question` and `sources` in place of a prompt, each declared comparison checked
against the tasks, and no routing probes. It reports a suite that has never been run as unmeasured
rather than failing it, since only a paid run can render the results file. It reports every template
with no suite the same way.

## Trigger-only suites

A suite holding `trigger-eval.json` and neither `tasks.json` nor `assertions.json` measures how a
skill routes and nothing it does once it fires. `scripts/check_evals.py` holds it to the probe,
README, and freshness rules, and reports it as unmeasured twice: once for having no task suite, and
once more until a trigger run has been rendered, since only a paid run can render the results file.
`triggers` writes its raw outcomes, `report` renders them, and `tasks` needs a `tasks.json`.

## Instructions-document suites

A skill suite asks whether a skill changes what an agent produces. An instructions-document suite
asks the same of a standing standard in `instructions/`, which has no description to route on and
is applied only when a project's `CLAUDE.md` points at it. A suite is recognized by its
`tasks.json` naming an `instructions` file, and it lives at `evals/<name>/` beside the skill
suites. It has no `trigger-eval.json`, and `scripts/check_evals.py` neither requires nor looks
for one.

Each task runs in up to three arms on identical fixture copies, declared in `tasks.json` as
`arms`, which starts with `baseline`:

| Arm | What the workspace holds |
|---|---|
| `baseline` | The fixture alone. |
| `doc` | A project `CLAUDE.md` that points at the document, and copies of `instructions/` and `skills/` under `.agent-standards/`, the way a consumer installs it as a submodule. |
| `plain` | A project `CLAUDE.md` holding one sentence, stated in `tasks.json` as `plain`, that asks for the smallest complete change. |

The `plain` arm exists because a document that beats no instruction at all has not shown that it
beats a sentence. The files an arm receives are committed to the workspace before the run, so
none counts as a line the run added. The `doc` arm receives `instructions/` and `skills/` under
`.agent-standards/`, as a submodule install lays them out, so the document's references to
sibling files resolve. That adds a text tree the other arms lack, which a grader that searches
the whole workspace can reach, and the pointer is a plain sentence the agent has to follow, while
the `plain` sentence is always in context. A difference between the two therefore mixes the
document's content with whether the agent opened it, and the document-read and other-read
columns separate them. Only the named instructions file is checked for freshness, not the
siblings the arm also copies.
A fixture may hold no `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `.claude` or symbolic link,
because the first four would load into the baseline too and a copy would follow the last. Task ids
and the suite name must be plain names, since they become path components.

```sh
python3 evals/run_eval.py instructions-tasks --suite <name> --runs 3 --parallel 5
python3 evals/run_eval.py report --skill <name>
```

`report`, `regrade` and `snapshot` take the suite as `--skill <name>`. The report holds one block
for each pair of declared arms, `Doc against baseline`, `Plain against baseline` and `Doc
against plain`, each built by the functions a skill suite uses, so a delta reads the same way.
Two measurements follow the blocks. Neither is an assertion. Lines added is the size of the
run's diff against the commit it started from, tests included, counted through a throwaway
index so the workspace stays as graded. The deletions are recorded beside it. Output tokens come
from the `result` event of the transcript. The same table counts, for the `doc` arm, the runs whose
file reads or shell commands named the document, and the other files from the copied library they
opened. A command that only names the file counts as a read, so the count is an upper bound. An arm
whose runs never named it measured nothing about it.

The first suite, `minimal-change`, is described in its own README, which also states its
limits. Its 2026-10-20 and 2026-10-24 stamps compared `instructions/minimal_change_instructions.md`
with no instruction and with one sentence, the second with the baseline kept clear of this
repository's `AGENTS.md`, and gave the same result, which the instructions table of the repository
README summarizes. Its two 2026-10-27 stamps measured two rewordings of the document for the
`mc-05-save-settings` incident, `evals/minimal-change/incidents/mc-05-never-cut-disclosed.md`,
and neither changed the result. Its two 2026-10-28 stamps reran that task alone on the unchanged
document, and its two 2026-10-29 stamps reran it at the same revision on two older Claude Code
versions; the incident record gives their result.

An instructions suite can be neither stale-checked against a skill nor routed, so
`scripts/check_evals.py` compares a stamp against the instructions file, `tasks.json` and
`assertions.json`, and reports a suite that has never run as unmeasured.

## Running them

```sh
# Tools the fixtures need, kept out of the caller's own PATH
export UV_TOOL_BIN_DIR=/tmp/eval-bin UV_TOOL_DIR=/tmp/eval-tools
uv tool install ansible-lint && uv tool install zizmor
export EVAL_TOOL_BIN=/tmp/eval-bin

# The bash skills grade with shellcheck, and bash-testing's bt-02 with bats. Both come
# from the system package manager rather than uv; without shellcheck the bash assertions
# fail in both arms, and bt-02's suite assertion passes vacuously without bats.

# ansible-verification-loop's avl-07 grades by building the collection, which needs
# ansible-galaxy. `uv tool install ansible-lint` does not expose it, since it publishes
# only its own entry point, so ansible-core is installed as a tool of its own.
uv tool install ansible-core

# terraform-secure-iac grades with terraform, from the system package manager, and with checkov.
uv tool install checkov

python3 evals/run_eval.py tasks    --skill python-secure-coding --model claude-sonnet-5-6 --parallel 5
python3 evals/run_eval.py triggers --skill python-secure-coding --model claude-sonnet-5-6 --parallel 5
python3 evals/run_eval.py report   --skill python-secure-coding
```

`report` regenerates `results/<date>.md` from the graded runs, so the checked-in results file
is never written by hand.

Every subcommand that starts a run takes `--model` and `--effort`, and each `grade.json` records
both beside the model that answered. Name a full model ID. An alias such as `sonnet` follows the
current release, so the same command measures another model after an upgrade, and the level a run
gets without `--effort` is the default of whichever model that is. The defaults are pinned in
`run_eval.py` for the same reason. Moving them to a new release makes the next stamp a new
baseline: compare its two conditions with each other, not its scores with an older stamp's.

### The grader review gate

An assertion of kind `workspace_command` is handed to a shell by `run_grader`, in a process whose
HOME holds a symlink to the credentials that authenticate the run. Whoever writes that string
chooses what runs on this machine. `tasks`, `agent-tasks` and `regrade`, the three subcommands
that execute one, therefore refuse to start when a suite's `assertions.json`, `tasks.json`,
`fixtures/` or `patches/`, or `run_eval.py`, differs from `origin/main`, falling back to `main`:

```sh
python3 evals/run_eval.py tasks --skill python-testing
# refusing to grade python-testing: 1 grader-bearing path(s) differ from origin/main
```

The refusal lists every path that differs and the `workspace_command` strings that are new or
changed against the baseline, which is what a review of them consists of. Read those, then pass
`--graders-reviewed` to proceed. `instructions-tasks` carries the gate too.
The comparison is against the working tree rather than `HEAD`, so it covers a contributor's branch
and a patch applied locally alike, and it fires on uncommitted edits to a suite of one's own. That
is the intended cost: the flag is an assertion that a human read the commands, and it is recorded
in the run's output when it is used.

### What gets committed, and what is stripped from it

A transcript records the absolute paths, `ls -l` owner columns and hostname of whichever
machine the run happened on, none of which is a property of the skill under test. Transcripts,
diffs and final responses are therefore scrubbed as they are written, and `scrub` re-applies
the same substitutions to anything already stored:

```sh
python3 evals/run_eval.py scrub                 # whole results tree
python3 evals/run_eval.py scrub --skill python-secure-coding
```

The substitutions are derived from the environment rather than hardcoded, so they work for any
contributor, and they are deliberately not a single blanket redaction. The repository checkout
becomes `/repo` and everything else under the real home becomes `/home/user`, because the
difference between those two is the evidence: a path under `/repo` stayed inside the run's own
directory, and one under `/home/user` reached out into the home the run was supposed to be
isolated from. Collapsing both to one token would erase exactly what the isolation results are
there to show. Sibling checkouts become `/home/user/other-checkout`, since naming what else
happens to be cloned on the machine proves nothing.

`scrub` is idempotent, so running it over an already-scrubbed tree reports zero changes, which
is what makes it usable as a check before committing results.

A finished workspace is a git repository carrying build artifacts, a `.venv` among them, so it
is gitignored rather than committed. `snapshot` reduces each one to a diff against the fixture's
baseline commit, which is the form the evidence is committed in:

```sh
python3 evals/run_eval.py snapshot --skill python-secure-coding
```

### Correcting a grade without re-running

`regrade` re-scores stored runs against the current `assertions.json` and calls no model, so
fixing a faulty assertion costs nothing and leaves the transcripts untouched:

```sh
python3 evals/run_eval.py regrade --skill python-secure-coding
```

It re-runs the assertion commands only where the workspace is still on disk. In a fresh clone
it is not, and the run is then reclassified from its transcript alone, which is how a stamp
graded before the truncation policy existed comes to report its truncated runs. Follow a
regrade with `report` to rewrite the results file.

### Repeating a measurement

Both measuring subcommands take `--runs N`. A single run cannot separate a skill's effect from
the variance of the model, so anything meant to be read as a difference should be repeated.

```sh
python3 evals/run_eval.py tasks    --skill python-secure-coding --runs 3 --parallel 6
python3 evals/run_eval.py triggers --skill python-secure-coding --runs 3 --parallel 6
```

`--task <id>`, which `tasks` and `instructions-tasks` take and which may be repeated, runs only the
named tasks, in every condition. The stamp then holds fewer tasks than `tasks.json`, so the
freshness check judges each task by the newest stamp that graded it, and a finding against an
older stamp names the tasks it still stands for. Two stamps of one day are ordered by when the
revision each measured was committed, because a suffix alone sorts after the plain stamp. Give such
a run its own `--stamp` and do not read it as a re-run of the suite.

Each run gets its own directory, `results/raw/<date>/<task>/<condition>/run-<n>/` for tasks and
`results/raw/<date>/triggers/<probe>/run-<n>/` for probes, its own copy of the fixture, and its
own grading. Nothing is shared between them. With `--runs 1` the layout is the flat one it has
always been, so an existing stamp regrades and reports unchanged.

The report then gives each condition as a median with the observed range behind it, and the
delta between the two medians. A delta whose two ranges overlap is marked *no reliable
difference*: at least one pairing of runs shows no difference at all, so the medians are not
separated by the runs that were done. A probe counts correct when it routes correctly in more
than half of its passes.

## Validating a suite

`scripts/check_evals.py` checks every suite in this directory without calling a model:

```sh
python3 scripts/check_evals.py           # structural problems fail, staleness is reported
python3 scripts/check_evals.py --strict  # unmeasured skills and staleness fail as well
python3 scripts/check_evals.py --strict-suite <name>  # the same, for that suite's findings only
```

Structural checks cover what an edit can break: the three specification files parse and name
their own skill, the suite defines 4 to 8 tasks, each fixture exists at `fixtures/<task-id>`
and is referenced, the assertions cover exactly the defined tasks with unique ids and a known
kind, each one carries the `source` line it comes from, each `workspace_command` parses under
`bash -n` and each regex compiles, the probes number 10 in a 5 and 5 split, and every stamp
under `results/raw/` that holds graded runs has a rendered `results/<stamp>.md` beside it.

The last of those exists because a graded stamp with no results file is invisible to every
reader of the repository. `github-actions-security/results/raw/2026-07-28/` held five tasks at
three runs per condition for three weeks before anything reported it.

Four findings are reported separately, and none of them fails the run by default, because an
edit cannot fix any of them:

- A skill under `skills/` with no directory here, so nothing measures it. It is reported rather
  than failed because the structural rules above require a rendered results file, which means the
  suite that would answer the finding cannot be authored complete before a run is paid for.
- A task defined in `tasks.json` that no stamp has ever graded. The suite's coverage is then
  smaller than its task list, which the results file has no way to say.
- A stamp older than the skill directory, `tasks.json`, or `assertions.json` it measured.
  README.md states that such a stamp does not carry forward, and the check is what makes that
  rule visible rather than remembered. Task runs are judged by the newest stamp that graded
  tasks, and trigger runs by the newest stamp that routed probes, against the skill and
  `trigger-eval.json`, so a later trigger-only stamp cannot hide stale task results.
- A stamp that graded a modified working tree, described below. It measured source that is in
  no commit, so nothing can reproduce it and the comparison above cannot certify it.

The freshness check compares revisions rather than dates. A run writes the commit it measured
to `results/raw/<stamp>/source-revision.json`, and the check asks `git merge-base
--is-ancestor` whether that commit already contained the change. A date cannot answer this: a
change committed later on the day of the run carries the same date as the stamp, and a commit
rebased or cherry-picked forward carries an author date older than the day it landed. Stamps
written before the run recorded a revision, and stamps whose revision a history rewrite
removed, fall back to comparing the committer date against the stamp name, and the finding
says which comparison produced it.

The same file records whether the working tree was modified when the run started. A stamp
that graded a modified tree is reported on its own, because the source it measured is in no
commit: the revision it recorded is a lower bound rather than a record, and the comparison
above can still prove a change came afterwards but cannot prove the run included one. Commit
before measuring, and the finding does not arise.

A stamp whose `assertions.json` has changed cannot be repaired by `regrade` once the finished
workspaces are gone, which they are in any clone, since they are gitignored. Re-running the
tasks is the only way to recover the measurement.

Nothing else validates the numbers themselves, because nothing needs to: `report` reads them
from the `grade.json` files and rewrites the results file, so a results file that has been
edited by hand shows up as a diff after a re-render:

```sh
python3 evals/run_eval.py report --skill <skill> --stamp <stamp>
git diff --stat evals/<skill>/results/
```

## Reading the results

The task table gives each run's passed-assertion count in both conditions and the delta
between them. A delta of zero means the skill changed nothing measurable on that task, which
is a result and is reported as one. Because the baseline agent is competent, a task where
both arms score full marks measures task difficulty rather than skill effect, and should be
made harder rather than read as success. The failed-assertion list under each table names
exactly which checks each run missed, and every one of those traces to a `grade.json` holding
the command that was run and the output it produced.

## What a suite is for after the first measurement

The first run answers whether a skill changes anything. What the suite is worth afterwards is
different: it is the only check in this repository that notices when an edit to a skill removes
the behavior the skill was written to produce. Nothing else does. `check_skills.py` confirms the
file is well formed, `markdownlint` confirms it is formatted, and both pass on a skill whose steps
have been gutted.

That makes a suite the gate on a configuration change rather than a one-time measurement. A change
to a `SKILL.md`, to a `description`, or to a hook that backs one alters what every session in
every consuming project does, and it ships without a single failing test. Where a project can
afford the runs, they belong in the pull request that makes the change, with the pass rate as the
merge condition. This repository cannot afford that per pull request: a task eval costs real money
per task per condition, and the cost multiples are in the table in `README.md`. What it does
instead is report staleness, which is `check_evals.py` naming every stamp older than the skill it
measured, so an unmeasured edit is visible rather than prevented.

Each failure a skill was supposed to prevent, and did not, belongs in the suite as a task. A rule
added to a skill after an incident is exactly the kind of rule a later edit removes without anyone
noticing, and a task derived from that incident is what makes the removal fail rather than pass
quietly. Write it the same way as any other: a prompt that reproduces the starting condition, a
fixture that carries the defect, and assertions whose `source` field names the skill lines that
address it.

### Incident records

A failure becomes a task only after it is written down, because the decision whether it deserves
one depends on evidence that is easy to lose and easy to overstate. Each record is one Markdown
file at `incidents/<name>.md` in the suite the failure belongs to, with four sections in this
order:

```markdown
# One line stating the failure

Task: `<task-id>`

## Evidence

## Hypotheses

## Reproduction

## Disposition
```

- **Evidence** names the transcripts, diffs, or grades that show the failure, by repository path,
  and states what they show and nothing more. A path to a committed raw run is the usual form,
  and a `path:line` citation counts as the path it names.
- **Hypotheses** holds every candidate cause, each marked supported, contradicted, or untested by
  the evidence above. A cause no run has isolated stays a hypothesis.
- **Reproduction** states the runs that failed out of the runs attempted, such as `9 of 9 runs`,
  and the revision they ran at, in backticks. A rate from three runs cannot rule out a failure
  that occurs one time in ten, so an attempt that saw nothing says how many runs it saw nothing
  in.
- **Disposition** opens with one word. `regression-case` means a task in this suite reproduces
  the failure, and the record names it on its `Task:` line. `open` means the record is written
  and nothing is decided, which is the one disposition that may lack a reproduction count.
  `fixed` means the cause lay outside anything a task in the suite can reproduce, such as the
  harness, and was fixed where it lies; the record names the change and the check that stops it
  returning. `not-reproduced` means an attempt was made and saw no failure. `declined` means the
  failure reproduced and no task or rule is warranted, such as a single cause outside what the
  suite measures. What follows the word is the reason, and the next action when there is one.

The record points at the task, and `tasks.json` does not point back. Editing `tasks.json` makes the
suite's latest stamp stale, and the evals job in `lint.yml` then fails the pull request until a
paid run renews it, so a link in that direction would put a price on writing a record.

`scripts/check_evals.py` checks the shape and the links: the four sections in order, at least one
evidence path and every one of them present in the checkout, a known disposition, a count and a
revision under every disposition but `open`, and a `Task:` line on a `regression-case` and nowhere
else, naming a task the suite defines. It cannot check that the evidence shows what the record
says it shows, or that the named task fails the way the incident did. Those are a reviewer's to
confirm, and a record is reviewed as the configuration it argues for.

## Limitations that apply to every result here

- Stamps up to and including 2026-11-27 ran with no filesystem sandbox, so a run could read and
  write whatever the operator can. In the 2026-11-26 `github-actions-security` stamp, runs in
  both conditions of `gas-07` wrote scripts beside the checkout. The scrubbed transcripts show
  those paths as `/home/user/other-checkout`. That finding came from a pattern search, not a full
  audit, and the graders do not detect a run that touched another run's files. Every `molecule`
  run also wrote to the operator's own `~/.ansible/tmp`, because Ansible expands that default
  from the password database rather than `$HOME`; runs now set `ANSIBLE_REMOTE_TMP`.
- The sandbox still leaves the rest of the filesystem readable, including other checkouts under
  the operator's home. It leaves the credentials file writable, because a token refresh writes
  it. It leaves the Docker socket reachable, because `molecule` needs it, and Docker access is
  enough to escape the sandbox.
- Everything under `results/2026-07-25.md` is one run per condition. Single-run variance is
  uncontrolled there, so a delta of one assertion is not a reliable signal; only larger
  differences are. `--runs N` exists to remove this limitation from later measurements, and the
  3-pass trigger re-run in `github-actions-security/results/2026-07-27.md` shows what it
  catches: a probe recorded as the one routing defect turned out to fire one pass in three,
  while a probe recorded as correct fired every time.
- Task runs used Sonnet, chosen because it leaves room to observe a difference. A stronger
  baseline model does more of the right thing unprompted and compresses the measurement.
- Trigger probes used Sonnet for cost reasons. Routing is model-dependent, so these numbers
  do not transfer directly to a session running a different model.
- The graded workspace is what the run left behind, and a run can stop before it has
  finished saying what it did. Under non-interactive `claude -p` there is no later turn, so
  a scheduled wakeup never fires and a command moved to the background may still be running
  when the process returns. Such a run is now marked `truncated` in its `grade.json`, on two
  signals read from the transcript: a scheduled wakeup, which is by definition unfired here,
  and a background command whose completion the transcript never records. Truncated runs are
  excluded from the medians, the delta, and the failed-assertion list, and are counted and
  named in a "truncated runs" line under the task table, so they are never folded into
  pass or fail. Two measures reduce how often it happens: every task prompt is prefixed with
  a preamble stating that no wakeup will fire and that long-running verification must be
  awaited in the foreground, identically in both conditions so it cannot bias the
  comparison, and a task may raise its own time budget with `timeout_seconds` in
  `tasks.json`, which `avl-05-collection-review` does.
- A run can also fail outright rather than stop early, which is what the five-hour rate
  limit rejecting a request looks like from inside the harness. A run whose process exited
  non-zero, or whose transcript ends in an error result, is marked `aborted` in its
  `grade.json`. Like a truncated run it is excluded from the medians, the delta, and the
  failed-assertion list, and is counted and named in an "aborted runs" line under the task
  table; a condition whose every run aborted is reported as `aborted` rather than given a
  tally. The distinction from `truncated` is worth keeping: a truncated run did the work and
  stopped before saying so, an aborted one never got that far, so re-running it is the only
  way to recover the measurement. A run rejected by the usage limit is also marked
  `rate_limited`, and the harness starts no further queued run after seeing one, since each
  would meet the same rejection within seconds; the skipped runs are named on standard error
  and the command exits 1. `task-outcomes.json` is rewritten as each run finishes, so an
  interrupted batch leaves it in step with the `grade.json` files on disk. Before this, the
  2026-09-13 `avl-05-collection-review` baseline run 1 was re-run and graded 10/11 in a batch
  that never completed, and the report named it as aborted until `run_eval.py regrade` brought
  that stamp back in step. `check_evals.py` counts a task as covered only when some stamp holds
  a run of it that neither aborted, truncated nor switched model.
- A run can finish on a model other than the one it started on. Claude Code re-runs a request
  that a safety classifier flags on an older model, as its
  [model configuration](https://code.claude.com/docs/en/model-config) page describes, and the
  security skills are the suites most likely to meet that. Such a run is marked `model_switched`
  in its `grade.json`, read from the model named on each message of the transcript, and is
  excluded and reported as a truncated run is. No run in the stamps up to 2026-11-28 switched.
- Stamps up to 2026-11-28 were run with the aliases `sonnet` and `opus` and without `--effort`.
  Their transcripts name the model that answered, Claude Sonnet 5, Claude Sonnet 5.5 or Claude
  Opus 5.5, and nothing in them names the effort level.
