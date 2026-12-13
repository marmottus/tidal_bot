import difflib
import logging
import unicodedata
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from tidal_bot.api import Playlist, Track, normalize_artist_name
from tidal_bot.bot.telegram import TelegramSender, markdown_escape
from tidal_bot.tidal.tidal import MyTidal

logger = logging.getLogger("import")


class SongEntry(BaseModel):
    artist: str
    song: str

    def full_name(self) -> str:
        return f"{self.song} - {self.artist}"


class PlaylistTarget(BaseModel):
    name: str
    public: bool = False
    folder: str | None = None


class PlaylistFile(BaseModel):
    playlists: list[PlaylistTarget]
    songs: list[SongEntry]


def _parse_playlist_file(yaml_path: Path) -> PlaylistFile | None:
    if not yaml_path.exists():
        logger.error("Playlist file %s does not exist", yaml_path)
        return None

    logger.info("Loading playlist from %s", yaml_path)
    with yaml_path.open() as f:
        yaml_data = yaml.safe_load(f)

    try:
        return PlaylistFile.model_validate(yaml_data)
    except ValidationError as e:
        logger.error("Failed to parse playlist file %s: %s", yaml_path, e)
        return None


def _normalize_title(title: str) -> str:
    normalized = unicodedata.normalize("NFD", title.casefold())
    without_punctuation = "".join(
        " " if unicodedata.category(char).startswith("P") else char
        for char in normalized
    )
    ascii_title = without_punctuation.encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_title.split())


def _artists_match(song: SongEntry, track: Track) -> bool:
    song_artists = normalize_artist_name(song.artist)
    track_artists: set[str] = set()
    for artist in track.artists:
        track_artists.update(normalize_artist_name(artist))

    if song_artists & track_artists:
        return True

    # Accept partial names, e.g. "Laura" for "Laura Põldvere"
    return any(
        _is_word_subset(a, b) or _is_word_subset(b, a)
        for a in song_artists
        for b in track_artists
    )


def _is_word_subset(a: str, b: str) -> bool:
    words_a = set(a.split())
    return bool(words_a) and words_a <= set(b.split())


def _titles_are_similar(a: str, b: str) -> bool:
    normalized_a = _normalize_title(a)
    normalized_b = _normalize_title(b)

    if normalized_a in normalized_b or normalized_b in normalized_a:
        return True

    return difflib.SequenceMatcher(None, normalized_a, normalized_b).ratio() >= 0.8


def _song_matches_track(song: SongEntry, track: Track) -> bool:
    if _normalize_title(song.song) != _normalize_title(track.name):
        return False

    return _artists_match(song, track)


def _filter_candidates(song: SongEntry, candidates: list[Track]) -> list[Track]:
    """Keep only relevant tracks (artist and similar title), exact matches first."""
    relevant = [
        track
        for track in candidates
        if _artists_match(song, track) and _titles_are_similar(song.song, track.name)
    ]

    return sorted(relevant, key=lambda t: not _song_matches_track(song, t))[:5]


def _ask_track_choice(playlist_names: str, num_candidates: int) -> int | None:
    prompt = (
        f"➕ Add to {playlist_names}? "
        f"[Enter = add 1, 1-{num_candidates} = pick, s = skip] "
    )

    while True:
        choice = input(prompt).strip().lower()

        if choice in ("s", "n", "skip", "no"):
            return None

        if not choice:
            return 0

        if choice.isdigit() and 1 <= int(choice) <= num_candidates:
            return int(choice) - 1

        logger.warning("Invalid choice: %s", choice)


async def _send_summary(
    yaml_path: Path,
    playlists: list[Playlist],
    added: dict[str, list[Track]],
    not_found: list[SongEntry],
    errors: list[tuple[SongEntry, str]],
) -> None:
    try:
        bot = TelegramSender()
    except Exception as e:
        logger.warning("Telegram notification disabled: %s", e)
        return

    lines = [f"🎵 Playlist import from *{markdown_escape(yaml_path.name)}*"]

    for playlist in playlists:
        tracks = added[playlist.name]
        if not tracks:
            continue

        lines.append("")
        lines.append(f"📋 *{markdown_escape(playlist.name)}*")
        if playlist.uri:
            lines.append(f"🔗 [Open in Tidal]({playlist.uri})")
        lines.append(f"✅ *Added*: {len(tracks)}")
        lines.extend(f" 🎤 {markdown_escape(t.full_name())}" for t in tracks)

    if not_found:
        lines.append("")
        lines.append("*Tracks not found:*")
        lines.extend(f" ❓ {markdown_escape(s.full_name())}" for s in not_found)

    if errors:
        lines.append("")
        lines.append("*Tracks with errors:*")
        lines.extend(
            f" ❌ {markdown_escape(f'{s.full_name()} ({name})')}" for s, name in errors
        )

    await bot.send_message(message="\n".join(lines))


type PlaylistKey = tuple[str | None, str]


def _playlist_key(target: PlaylistTarget) -> PlaylistKey:
    return (target.folder, target.name)


