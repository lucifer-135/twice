# Changes to the benchmark

The tag `bench-frozen` marks the first commit with all 18 cases. Every later change to a handler, to `specs.yaml` or to the scoring gets a line here, with its reason.

State at the tag:

- `pt_1038` and `pt_4759` had not run yet, because their environments with older Powertools versions did not exist.
- `tw03` was a miss, because Twice could not deliver two messages at the same time yet.
- The first run of `tw08` had shown a mistake in Twice, not in the benchmark. Twice gave a handler's module a new name after each crash, and Powertools makes that name a part of its key, so Twice reported duplicates that Lambda would not cause. It was fixed before the tag.

Changes since the tag: none.
