"""Browse the available versions (releases) of a movie or show, and grab one."""
import logging
import math
import re

import discord

from discord_app.replacer import ReplaceError
from discord_app.ui import SafeView

log = logging.getLogger(__name__)

PAGE_SIZE = 25  # Discord's limit for one menu

# Radarr/Sonarr reject every version once a file exists. These say nothing about the
# version itself, so they are kept apart from real concerns such as having no seeders.
EXISTING_FILE_PREFIXES = (
    "existing file", "not an upgrade for existing", "not a custom format upgrade for existing",
    "unable to determine release group for the existing file", "release is a repack for a different release group",
)

HUGE_MOVIE = 25_000_000_000  # bytes; bigger movies are marked red

GOOD, WARN, BAD = 0, 1, 2
ICONS = {GOOD: "✅", WARN: "⚠️", BAD: "🔴"}
COLORS = {GOOD: 0x2ECC71, WARN: 0xF39C12, BAD: 0xE74C3C}

# Radarr/Sonarr wording -> plain wording. Anything not listed is shown as it is.
PLAIN_REASONS = [
    (r"(.+) is not wanted in profile", r"\1 is turned off on this server"),
    (r"(?:quality for )?release in queue .*", "Another version is already downloading"),
    (r"([\d.]+ \w+) is larger than maximum allowed ([\d.]+ \w+).*", r"Over the server's \2 limit"),
    (r"([\d.]+ \w+) is smaller than minimum allowed.*", "Suspiciously small"),
    (r"not enough seeders: (\d+).*", r"Only \1 seeder(s)"),
    (r"hardcode subs found.*", "Subtitles are burned into the picture"),
    (r"(.+) is wanted, but found (.+)", r"Language is \2, not \1"),
    (r"episode wasn't requested.*", "Includes other episodes"),
    (r"unable to parse release", "The server can't tell what this is"),
]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def quality_name(item: dict) -> str:
    return ((item.get("quality") or {}).get("quality") or {}).get("name") or "Unknown quality"


def size_text(size) -> str:
    return f"{size / 1_000_000_000:.1f} GB" if isinstance(size, (int, float)) and size > 0 else "size unknown"


def is_movie(release: dict) -> bool:
    return not any(key in release for key in ("fullSeason", "seasonNumber", "seriesId"))


def serious_problems(release: dict) -> list[str]:
    """Reasons that mark a version red."""
    problems = []
    if release.get("seeders") == 0:
        problems.append("No seeders, may never finish")
    size = release.get("size") or 0
    if is_movie(release) and size > HUGE_MOVIE:
        problems.append(f"Huge file ({size_text(size)})")
    return problems


def _plain_reason(reason: str, release: dict) -> str:
    if re.match(r"custom formats .*below .*minimum", reason, re.I):
        # The server's score is mostly about size, but it also drops unusual formats
        big = (release.get("size") or 0) > 8_000_000_000
        return "Bigger than the server prefers" if big else "Not a format the server prefers"
    for pattern, plain in PLAIN_REASONS:
        match = re.fullmatch(pattern, reason, re.I)
        if match:
            return match.expand(plain)
    return reason


def concerns(release: dict) -> list[str]:
    """Reasons to be wary of this version, worst first, ignoring that a file already exists."""
    serious = serious_problems(release)
    reasons = serious + ([release["avoid"]] if release.get("avoid") else [])
    for rejection in map(str, release.get("rejections") or []):
        lowered = rejection.lower()
        if lowered.startswith(EXISTING_FILE_PREFIXES):
            continue
        if release.get("seeders") == 0 and lowered.startswith("not enough seeders"):
            continue  # already said
        reason = _plain_reason(rejection, release)
        if reason == "Bigger than the server prefers" and any(p.startswith("Huge file") for p in serious):
            continue
        reasons.append(reason)
    return list(dict.fromkeys(reasons))


def severity(release: dict) -> int:
    if serious_problems(release):
        return BAD
    return WARN if concerns(release) else GOOD


def replaces_file(release: dict) -> bool:
    return any(
        str(r).lower().startswith(EXISTING_FILE_PREFIXES) for r in release.get("rejections") or []
    )


def is_wanted(release: dict) -> bool:
    """Radarr/Sonarr would download this by itself, if it hadn't already found one."""
    return all(
        re.match(r"(quality for )?release in queue\b", str(r), re.I) for r in release.get("rejections") or []
    )