async def _import_songs(
    tidal: MyTidal,
    yaml_path: Path,
    config: PlaylistFile,
    playlists: dict[PlaylistKey, Playlist],
    ordered: dict[PlaylistKey, list[Track]],
) -> int:
    targets = [
        (_playlist_key(t), playlists[_playlist_key(t)]) for t in config.playlists
    ]
    target_playlists = [playlist for _, playlist in targets]

    added: dict[str, list[Track]] = {p.name: [] for p in target_playlists}
    already_present: list[SongEntry] = []
    declined: list[SongEntry] = []
    not_found: list[SongEntry] = []
    errors: list[tuple[SongEntry, str]] = []

    for song in config.songs:
        missing_from: list[tuple[PlaylistKey, Playlist]] = []
        for key, playlist in targets:
            present = next(
                (t for t in playlist.tracks if _song_matches_track(song, t)), None
            )
            if present is None:
                missing_from.append((key, playlist))
            else:
                ordered[key].append(present)

        if not missing_from:
            logger.info("⏭️  %s already in all playlists, skipping", song.full_name())
            already_present.append(song)
            continue

        candidates = _filter_candidates(
            song, tidal.search_tracks(f"{song.song} {song.artist}", limit=10)
        )
        if not candidates:
            # The artist name may be incomplete or differ in Tidal, retry on title
            candidates = _filter_candidates(
                song, tidal.search_tracks(song.song, limit=25)
            )

        if not candidates:
            logger.warning("❓ No Tidal track found for %s", song.full_name())
            not_found.append(song)
            continue

        logger.info("🎵 Candidates for %s:", song.full_name())
        for i, candidate in enumerate(candidates, start=1):
            album = f" [{candidate.album.name}]" if candidate.album else ""
            logger.info("  %d. %s%s", i, candidate.full_name(), album)

        playlist_names = ", ".join(f"'{p.name}'" for _, p in missing_from)
        choice = _ask_track_choice(playlist_names, len(candidates))
        if choice is None:
            logger.info("🚫 Skipping %s", song.full_name())
            declined.append(song)
            continue

        track = candidates[choice]
        for key, playlist in missing_from:
            if tidal.add_track(playlist, track):
                logger.info(
                    "✅ Added %s to playlist %s", track.full_name(), playlist.name
                )
                added[playlist.name].append(track)
                ordered[key].append(track)
            else:
                errors.append((song, playlist.name))

    logger.info("--------------------------------")
    logger.info("Import summary for %s:", yaml_path.name)
    for playlist in target_playlists:
        logger.info("  📋 %s:", playlist.name)
        logger.info("    ✅ Added: %d", len(added[playlist.name]))
        if playlist.uri:
            logger.info("    🔗 %s", playlist.uri)
    logger.info("  ⏭️  Already present: %d", len(already_present))
    logger.info("  🚫 Declined: %d", len(declined))
    logger.info("  ❓ Not found: %d", len(not_found))
    logger.info("  ❌ Errors: %d", len(errors))

    for song in not_found:
        logger.info("  ❓ %s", song.full_name())
    for song, playlist_name in errors:
        logger.info("  ❌ %s (%s)", song.full_name(), playlist_name)

    if any(added.values()) and (not_found or declined or errors):
        await _send_summary(
            yaml_path, target_playlists, added, not_found + declined, errors
        )

    return 0 if not errors else 1


async def import_playlists(yaml_paths: list[Path]) -> int:
    configs: list[tuple[Path, PlaylistFile]] = []
    exit_code = 0
    for yaml_path in yaml_paths:
        config = _parse_playlist_file(yaml_path)
        if config is None:
            exit_code = 1
        else:
            configs.append((yaml_path, config))

    if not configs:
        return 1

    tidal = MyTidal()
    try:
        await tidal.connect()
    except Exception as e:
        logger.error("Tidal connection error: %s", e)
        return 1

    # A playlist shared by several files is created and fetched only once
    playlists: dict[PlaylistKey, Playlist] = {}
    ordered: dict[PlaylistKey, list[Track]] = {}
    valid_configs: list[tuple[Path, PlaylistFile]] = []
    for yaml_path, config in configs:
        for target in config.playlists:
            key = _playlist_key(target)
            if key in playlists:
                continue

            playlist = tidal.create_playlist(
                playlist_name=target.name,
                parent_folder_name=target.folder,
                public=target.public,
            )
            if playlist is None:
                logger.error("Failed to create or get Tidal playlist %s", target.name)
                break

            playlists[key] = playlist
            ordered[key] = []
        else:
            valid_configs.append((yaml_path, config))
            continue

        logger.error("Skipping %s", yaml_path)
        exit_code = 1

    for yaml_path, config in valid_configs:
        if await _import_songs(tidal, yaml_path, config, playlists, ordered) != 0:
            exit_code = 1

    for key, playlist in playlists.items():
        if not ordered[key]:
            continue

        moves = tidal.order_playlist(playlist, ordered[key])
        if moves is None:
            logger.error("❌ Failed to reorder playlist %s", playlist.name)
            exit_code = 1
        elif moves:
            logger.info("🔀 Reordered playlist %s (%d moves)", playlist.name, moves)

    return exit_code
