# Patch management and actions

Implemented in 0.9.0, restarts and the release post in 0.10.0. The [Laravel contract](PROTOCOL.md#patch-v1) describes the endpoint.

- The option `patch_categories` is the consent and empty by default. Without it, nothing is sent and nothing is installed. `patch_large` is an additional consent for steps classified as `major` or `unknown`.
- `patches.py` asks once a minute, and at once when the monitor notifies it through the [relay connection](REMOTE_ACCESS.md). The monitor cannot reach Home Assistant on its own.
- An order names one update entity, the installed and the target version and an expiry. It is refused unless Home Assistant offers exactly this update at that moment, in an approved category, installable, not skipped and not in progress. The Supervisor is left out because it updates itself.
- Before the start, the agent claims the order and waits for the confirmation. Until then, the monitor can cancel. Every check runs again afterwards.
- The record `running` is written to disk before the installation begins. After a restart the agent compares the installed version and never repeats the installation. Order ids are remembered, so a restored monitor database cannot trigger one twice. If this memory cannot be read, patch management stops.
- The installation is not bound to the config entry. A reload does not cancel it, and the next setup reports the result.
- At most ten orders start within 24 hours.

## Restart

`patch_restart` is a separate consent and off by default. Without it, a restart is refused. With it, the monitor can restart Home Assistant only while something installed waits for it: an update that this agent installed, the restart flag of Home Assistant (`system_state`), or a `restart_required_*` repair of the Marketplace or HACS. A running backup or update prevents it. The action `homeassistant.restart` validates the configuration itself and refuses if it is broken.

The record `running` is on disk before the restart, and the next start reports the success. No report arrives from recovery mode, because custom integrations are not loaded there; the monitor then closes the order as unknown after two hours.

## Actions

Since 0.13.0. `actions` holds one consent each for `backup`, `restart` and `reload`, is empty by default and independent of the update categories. Actions use the same orders, checks and memory as updates, and only one order runs at a time. Nothing starts during a backup or an update, and at most 30 actions start within 24 hours.

- `backup` always creates a new backup, in the way described below.
- `restart` works without a waiting update. Home Assistant validates its configuration first.
- `reload` accepts one config entry that Home Assistant itself could reload: not disabled, not ignored, and either loaded with support for unloading or in a recoverable error state. This integration excludes itself. The state after the reload decides. A reload that takes longer than five minutes is reported as failed and continues.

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
| `restart_not_allowed`, `restart_not_needed` | refused | no consent, or nothing waits for a restart |
| `restart_failed` | failed | Home Assistant refused the restart or did not stop |
| `interrupted` | failed | Home Assistant restarted and the version did not change, or during a backup or reload |
| `action_not_allowed`, `target_missing` | refused | no consent for this action, or the integration cannot be reloaded |
| `reload_failed`, `reload_timeout` | failed | the integration is not loaded afterwards, or not within five minutes |

## Size of a step

`versions.py` classifies `patch`, `minor`, `major` or `unknown`. The monitor has the same rules; `tests/version_steps.json` is identical in both repositories. Home Assistant Core uses calendar versions, so a new month counts as `major`. For other calendar versions a new month is `unknown`, because nobody promises what it means.

## Hints about breaking changes

- `repairs`: an active repair has a `breaks_in_ha_version` between the installed and the offered Core version. This installation uses something that stops working.
- `release`: the release post of a monthly Core release on the way lists something that concerns this installation.
- `notes`: the release notes provided by the component mention breaking changes.
- `none`: release notes were read and do not mention any. This proves nothing.
- `unknown`: there are no release notes.

Release notes are read locally, at most five new ones per minute, and never sent.

### Release post

`release_posts.py` runs only while a monthly release of Core is offered in an approved category. It loads `changelogs/core-<month>.markdown` from the repository of home-assistant.io on raw.githubusercontent.com, follows its link to the release post and reads the section "Backward-incompatible changes". Each entry names its integrations by link, or by its title. Sent are the titles of entries about integrations that are loaded or configured here, and of entries that name none (`general`). The list of used integrations is never sent.

A month that cannot be read, or a section in an unknown form, leaves the result `unknown`. So do more than six months at once. Posts are read again after a day, failures after an hour.
