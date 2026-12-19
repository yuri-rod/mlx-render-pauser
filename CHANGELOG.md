# Changelog

This project follows [Semantic Versioning](https://semver.org/). Dates are in YYYY-MM-DD format.

## Unreleased

- Show the queue’s configured options in job history and label the time estimate for the current stage.
- Reject malformed or oversized queue requests before starting any jobs. Invalid JSON and fields return HTTP 400, bodies over 1 MiB return 413, and queue conflicts still return 409.

## [0.1.0] - 2026-11-19

First public release.

### Added

- Browser controls for a local render queue: Start / Restart, Pause now, Resume, Stop after this shot, Stop now.
- Mid-step pause that freezes the render process tree. Wrapper processes listed in `suspend_wrappers` receive `SIGTSTP` so they can suspend their own workers.
- Stop now that resumes paused processes and terminates wrappers before their children, so GPU locks get released.
- Restart that skips finished shots, then checks interrupted or failed ones: an incomplete native video is renamed to `*.interrupted-<time>`, never deleted.
- Progress bar with step count, average step time and ETA, parsed from the render log.
- Jobs report covering latest results, the running job and queued shots, on the page and with `--print`.
- Reattach after a controller restart. The running shot is picked up and the queue continues.
- Single-instance lock per state folder, so two controllers can't drive the same queue.
- Phone layout with sticky controls, card-style tables and larger tap targets.
- Collapsible sections, expanded by default, with the collapsed state remembered per device.
- `--lan` mode with a per-install access token and an `HttpOnly` cookie. Actions require a same-origin JSON `POST`.
- JSON config for the queue command, settings dropdowns, output patterns, done detection and progress regexes.
- Demo with a fake renderer in `examples/demo`.
