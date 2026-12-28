# Radarr, Sonarr and Plex settings

These live in Radarr, Sonarr and Plex, not in this repo, but they decide what gets downloaded and how the bot sorts and
marks versions. This is how they were set on 2026-12-21. Space on the NAS is limited, so small files are preferred.

## Quality profiles

| Profile | Best to worst |
| --- | --- |
| HD - 720p/1080p (most titles) | 1080p web, 1080p TV, 1080p Blu-ray, 720p web, 720p Blu-ray, 720p TV |
| HD-1080p | 1080p web, 1080p TV, 1080p Blu-ray |
| HD-720p | 720p web, 720p Blu-ray, 720p TV |

- Remuxes and 4K are off. A 4K movie already in the library stays there.
- Automatic upgrades are off, so changing the order doesn't download the library again.
- **In the API, the last item in a profile is the best one.** The website shows the best one at the top.

## Size

| What | Limit | Set by |
| --- | --- | --- |
| Movies | 8 GB (6 GB for the MeGusta and LAMA formats) | Custom formats and a minimum score of 50 |
| TV | 30 MB per minute: about 1.4 GB for 45 minutes, 1.9 GB for an hour | Sonarr > Settings > Quality |

The custom formats "Small Size" (up to 4 GB) and "Medium Size" (up to 8 GB) are what lift a version over the minimum
score. Bigger versions, and names that mention neither x264/H.264 nor x265/HEVC, score too low. They are never
picked automatically, but can be picked by hand.

The 8 GB limit also applies to a full season in one download, so large season packs get a warning too.

## x265 before x264

MeGusta and LAMA versions have their own scores, with x265 above x264. "x265 (any group)" adds 40 for everyone else.
Keep it below 50, or it would let big files past the minimum score. Quality order counts before any of these scores.

## File names

Sonarr's "Rename Episodes" is on (Settings > Media Management, since 2026-12-28). New episodes get names like
`Show - S01E01 - Title WEBRip-1080p.mkv`. Older files keep their names, and files that are still seeding aren't touched.

**Keep it on.** When one file of a season is named after the whole season, Sonarr can't tell which episode it is. The
bot then imports it if exactly one episode is missing and the size fits, and tells the owner. With renaming off the
file would keep its bad name, so the bot leaves it alone and only reports it.

## Replaced files

Both apps move replaced files to a recycle bin (`/movies/.recycle/` and `/tv/.recycle/`) and empty it after 7 days.

## How the bot marks versions

| Mark | Meaning |
| --- | --- |
| ✅ | No known problems |
| ⚠️ | Radarr or Sonarr has an objection, or someone replaced this version before |
| 🔴 | No seeders, or a movie over 25 GB (`HUGE_MOVIE` in `version_picker.py`) |

## Plex: copies for old TVs

`/movie_optimize` and `/series_optimize` use Plex's Optimize feature to make an extra x264 copy. The original stays.

| Choice | Copy | Space per hour of video |
| --- | --- | --- |
| Old TV | 1080p, 8 Mbps | about 3.7 GB |
| Very old or slow TV | 720p, 4 Mbps | about 1.9 GB |

- **Keep "Enable HEVC Optimization" off** (Plex > Settings > Transcoder). With it on, Plex makes x265 copies, which
  many old TVs can't play. The bot warns when it is on.
- If it was on while a copy was made, turn it off **and restart Plex**. Until a restart, Plex keeps making x265 for
  the device types it used in the meantime (seen in Plex 1.43.5).
- Plex's own presets, "Optimized for TV" and "Optimized for Mobile", also gave x265, so the bot doesn't use them.
- Copies are stored in a `Plex Versions` folder next to the original. To remove one, use Plex > Settings > Optimized Versions.
