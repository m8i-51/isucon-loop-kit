# AGENTS.md

Laptop loop and deploy contract for this repo.

## Deploy / init / check

Do not deploy with ad-hoc `rsync`, `scp`, or one-off SSH copy loops.

Preferred entry, from a directory that contains `ansible/playbooks` (the kit root or a subdirectory):

```bash
isuctl deploy --branch <name-or-sha> [--limit s1,s2]
isuctl check [--limit s1]
isuctl provision [--limit s1,s2]
```

`isuctl` is a thin wrapper. It runs `ansible-playbook` with cwd `ansible/` against `playbooks/deploy.yml`, `check.yml`, and `init.yml`. Raw `ansible-playbook` is allowed and is what those commands call. The deploy playbook checks out `branch` from `repo_url`; push the ref before deploying.

Hard bans, inventory rules, and the report format: [`ansible/AGENTS.md`](ansible/AGENTS.md).

## Loop (not deploy)

`isuctl` still owns the laptop loop:

`discover` → `sync-down` → edit in git → deploy (above) → `check` → bench → `pull` → `analyze` → `pack` → `bench-note`

`rollback` resets the local worktree (`--ref`, default `HEAD~1`), then deploys that SHA through the same ansible path.

Endgame and review (not per-step gates):

- `isuctl stop-check --remaining <min> --run <min>` — last-run final score; threshold is the expected value of the remaining reruns of this build. See [`docs/stop-rule.md`](docs/stop-rule.md).
- `isuctl plateau-check [--minutes 30]` — if the best score has not improved for that long, prompt a fresh-eyes pass of [`docs/smell-checklist.md`](docs/smell-checklist.md). One item is comparing fixed vs adaptive variants of a tuning knob.
- `isuctl reboot-check` — print the last-~40-minutes reboot checklist. Reboots hosts in two orders only with `--confirm`. Apps must come back without a manual start; the operator still runs the bench.
- Layer swaps: [`docs/dayof/tech-choice.md`](docs/dayof/tech-choice.md). Change one layer at a time, keep other conditions fixed, about 3 benches each. Guidance only; not tied to a stack.

## Compose transport (local practice)

When `isucon.toml` has a `[compose]` table, the same loop targets a local compose project instead of SSH. See [examples/compose](examples/compose/README.md). Ansible playbooks stay the contest-host path and are not invoked for that config. Do not point `[compose]` at contest hosts.

`pull` writes `out/raw/<timestamp>/<host>/` on both transports. Several web hosts each keep an `access.log`, and several DB hosts each keep a slow log. An unreachable SSH host is named, pull exits non-zero, and a partial raw is not later labeled as every host. A reachable host with no logs is a warning. A pull that collected nothing does not leave an empty raw directory as the newest. `analyze` and `pack` sum those files unless `--host <name>` is set. An unknown `--host` exits non-zero, lists the host names that exist, and does not write an analyze directory. A plain `pack` reflects the newest raw directory: it reuses an all-hosts analyze of that same raw, or re-aggregates that raw once. An older complete analyze is not used for a newer pull. If the newest raw is partial, pack says so and names the unreachable hosts. `pack --host` on a host that was unreachable in the newest pull exits non-zero and does not fall back to older data. Analyze directories from the same second get a `-01` suffix so the earlier result stays, and the suffixed name still sorts before the next second. If pack still uses a host-limited directory, the header names that host and does not call it every host. Compose `bench` appends score, pass/fail, the run timestamp, and a build/commit id to `out/bench-runs.jsonl`. SSH `isuctl bench` still does not start a bench; it records `--score` or `--output-file` on the same file with the same build tag. `pack.md` shows the latest row at the top, or says the score is missing.

`deploy` archives the requested git ref into `source_dest`, then runs `docker compose build` and `up -d --wait`. Go images bake the binary at build time, so a source edit is live only after that rebuild. Uncommitted files are left out of the image. `sync-down` copies the container `remote_app_dir` when that tree has implementation source or a build manifest of the same kind as `source_dest`. SQL, shell, and static assets alone do not count. When the runtime image has only a binary or auxiliary files, it copies `project_dir`/`source_dest` instead, prints the origin in Japanese, and does not write `project_dir`. When the working tree came from `source_dest`, `sync-down` does not overlay container `sql/` or `schema.sql`. `deploy` builds the replacement beside the project, swaps only after extract and restore succeed, and leaves `source_dest` unchanged if that fails. It keeps files that `sync-down` skips, and refuses to replace `source_dest` when the archived tree has no source. A re-run stops if `local_dir` already has files. `bench` runs the configured command with `docker compose run` on the bench service/profile.

macOS Docker Desktop: the published-port proxy RSTs above about 128 concurrent connections (`somaxconn`). Run the bench inside the compose network. A host-side `go run` against the published port drops score at that limit.

Layout: [`LAYOUT.md`](LAYOUT.md).
