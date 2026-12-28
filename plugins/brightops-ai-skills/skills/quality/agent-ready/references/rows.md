# Doing a row, and proving it

Read only the rows that were picked.

## Backup and remote

Before anything is committed or pushed, look for secrets and large files in all of it: uncommitted and
untracked files, stashes, and every commit the remote does not have, which for a first push is the whole
history. Use a secret scanner if one is installed, else say that none ran. A secret found means stop: it has
to be replaced by its owner, and removing it from history is their decision.

Commit unfinished work to a branch of its own rather than to the default one, and leave out credential files,
also those git does not ignore.

- **No remote yet:** ask which account or organisation, and create the new repository as private.
- **A remote exists:** leave its visibility as it is. If it is public, tell the user that pushing publishes
  this work, and ask first.

**Proof:** `git ls-remote` shows the same commit ids as the local branches, and a fresh clone has the files.

## Verification

Write a `verify` skill, or a document where the project keeps such things, with the commands that start
the real product and use it as a person would: open the page and click, call the API, run the command on a
real file. Unit tests alone are not that. A script may do the repeatable part. State what to expect at each
step, how to stop everything that was started, and what it cannot check. A step that expects something to be
absent also checks that the rest is there: an error page hides everything. Use invented data and test accounts, never production, real devices or
live keys.

**Proof:** both of these.
1. It passes in a fresh clone, by following only what is written.
2. It fails on faults. Plant at least three, one at a time, each in a throwaway copy, in different parts of
   the product. If one is missed, first check that the fault really changes what a user sees; if it does,
   improve the steps, plant it again and repeat the first proof.

Report real bugs it turns up, and name each in the written steps as a known failure until it is fixed. They
are common, and fixing one is a separate change with its own test.

## Permission mode

Prefer a mode in which safe actions run and risky ones are judged or asked over one that skips every
question. Add a rule against each irreversible command the project really has. This is the user's own
setup: show the change before making it.

**Proof:** a harmless command runs without a question, and a harmless stand-in for a guarded command (a
dry run, or a target that does not exist) is refused.

## Reviews and protection

Have CI run on every pull request, then require it and a pull request on the default branch. Use the
automatic reviewer they already have or pick; a paid one is their decision. When merging later: read all
review threads, late ones too, and merge exactly the commit that was tested.

**Proof:** read the rules back from the host, and see a real pull request that cannot be merged while a
check is red.

## Stewarding

Find why the default branch is red and fix that first. For each stale pull request, say whether to finish
or close it, with the reason. Closing someone's work needs the user's word for that pull request.

**Proof:** CI is green on the newest commit of the default branch, and each open pull request has a next step.

## Routines

Two are usually enough: on weekdays a look at open pull requests and CI, and once a week the full
verification. Say what a run may do on its own; reporting is a good start.

**Proof:** start one real run through the scheduler and read its result. A schedule that exists may never
start.

## Principles and threat model

Draft them from the code and its history, short, and mark every guess as a guess. Then ask only the few
questions whose answers change decisions, for one project at a time. An unanswered guess stays marked; it
is never written down as the owner's decision.

**Proof:** every statement points to code or to an answer, or is marked as a guess.

## Agent instructions

Keep what an agent cannot work out from the code: reasons, traps, and all rules on safety, privacy and
publishing. Remove what the code or a config shows. Turn a rule that can be tested into a check, and remove
the sentence once the check exists. Show the removed lines.

**Proof:** each removed line is named with the place that says it, or the check that enforces it, and that
check fails when the rule is broken.

## Past bugs

Use the `past-bug-checks` skill. If it is not installed, it is in
<https://github.com/brightops-ai/brightopsai-plugins-official>. It brings its own proof.

## Tools

Find why a connection does not start, and repair it or propose removing it. A sign-in is a step for the user.

**Proof:** one real, reading call through it works.

## Leftovers

List each branch and worktree with its last commit id, and look at untracked and ignored files in every
worktree first. Remove only what is merged and holds nothing else. Give the user the list of commit ids:
with it a branch can be restored. Another agent may still be working in one; if it is in use, leave it.

**Proof:** each removed commit is in the default branch, or was the last commit of a merged pull request.

## Several agents at once

One shared notes file for decisions and open questions, so nobody asks twice; one limit for the load on
the machine; and whoever reviews a change is not who wrote it. Name the file in the agent instructions.

**Proof:** a fresh agent, asked something the file answers, finds it there.

## Cloud runs

Add a setup script that takes a fresh clone to passing tests, and list the secrets by name only.

**Proof:** the script works in a fresh clone, and one real run finishes.
