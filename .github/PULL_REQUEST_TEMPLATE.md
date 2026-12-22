<!-- CONTRIBUTING.md has the setup and the commands. -->

## What this changes, and why

<!-- Closes #123, if there is an issue. -->

## How it was tested

<!-- The commands you ran and their result. -->

## Checklist

<!-- Leave a box empty if it does not apply, and say why. -->

- [ ] A new test fails without this change and passes with it
- [ ] `pytest` passes, and `pytest -m parity` if a method returns something else than before
- [ ] `GFFBASE_TEST_DISABLE_RTREE=1 pytest` passes, if region queries changed
- [ ] `ruff check`, `ruff format --check` and `mypy` pass, and the `cargo` checks if Rust changed
- [ ] Docstrings, documentation and the changelog are updated, if users will notice
- [ ] New `.py` and `.rs` files have the license header

## For the reviewer

<!-- Existing code that will behave differently, numbers from before and after for a speed change, or
anything you want a second opinion on. -->
