# Deploying to the NAS

The bot runs on a QNAP NAS as a Container Station application. The NAS runs a ready-made image, so
**restarting it never picks up code changes**. A deploy builds a new image and points the NAS at it.

## Automatic deploys

**Anything merged to `dev` goes live by itself**, usually within 10 minutes:

1. GitHub runs the tests, builds the image, tests it again and publishes it as `ghcr.io/ahuge/slavarr-bot:dev`
   (`.github/workflows/test.yml`). `dev` only accepts merges whose tests passed.
2. The `nas-jobs` container on the NAS checks for a new build every 5 minutes and deploys it with `nas.sh`, the same way
   as `deploy.sh`: database backup first, and the old version comes back if the new one isn't healthy.
3. The owner (`OWNER_DISCORD_ID` in the NAS `.env`) gets a Discord message either way.

Each version is tried once. After `scripts/deploy.sh --rollback`, the older version stays until the next merge.

## Everyday use

You only need these to deploy something that isn't on `dev`, or to go back.

```bash
git commit ...               # only committed code is deployed
scripts/deploy.sh            # test, build, publish and deploy; asks before changing anything
scripts/deploy.sh --check    # show what is running; changes nothing
scripts/deploy.sh --rollback # go back to the version before the last deploy
scripts/deploy.sh --backup   # back up the database and copy it here; no deploy
```