def looks_like(release: dict, file: dict) -> bool:
    """Same quality and nearly the same size: probably the release this file came from."""
    size, file_size = release.get("size") or 0, file.get("size") or 0
    return bool(file_size) and quality_name(release) == quality_name(file) and abs(size - file_size) <= 0.02 * file_size


def episode_text(release: dict) -> str | None:
    """What a show's release covers; None for movies."""
    if release.get("fullSeason"):
        return f"Season {release.get('seasonNumber')} (full)"
    episodes = release.get("episodeNumbers")
    if episodes:
        return f"S{release.get('seasonNumber') or 0:02d}" + "".join(f"E{e:02d}" for e in episodes)
    return None


def option_label(release: dict) -> str:
    parts = [episode_text(release), quality_name(release), size_text(release.get("size"))]
    if release.get("seeders") is not None:
        parts.append(f"{release['seeders']} seeders")
    return _clip(" • ".join(p for p in parts if p), 100)


def option_description(release: dict) -> str:
    """Why a version is red or yellow, then its name."""
    reasons = concerns(release)
    text = ", ".join(reasons[:2]) + (f" (+{len(reasons) - 2} more)" if len(reasons) > 2 else "")
    title = release.get("title") or "Unnamed release"
    return _clip(f"{text} • {title}" if text else title, 100)


def sort_releases(releases: list[dict]) -> list[dict]:
    """Best first: fewest warnings (green, yellow, red), whole seasons, then the order Radarr/Sonarr would use.

    That order (`releaseWeight`) follows the quality profile; the rest is for when it is missing."""
    def rank(r: dict):
        resolution = ((r.get("quality") or {}).get("quality") or {}).get("resolution") or 0
        return (
            severity(r), not r.get("fullSeason"), r.get("releaseWeight") or 0, -resolution,
            -(r.get("customFormatScore") or 0), -(r.get("seeders") or 0),
        )

    return sorted((r for r in releases if r.get("guid")), key=rank)


def release_embed(release: dict, replacing: bool = False) -> discord.Embed:
    problems, level = concerns(release), severity(release)
    embed = discord.Embed(
        title=_clip(release.get("title") or "Unnamed release", 256),
        color=COLORS[level],
    )
    covers = episode_text(release)
    if covers:
        embed.add_field(name="Covers", value=covers)
    embed.add_field(name="Quality", value=quality_name(release))
    embed.add_field(name="Size", value=size_text(release.get("size")))
    if release.get("seeders") is not None:
        embed.add_field(name="Seeders / leechers", value=f"{release['seeders']} / {release.get('leechers') or 0}")
    languages = ", ".join(lang.get("name", "?") for lang in release.get("languages") or [])
    embed.add_field(name="Language", value=_clip(languages or "Unknown", 1024))
    if release.get("age") is not None:
        embed.add_field(name="Age", value=f"{release['age']} days")
    embed.add_field(name="Source", value=_clip(release.get("indexer") or "Unknown", 1024))
    formats = ", ".join(f.get("name", "?") for f in release.get("customFormats") or [])
    if formats:
        embed.add_field(name="Tags", value=_clip(formats, 1024))
    if problems:
        embed.add_field(
            name="🔴 Not recommended" if level == BAD else "⚠️ Possible problems",
            value=_clip("\n".join(f"• {p}" for p in problems), 1024),
            inline=False,
        )
    if replacing:
        embed.add_field(
            name="🔁 This replaces your copy",
            value="Your current copy stays until this one has downloaded and passed its checks. "
            "It is then swapped, and the old file is removed.",
            inline=False,
        )
    elif replaces_file(release):
        embed.add_field(
            name="ℹ️ You already have a copy",
            value="Your current file stays until this one is imported. If this version ranks the same or "
            "lower, it may download without replacing it.",
            inline=False,
        )
    return embed


