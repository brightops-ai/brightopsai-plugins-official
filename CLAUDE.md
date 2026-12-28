# BrightOps AI plugin marketplace

This repository is **public**. How to add, change, version and test a plugin: [CONTRIBUTING.md](CONTRIBUTING.md).

- Nothing private in files, commits or pull requests: no home or workspace paths, host names, tailnet names or account IDs. Write `<workspace>` or `<project-root>`. Example credentials must look fake (`sk_test_REPLACE_ME`).
- If the secret scan blocks a commit, fix the value. Never skip the hook, and never set `ALLOW_UNSCANNED_PUBLIC_COMMIT`. In a fresh clone, run `./scripts/install-hooks.sh` first: git does not clone hooks.
- A changed plugin needs a new version in its `plugin.json` and an entry in its `CHANGELOG.md`. Without the version, users never get the change.
- A skill in a category folder must be listed in the plugin's `skills` array. Leaving it out gives no error; the skill is simply missing.
- `dream` and the portable skills (`blast-radius-audit`, `agent-ready`, `past-bug-checks`, `print-audit`) break the usual frontmatter rules on purpose. Read "Skill conventions" in CONTRIBUTING.md before you "fix" them.
- Never keep user data inside a plugin folder: the next version leaves it behind. Use `${CLAUDE_PLUGIN_DATA}`.
- What the deny rules in `.claude/settings.json` refuse, and what to do instead: [docs/guardrails.md](docs/guardrails.md).
- Before you call a change done, run the `verify` skill.

Keep this file short. Add a line only when agents keep making the same mistake and no check can catch it.
