# Changes to the benchmark

The tag `bench-frozen` marks the first commit with all 18 cases. Every later change to a handler, to `specs.yaml` or to the scoring gets a line here, with its reason.

State at the tag:

- `pt_1038` and `pt_4759` had not run yet, because their environments with older Powertools versions did not exist.
- `tw03` was a miss, because Twice could not deliver two messages at the same time yet.
- The first run of `tw08` had shown a mistake in Twice, not in the benchmark. Twice gave a handler's module a new name after each crash, and Powertools makes that name a part of its key, so Twice reported duplicates that Lambda would not cause. It was fixed before the tag.

Changes since the tag: none.

Results since the tag:

- 17 December 2026: `pt_1038` ran on Powertools 1.26.6 with Python 3.11 and `pt_4759` on Powertools 2.41.0 with Python 3.12. Twice found both, and neither handler had to change. The score is 11 of 12.
- The same two handlers also ran on Powertools 3.42.1, outside the score. `pt_4759` no longer loses the second request. `pt_1038` still loses it, because the fix works only when the handler calls `register_lambda_context`, which version 1.26.6 does not have. Upgrading without that call leaves the bug in place.
- 17 December 2026, later: Twice can now deliver a message twice at the same time, so it finds `tw03`. The score is 12 of 12, with 0 false alarms on the 6 correct handlers, which went through the same races. The builder of Twice also wrote this benchmark, so the score says that the known hazards are covered, and not how Twice does on other code.