| Option | What it does |
| --- | --- |
| `--tag TAG` | Deploy an image that was already built (the tag is the full commit SHA) |
| `--backup` | Make a fresh database backup (SQLite's backup method) and copy it to this computer |
| `--yes` | Don't ask for confirmation |
| `--setup-key` | Install your SSH key on the NAS and check that it works |

`SKIP_TESTS=1` skips the tests and `SKIP_PUSH=1` skips publishing to the registry.

## Setting up a computer

1. Install Docker. On Windows, start Docker Desktop and turn on WSL integration for your distribution.
2. On the NAS, turn on SSH under **Control Panel > Telnet / SSH**, and allow your administrator account to use it.
3. `cp scripts/deploy.env.example scripts/deploy.env` and fill in the address and account. Git ignores this file.
4. Run `scripts/deploy.sh --setup-key` and enter the NAS password once. It uses `~/.ssh/id_rsa` unless
   `NAS_SSH_KEY` is set.
5. Optional: `docker login ghcr.io` with a GitHub token that has `write:packages`. Without it, publishing
   fails with a message and the deploy carries on, because the NAS gets the image directly.
6. Run `scripts/deploy.sh --check`.

## What a deploy does

1. Builds `ghcr.io/ahuge/slavarr_py:<commit SHA>` from the committed files, so `.env` can't end up in the image.
2. Runs the tests inside that image and stops if any fail.
3. Asks for confirmation, publishes the image, and copies it to the NAS over SSH.
4. Backs up the database and the compose file on the NAS, then copies the database backup to this computer
   (see [Database backups](#database-backups)).
5. Changes the image tag in Container Station's compose file and recreates the container.
6. Waits up to 3 minutes for the bot to be healthy, meaning it is connected to Discord.
   If it isn't, the script prints the last log lines and puts the old version back.

`scripts/deploy.sh` runs on your computer. It sends `scripts/nas.sh` to the NAS, so nothing is installed there.

## Where things are on the NAS

| What | Where |
| --- | --- |
| Live compose files | `/share/CACHEDEV1_DATA/.qpkg/container-station/data/application/slavarr/` |
| Tag used by `--rollback` | `docker-compose.yml.previous-tag`, in that folder |
| Compose file before the last deploy | `docker-compose.yml.before-deploy`, in that folder |
| Settings and passwords | `/share/CACHEDEV1_DATA/PlexRoot/ContainerConfig/slavarr/.env` |
| Database | `data/slavarr.db`, next to that `.env` |
| Database before the last deploy | `data/slavarr.db.bak` (each deploy overwrites it) |

Container Station's compose file holds the tag that counts. The `docker-compose.yml` in this repo and any copy in
`PlexRoot/ContainerConfig/slavarr` are not used by the running bot, and a deploy doesn't update them.

## Database backups

Every deploy copies the fresh backup over the existing SSH connection to `~/slavarr-backups/slavarr-<date>-<time>.db`
(for example `slavarr-2026-12-22-141500.db`). Set `BACKUP_DIR` in `scripts/deploy.env` to use another folder.
The newest 20 are kept; older files with that name pattern are deleted, nothing else in the folder is touched.
`scripts/deploy.sh --backup` makes and copies a backup without deploying.

If copying fails, the script prints a warning and carries on: it never fails or rolls back a deploy.
The copy happens even when a deploy is rolled back.

To restore, stop the bot in Container Station, then on the NAS replace `data/slavarr.db` (next to the `.env`, see above)
with the backup, for example `scp -P <port> ~/slavarr-backups/slavarr-<date>-<time>.db <user>@<NAS>:/tmp/restore.db`
followed by `cp /tmp/restore.db <data folder>/slavarr.db` over SSH. Start the bot again. Delete any
`slavarr.db-wal` and `slavarr.db-shm` files next to the database first, so old data isn't replayed onto the backup.

## Other NAS jobs

`scripts/nas-jobs` is one small container that also does this (times are in `crontab`):

| When | Script | What |
| --- | --- | --- |
| Every 5 minutes | `auto-deploy.sh` | See [Automatic deploys](#automatic-deploys) |
| 04:30 every day | `backup.sh` | Saves the settings of Sonarr, Radarr, Prowlarr, Transmission, Unpackerr, Plex and the bot; keeps 14 |
| 05:00 on Sundays | `update-apps.sh` | Backs up, then updates Sonarr, Radarr, Prowlarr and Transmission one at a time. An app that doesn't start gets its old version back. This replaced Watchtower. |

Problems and updates are sent to the owner on Discord. Backups are in `PlexRoot/ContainerConfig/nas-jobs/backups` on the
NAS. A daily timer (`nas-backups.timer`) copies them to `~/nas-backups` on the computer that ran the installer, or as soon
as that computer is on. **They contain passwords and API keys**: don't share them. Media files are not backed up.

Merging doesn't update these jobs. After changing them, run `scripts/nas-jobs/install.sh`. To run one now:
`docker exec nas-jobs /jobs/backup.sh`. Logs: `docker logs nas-jobs`.

To restore an app, stop it, unpack the file (`tar -xzf nas-settings-....tar.gz`), copy that app's files over the ones in
`PlexRoot/ContainerConfig/<app>`, delete any `.db-wal` and `.db-shm` files there, make them owned by `1000:100`, and start it.
Plex's library goes in `Plug-in Support/Databases` in its own folder, named `com.plexapp.plugins.library.db`.

### Plex recovery

After a power cut or a crash, Plex's own start script finds the `.pid` file Plex left behind and stops itself, so Plex
stays down. `plex-recover.sh` checks every 5 minutes, removes that file and starts Plex. It waits until the NAS has been on
for 10 minutes, leaves Plex alone if it was stopped or turned off in App Center, and gives up after 3 failed tries in a day.
What it does is in the NAS's system log, as `[Plex recovery]`.

It runs on the NAS itself (`/etc/config/plex-recover.sh`, started from `/etc/config/crontab`), not in the container, because
only the admin account can start Plex. Install or update it with `scripts/nas-jobs/install-plex-recovery.sh`, which asks for
your NAS password; `--remove` takes it off again.

## Changing the bot's settings

Edit the `.env` on the NAS. A plain restart doesn't read it again, and `deploy.sh` does nothing when the version is
already deployed, so recreate the container over SSH:

```bash
export PATH="$PATH:/share/CACHEDEV1_DATA/.qpkg/container-station/bin"
export DOCKER_CONFIG=$(mktemp -d)
cd /share/CACHEDEV1_DATA/.qpkg/container-station/data/application/slavarr
docker compose -p slavarr -f docker-compose.yml -f docker-compose.resource.yml up -d
```

## When something goes wrong

| Problem | What to do |
| --- | --- |
| `Permission denied (publickey...)` | Run `--setup-key` again. The NAS can lose the key if its home folders weren't ready. |
| `You have uncommitted changes` | Commit first; the image is built from the commit. |
| `Docker isn't running` | Start Docker Desktop. |
| `mkdir .../container-station/homes: permission denied` | Docker was run by hand without `DOCKER_CONFIG`; see the commands above. |
| `no container uses ...` | The app was removed. Create it again in Container Station from this repo's `docker-compose.yml`, with a tag that exists. |
| The new version is rolled back | Read the log lines the script printed. A missing setting is named there. |
| Plex is down after a power cut | Wait 15 minutes; see [Plex recovery](#plex-recovery). |
| The bot is up but doesn't answer | Open `http://<NAS>:3001/healthz`. A 503 means it isn't connected to Discord. |

Logs: Container Station, or `docker logs --tail 50 slavarr-slavarr-1` over SSH, after the `PATH` line above.

## Security

Build with the script, or from `git archive`, never from a folder that holds a `.env` file. Anyone who can download
an image can read every file in it.

## Announcing a release

Add an entry at the top of `RELEASES` in `src/discord_app/about.py`, with a new id. After the next deploy the bot posts
it once, with `@everyone`, in the channel set by `UPDATES_CHANNEL_ID` in the NAS `.env`. The bot needs the
**Mention Everyone** permission in that channel for people to be notified. Leave that setting out of your local `.env`, so
test runs don't post anything.

## Feedback to GitHub

`/feedback` needs `GITHUB_REPO` (`owner/name`) and `GITHUB_TOKEN` in the NAS `.env`. Create a
[fine-grained token](https://github.com/settings/personal-access-tokens/new) that can only access this repository, with
**Issues** and **Contents** set to read and write. Contents is for images, which are stored on the `feedback-images`
branch. The token expires on the date you choose; after that, `/feedback` says GitHub didn't accept the message.

Issues are public and don't say who sent them. To find out, search the bot's log for `Feedback #<issue number>`.
