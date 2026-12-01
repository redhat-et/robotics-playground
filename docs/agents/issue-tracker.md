# Issue tracker: GitHub

Use `gh` with `--repo redhat-et/robotics-playground` for issue commands. Before the first issue write in a session, verify the target with `gh repo view --json nameWithOwner`. If the checkout resolves to another repo, confirm the intended target before writing. The tracker is public; leave private cluster details and credentials out of issues and comments.

- **Publish a spec:** Create one GitHub issue with `gh issue create --title … --body-file …`. Use it as the parent for implementation tickets.
- **Read or list:** Use `gh issue view <number> --json number,title,body,labels,comments` or `gh issue list` with the relevant state and labels.
- **Publish tickets:** Create sub-issues with `gh issue create --parent <number>` and add blockers with `--blocked-by <number>,<number>`. For existing issues use `gh issue edit --add-sub-issue` or `--add-blocked-by`. If native links are unavailable, record `Part of #<parent>` and `Blocked by: #<blocker>` in the child body. A ticket can start when all blockers are closed.
- **Triage or close:** Apply the [triage labels](triage-labels.md) with `gh issue edit`. When closing an issue outside a PR, comment with the reason before closing it.

## Pull requests as a triage surface

**PRs as a request surface: no.**

## Wayfinding operations

Before the first `/wayfinder` run, ask a maintainer to provision the `wayfinder:map`, `wayfinder:research`, `wayfinder:prototype`, `wayfinder:grilling`, and `wayfinder:task` labels if missing.

Use a `wayfinder:map` issue with sub-issues labeled by ticket type. The frontier is the map's open, unassigned children with no open blockers. Assign the chosen issue to yourself before working; comment with the result, close it, and link the result from the map's decisions. If native relationships are unavailable, track child links in the map and read blocker links from the child bodies.