class VersionPickerView(SafeView):
    """Pick a version to see its details, then confirm with the Grab button."""

    def __init__(self, service, releases: list[dict], status_command: str, *, replace=None, has_copy: bool = True,
                 avoid: dict[str, str] | None = None, timeout: float | None = 600.0):
        """`replace(interaction, release)` is used instead of a plain grab. It makes sure this version ends up
        in the library, even if Radarr/Sonarr prefer another. `has_copy` says if there is a file to replace now.
        `avoid` maps release names to a reason not to pick them."""
        super().__init__(timeout=timeout)
        self.service = service  # RadarrClient or SonarrClient
        self.replace = replace
        self.replacing = replace is not None and has_copy
        self.releases = sort_releases([{**r, "avoid": (avoid or {}).get(r.get("title"))} for r in releases])
        self.status_command = status_command
        self.selected: int | None = None
        self.page = 0
        self.rebuild()

    @property
    def pages(self) -> int:
        return max(1, math.ceil(len(self.releases) / PAGE_SIZE))

    def summary(self) -> str:
        levels = [severity(r) for r in self.releases]
        text = f"Found **{len(levels)}** versions: " + ", ".join(
            f"{ICONS[level]} {levels.count(level)} {name}"
            for level, name in ((GOOD, "good"), (WARN, "with a warning"), (BAD, "not recommended"))
            if level in levels
        ) + "."
        if self.pages > 1:
            text += f" Page {self.page + 1} of {self.pages}."
        return text + " Pick one to see its details."

    def rebuild(self):
        self.clear_items()
        self.add_item(VersionSelect(self))
        if self.pages > 1:
            self.add_item(PageButton("◀ Previous", -1, disabled=self.page == 0))
            self.add_item(PageButton("Next ▶", 1, disabled=self.page >= self.pages - 1))
        self.add_item(PickForMeButton(disabled=not self.releases or bool(concerns(self.releases[0]))))
        self.add_item(GrabButton(replacing=self.replacing, disabled=self.selected is None))

    async def show_selected(self, interaction: discord.Interaction, index: int):
        self.selected = index
        self.page = index // PAGE_SIZE
        self.rebuild()
        embed = release_embed(self.releases[index], replacing=self.replacing)
        await interaction.response.edit_message(content=self.summary(), embed=embed, view=self)


class VersionSelect(discord.ui.Select):
    def __init__(self, picker: VersionPickerView):
        start = picker.page * PAGE_SIZE
        options = [
            discord.SelectOption(
                label=option_label(r),
                description=option_description(r),
                value=str(i),
                emoji=ICONS[severity(r)],
                default=i == picker.selected,
            )
            for i, r in enumerate(picker.releases[start:start + PAGE_SIZE], start)
        ]
        super().__init__(placeholder="Choose a version…", options=options)

    async def callback(self, interaction: discord.Interaction):
        view: VersionPickerView = self.view  # type: ignore
        await view.show_selected(interaction, int(self.values[0]))


class PageButton(discord.ui.Button):
    def __init__(self, label: str, step: int, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.step = step

    async def callback(self, interaction: discord.Interaction):
        view: VersionPickerView = self.view  # type: ignore
        view.page = min(max(view.page + self.step, 0), view.pages - 1)
        view.selected = None  # never leave Grab armed for something off screen
        view.rebuild()
        await interaction.response.edit_message(content=view.summary(), embed=None, view=view)


class PickForMeButton(discord.ui.Button):
    """Selects the best-ranked version without known problems; the user still confirms."""

    def __init__(self, disabled: bool):
        super().__init__(label="Pick for me", style=discord.ButtonStyle.primary, disabled=disabled)

    async def callback(self, interaction: discord.Interaction):
        view: VersionPickerView = self.view  # type: ignore
        await view.show_selected(interaction, 0)  # the best one is sorted first


class GrabButton(discord.ui.Button):
    def __init__(self, replacing: bool, disabled: bool):
        super().__init__(
            label="Replace my copy" if replacing else "Grab this version",
            style=discord.ButtonStyle.danger if replacing else discord.ButtonStyle.success,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction):
        view: VersionPickerView = self.view  # type: ignore
        release = view.releases[view.selected]
        # Remove the controls first, so a double click can't grab twice
        await interaction.response.edit_message(content="⏳ Sending to the download client…", view=None)
        try:
            if view.replace:
                await view.replace(interaction, release)
            else:
                await view.service.post_release(release["guid"], int(release.get("indexerId") or 0))
        except ReplaceError as e:
            await interaction.edit_original_response(content=f"ℹ️ {e}", view=view)
            return
        except Exception as e:
            log.warning("Grab failed: %r", e)
            await interaction.edit_original_response(
                content="❌ Couldn't grab that version. Pick another, or search again if this list is old.",
                view=view,
            )
            return
        log.info("%s grabbed %s", interaction.user, release.get("title"))
        view.stop()
        message = f"✅ Download started. Use `/{view.status_command}` to follow it."
        if view.replace:
            done = "has replaced your copy" if view.replacing else "is ready"
            message += f" I'll message you when it {done}, or check `/replacements`."
        await interaction.edit_original_response(content=message)
