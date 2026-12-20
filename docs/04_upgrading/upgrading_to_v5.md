---
id: upgrading-to-v5
title: Upgrading to v5
description: Breaking changes and migration guide from Apify SDK v4.x to v5.0.
---

This guide lists the breaking changes between Apify Python SDK v4.x and v5.0.

## `exit_code` and `status_message` removed from `Actor` constructor

The `exit_code` and `status_message` parameters have been removed from the `Actor(...)` constructor.
Both values describe how the run ends, and calling `await Actor.exit()` without arguments already reset them to `0` and `None`.

Pass them to `Actor.exit()` or `Actor.fail()` instead, or set the `exit_code` and `status_message` properties when using the async context manager:

```python
# Before (v4)
async with Actor(exit_code=1, status_message='Finished with issues'):
    ...

# After (v5) - context manager
async with Actor as actor:
    actor.exit_code = 1
    actor.status_message = 'Finished with issues'

# After (v5) - manual lifecycle
await Actor.init()
try:
    ...
finally:
    await Actor.exit(exit_code=1, status_message='Finished with issues')
```

For failures, pass them to `Actor.fail(exit_code=..., status_message=...)`.
