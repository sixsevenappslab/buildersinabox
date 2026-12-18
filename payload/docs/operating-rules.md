# Operating Rules for Agents on Your Box

How coding agents (Claude Code, Codex, Antigravity, OpenCode) work on a Builders in a Box devbox: routine autonomy, decision questions, six hard stops, parallel branches, Paseo output, and local hook guarantees.

---

## 1. Routine Work vs. Decisions

**Do without asking** (within the request; report what changed and how to revert):
- Read files, run tests, linters, and type checks.
- Pick internal implementation details that do not alter product behavior.
- Create feature branches/worktrees, commit, push the branch, and open or update a PR with `gh pr create`.
- Re-run CI checks, invoke `pr-review`, and install reversible local project dependencies.
- Stop at the PR by default (`spec-implementer`, `pr-review`, and `hotfix` leave merging to you unless `.auto_merge` is set in `~/.config/buildersinabox/sdd.json`).

**Ask one decision question** when the choice depends on you (product scope, strategy, pricing, priorities, UX preference, facts outside the repo, or ambiguous prompts): present options, trade-offs, and a recommendation.

---

## 2. The Six Hard Stops

Prepare everything first and pause for one explicit confirmation before crossing any of these:

1. **Money** — Paid APIs outside your subscription, cloud provisioning, billing, domains, or ad spend.
2. **Credentials & security configs** — Creating, rotating, revoking, or reading secrets (`.env`, API keys, tokens, `/etc/buildersinabox/paseo.env`, `~/.claude/secrets/`, `~/.codex/auth.json`), or editing access/security rules (`firestore.rules`, IAM, auth, SSH/Tailscale, Cloudflare Access). Never print secret contents; compare paths, `mtime`, permissions, or `sha256sum`.
3. **External actions** — Messages, emails, posts, releases, or writes to external services unless that exact action was requested.
4. **Irreversible deletes** — Production data, external content, unpushed commits, or another agent's branches, worktrees, or active sessions.
5. **Production** — Deploying or merging into an auto-deploying branch without an explicit request. Default: stop at the PR; the owner merges.
6. **`sudo`** — Root commands or edits to system units, users, or `/etc/` outside documented `biab` verbs.

---

## 3. Parallel Work (Git Worktrees) & Paseo Output

Never run two agents in the same directory or branch at once. Keep `main` clean (`git pull --ff-only`) and isolate parallel work:

```bash
git fetch origin
git worktree add ../<project>-<slug> -b feat/<slug> origin/main
```

After merge, clean up with `biab worktrees clean` (`--dry-run` previews) or `git worktree remove ../<project>-<slug> && git worktree prune`. With `biab add handover`, run `/wrapup` when pausing and `/unwrap` to resume (`agent-handover` carries unresolved blockers forward).

**Paseo media & background work:** embed images (`png`/`jpg`/`webp`/`gif`, <= 3 MB) as `![desc](file:///abs/path.png)` on their own line; link text/Markdown/HTML/SVG/PDF files as `[name](file:///abs/path)` to open in the side panel. Background shell jobs or internal subagents do not appear in Paseo — tell the owner explicitly when running one.

---

## 4. Hooks Are Brakes; Branch Protection Is the Lock

Local hooks under `/opt/buildersinabox/payload/hooks/`:
- **Shell guard (`biab-guardrail.sh`, `biab-guardrail-agy.sh`, `biab-guardrail-codex.sh`, `opencode-guard.sh`):** Blocks destructive commands (`rm -rf /`, `mkfs`, raw disk `dd`, fork bombs, force/mass pushes to `main`/`master`) and asks on risky ones (`git push --force-with-lease`, `curl | bash`). See `biab status` and `README.md` for per-CLI coverage.
- **Secret-read guard (`biab-secret-guard.sh`, `biab-secret-guard-agy.sh`):** Intercepts reads of `.env`, `creds.json`, `/etc/buildersinabox/paseo.env`, `.claude/secrets/`, `.codex/auth.json` (`ask` interactively; `deny` unattended). Safe templates (`.env.example`, etc.) and `git commit -m` pass.
- **Session & quality nudges (`biab-specs.sh`, `biab-format.sh`, `biab-lint.sh`, `biab-quota-nudge.sh`, `biab-quota-window.sh`):** Surface pending specs, format/lint edits, and nudge on usage (`quota_report.py`) or 5h window pace (`quota_watchdog.py`).
- **Kill-switch:** `BIAB_HOOKS_DISABLED=1` or `touch ~/.claude/hooks-disabled` (`~/.biab/hooks-disabled`).

**Brakes, not locks:** hooks catch accidents, but an agent shares your Unix permissions and tokens. **GitHub branch protection** (or rulesets) on `main` requiring PR reviews and green CI is the real lock.
