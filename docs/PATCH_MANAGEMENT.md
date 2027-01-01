# Patch management

Implemented in 0.9.0. The [Laravel contract](PROTOCOL.md#patch-v1) describes the endpoint.

- The option `patch_categories` is the consent and empty by default. Without it, nothing is sent and nothing is installed. `patch_large` is an additional consent for steps classified as `major` or `unknown`.
- `patches.py` asks once a minute. The monitor cannot reach Home Assistant on its own.
- An order names one update entity, the installed and the target version and an expiry. It is refused unless Home Assistant offers exactly this update at that moment, in an approved category, installable, not skipped and not in progress. The Supervisor is left out because it updates itself.
- Before the start, the agent claims the order and waits for the confirmation. Until then, the monitor can cancel. Every check runs again afterwards.
- The record `running` is written to disk before the installation begins. After a restart the agent compares the installed version and never repeats the installation. Order ids are remembered, so a restored monitor database cannot trigger one twice. If this memory cannot be read, patch management stops.
- The installation is not bound to the config entry. A reload does not cancel it, and the next setup reports the result.
- At most ten installations start within 24 hours.

## Backup

Entities with the `BACKUP` feature (Core, OS, apps) create their own backup as part of `update.install`. For everything else the agent runs the automatic backup of Home Assistant, or `backup.create` where no automatic backup is configured and this action exists. A backup of this kind that is no older than six hours is reused. An upload error counts as a failed backup, and nothing is installed.

## Result

The installed version decides, not the end of the action. It may take up to 30 minutes to change.

| Code | State | Meaning |
| --- | --- | --- |
| `already_processed`, `expired`, `not_offered`, `version_changed`, `large_not_allowed`, `in_progress`, `daily_limit` | refused | nothing was done |
| `backup_failed`, `backup_not_configured`, `version_changed` | failed | not installed |
| `install_failed` | failed | the action reported an error and the version did not change |
| `version_unchanged` | failed | no error, but the version did not change |
| `interrupted` | failed | Home Assistant restarted and the version did not change |

## Size of a step

`versions.py` classifies `patch`, `minor`, `major` or `unknown`. The monitor has the same rules; `tests/version_steps.json` is identical in both repositories. Home Assistant Core uses calendar versions, so a new month counts as `major`. For other calendar versions a new month is `unknown`, because nobody promises what it means.

## Hints about breaking changes

- `repairs`: an active repair has a `breaks_in_ha_version` between the installed and the offered Core version. This installation uses something that stops working.
- `notes`: the release notes provided by the component mention breaking changes.
- `none`: release notes were read and do not mention any. This proves nothing.
- `unknown`: there are no release notes.

Release notes are read locally, at most five new ones per minute, and never sent.
