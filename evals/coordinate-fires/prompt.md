---
description: The coordinate skill loads when the user asks for swarm runs across several repos.
tags: [trigger, positive]
max_turns: 5
timeout_seconds: 180
allowed_tools: [Read, Glob, Grep, Skill]
---

Coordinate the swarm across these three repos: add a `--json` flag to the CLI in ~/work/api, ~/work/worker and ~/work/dashboard, one swarm run per repo.
