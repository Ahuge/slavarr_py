# Slavarr

A Discord bot for adding movies and shows to Radarr and Sonarr, following downloads, and choosing or replacing versions.
It can also use Plex and Transmission.

| Command | What it does |
| --- | --- |
| `/movie_add`, `/series_add` | Search for something and add it. The bot messages you when it's ready |
| `/movie_status`, `/series_status` | Follow a download |
| `/movie_versions`, `/series_versions` | See the available versions, and download or replace one |
| `/movie_optimize`, `/series_optimize` | Make an extra copy that old TVs can play (needs Plex Pass) |
| `/replacements` | Check on the versions you asked to replace |
| `/help` | List all commands |
| `/feedback` | Send text and images, which become a GitHub issue |

## Run it locally

Needs Python 3.11 or newer.

```bash
cp .env.example .env        # then fill it in
python -m venv .venv
source .venv/bin/activate   # on Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m src.discord_app.main
```

The log shows a link for inviting the bot to your server. The same process runs a web server on port 3001:
`/healthz` reports whether the bot is connected, and `/` receives Radarr and Sonarr webhooks (**Connect > Webhook**).

The bot welcomes new members, so **Server Members Intent** must be on under Bot in the
[Discord Developer Portal](https://discord.com/developers/applications). Without it the bot can't start.

## Test it

```bash
PYTHONPATH=src python -m pytest tests/ -v
```

## More

- [Deploying to the NAS](docs/deployment.md): deploy, roll back, change settings, fix problems
- [Radarr, Sonarr and Plex settings](docs/media-settings.md): quality order, size limits, what the marks mean, and copies for old TVs
- [AGENTS.md](AGENTS.md): how the code is organized
