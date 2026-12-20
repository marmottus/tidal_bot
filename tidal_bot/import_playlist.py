import difflib
import logging
import re
import tempfile
import unicodedata
from enum import Enum
from itertools import islice
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, TypeAdapter, ValidationError

from tidal_bot.api import Playlist, Track, normalize_artist_name
from tidal_bot.bot.telegram import TelegramSender, markdown_escape
from tidal_bot.tidal.tidal import MyTidal

logger = logging.getLogger("import")
IMPORT_CACHE_DIR = Path(__file__).parent.parent / ".session" / "import"
SKIPPED_CANDIDATES_PATH = IMPORT_CACHE_DIR / "skipped-candidates.yaml"


class SongEntry(BaseModel):
    artist: str
    song: str
    alphabet: Literal["ukrainian", "cyrillic"] | None = None

    def full_name(self) -> str:
        return f"{self.song} - {self.artist}"


class PlaylistTarget(BaseModel):
    name: str
    public: bool = False
    folder: str | None = None


class PlaylistFile(BaseModel):
    playlists: list[PlaylistTarget]
    songs: list[SongEntry]


class SkipChoice(Enum):
    ONCE = "once"
    REMEMBER = "remember"


type SkippedCandidates = dict[str, list[str]]


def _load_skipped_candidates(path: Path) -> SkippedCandidates:
    if not path.exists():
        return {}

    with path.open(encoding="utf-8") as f:
        adapter = TypeAdapter(dict[str, list[str]])
        return adapter.validate_python(yaml.safe_load(f))


def _save_skipped_candidates(path: Path, skipped: SkippedCandidates) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as f:
            temp_path = Path(f.name)
            yaml.safe_dump(skipped, f, allow_unicode=True, sort_keys=True)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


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


_UKRAINIAN_TRANSLITERATION = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "h",
    "ґ": "g",
    "д": "d",
    "е": "e",
    "є": "ie",
    "ж": "zh",
    "з": "z",
    "и": "y",
    "і": "i",
    "ї": "i",
    "й": "i",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "kh",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ь": "",
    "ю": "iu",
    "я": "ia",
}

_UKRAINIAN_INITIAL = {
    "є": "ye",
    "ї": "yi",
    "й": "y",
    "ю": "yu",
    "я": "ya",
}

_PARENTHESIZED_TITLE = re.compile(r"\s*[\(\[].*?[\)\]]\s*$")
_PARENTHESIZED_PART = re.compile(r"[\(\[]([^)\]]+)[\)\]]")

_LATIN_UKRAINIAN_PREFIXES = (
    ("shch", ("щ",)),
    ("zh", ("ж",)),
    ("kh", ("х",)),
    ("ts", ("ц",)),
    ("ch", ("ч",)),
    ("sh", ("ш",)),
    ("ye", ("є",)),
    ("yi", ("ї",)),
    ("yu", ("ю",)),
    ("ya", ("я",)),
    ("ie", ("є",)),
    ("iu", ("ю",)),
    ("ia", ("я", "іа", "ія")),
)

_LATIN_UKRAINIAN_LETTERS = {
    "a": ("а",),
    "b": ("б",),
    "c": ("ц",),
    "d": ("д",),
    "e": ("е",),
    "f": ("ф",),
    "g": ("ґ", "г"),
    "h": ("г",),
    "i": ("і", "и", "ї"),
    "j": ("й",),
    "k": ("к",),
    "l": ("л",),
    "m": ("м",),
    "n": ("н",),
    "o": ("о",),
    "p": ("п",),
    "r": ("р",),
    "s": ("с",),
    "t": ("т",),
    "u": ("у",),
    "v": ("в",),
    "w": ("в",),
    "x": ("кс",),
    "y": ("и", "й"),
    "z": ("з",),
}


def _normalize_title(title: str) -> str:
    lowered = title.lower()
    transliterated = "".join(
        (
            _UKRAINIAN_INITIAL[char]
            if char in _UKRAINIAN_INITIAL
            and (index == 0 or not lowered[index - 1].isalpha())
            else _UKRAINIAN_TRANSLITERATION.get(char, char)
        )
        for index, char in enumerate(lowered)
    )
    normalized = unicodedata.normalize("NFD", transliterated)
    without_punctuation = "".join(
        " " if unicodedata.category(char).startswith("P") else char
        for char in normalized
    )
    ascii_title = without_punctuation.encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_title.split())


def _latin_to_ukrainian_variants(text: str, limit: int = 64) -> list[str]:
    lowered = text.casefold()
    variants = [""]
    index = 0

    while index < len(lowered):
        matched = False
        for prefix, prefix_replacements in _LATIN_UKRAINIAN_PREFIXES:
            if lowered.startswith(prefix, index):
                variants = list(
                    islice(
                        (
                            variant + replacement
                            for variant in variants
                            for replacement in prefix_replacements
                        ),
                        limit,
                    )
                )
                index += len(prefix)
                matched = True
                break

        if matched:
            continue

        char = lowered[index]
        replacements = _LATIN_UKRAINIAN_LETTERS.get(char)
        if replacements is None:
            variants = [variant + char for variant in variants]
        else:
            variants = list(
                islice(
                    (
                        variant + replacement
                        for replacement in replacements
                        for variant in variants
                    ),
                    limit,
                )
            )
        index += 1

    return variants


def _title_variants(
    title: str,
    alphabet: Literal["ukrainian", "cyrillic"] | None = None,
) -> set[str]:
    variants = {_normalize_title(title)}
    base_title = _PARENTHESIZED_TITLE.sub("", title)
    variants.add(_normalize_title(base_title))
    variants.update(
        _normalize_title(part) for part in _PARENTHESIZED_PART.findall(title)
    )
    if alphabet in ("ukrainian", "cyrillic"):
        variants.update(
            _normalize_title(ukrainian_title)
            for ukrainian_title in _latin_to_ukrainian_variants(title)
        )
    variants.discard("")
    return variants


def _artists_match(song: SongEntry, track: Track) -> bool:
    song_artists = normalize_artist_name(song.artist)
    track_artists: set[str] = set()
    for artist in track.artists:
        track_artists.update(normalize_artist_name(artist))

    if song.alphabet in ("ukrainian", "cyrillic"):
        song_artists.update(_title_variants(song.artist, song.alphabet))
        track_artists.update(
            variant
            for artist in track.artists
            for variant in _title_variants(artist, song.alphabet)
        )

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


def _titles_are_similar(
    a: str,
    b: str,
    alphabet: Literal["ukrainian", "cyrillic"] | None = None,
) -> bool:
    variants_a = _title_variants(a, alphabet)
    variants_b = _title_variants(b, alphabet)

    for variant_a in variants_a:
        for variant_b in variants_b:
            if variant_a in variant_b or variant_b in variant_a:
                return True

            if difflib.SequenceMatcher(None, variant_a, variant_b).ratio() >= 0.8:
                return True

    return False


def _song_matches_track(song: SongEntry, track: Track) -> bool:
    if not (
        _title_variants(song.song, song.alphabet)
        & _title_variants(track.name, song.alphabet)
    ):
        return False

    return _artists_match(song, track)


def _filter_candidates(
    song: SongEntry,
    candidates: list[Track],
    skipped_isrcs: set[str],
) -> tuple[list[Track], bool]:
    """Keep only relevant tracks (artist and similar title), exact matches first."""
    relevant = [
        track
        for track in candidates
        if _artists_match(song, track)
        and _titles_are_similar(song.song, track.name, song.alphabet)
    ]

    available = [t for t in relevant if t.isrc.upper() not in skipped_isrcs]
    available.sort(key=lambda t: not _song_matches_track(song, t))
    return available[:5], len(available) < len(relevant)


def _alternate_search_queries(song: SongEntry) -> list[str]:
    if song.alphabet not in ("ukrainian", "cyrillic"):
        return []

    title_variants = _latin_to_ukrainian_variants(song.song, 4)
    artist_variants = _latin_to_ukrainian_variants(song.artist, 4)
    queries = [
        f"{title} {artist}" for title in title_variants for artist in artist_variants
    ]
    queries.extend(title_variants)
    return list(dict.fromkeys(queries))


def _search_all_tracks(
    tidal: MyTidal,
    queries: list[str],
    limit: int,
) -> list[Track]:
    tracks: list[Track] = []
    seen: set[str] = set()
    for query in queries:
        for track in tidal.search_tracks(query, limit=limit):
            key = track.isrc.upper()
            if key and key not in seen:
                seen.add(key)
                tracks.append(track)
    return tracks


def _ask_track_choice(
    playlist_names: str,
    num_candidates: int,
) -> int | SkipChoice:
    prompt = (
        f"➕ Add to {playlist_names}? "
        f"[Enter = add 1, 1-{num_candidates} = pick, "
        "s = skip and remember shown candidates, n = skip once] "
    )

    while True:
        choice = input(prompt).strip().lower()

        if choice in ("n", "no"):
            return SkipChoice.ONCE

        if choice in ("s", "skip", "r", "remember"):
            return SkipChoice.REMEMBER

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
    skipped: SkippedCandidates,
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
    file_key = str(yaml_path.resolve())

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

        skipped_isrcs = {isrc.upper() for isrc in skipped.get(file_key, [])}
        search_queries = [
            f"{song.song} {song.artist}",
            *_alternate_search_queries(song),
        ]
        candidates, had_skipped = _filter_candidates(
            song,
            _search_all_tracks(tidal, search_queries, limit=10),
            skipped_isrcs,
        )
        if not candidates:
            # The artist name may be incomplete or differ in Tidal, retry on title
            title_queries = [song.song, *_alternate_search_queries(song)[-4:]]
            candidates, retry_had_skipped = _filter_candidates(
                song,
                _search_all_tracks(tidal, title_queries, limit=25),
                skipped_isrcs,
            )
            had_skipped = had_skipped or retry_had_skipped

        if not candidates:
            if had_skipped:
                logger.info(
                    "🚫 All found candidates for %s were previously rejected",
                    song.full_name(),
                )
                declined.append(song)
            else:
                logger.warning("❓ No Tidal track found for %s", song.full_name())
                not_found.append(song)
            continue

        logger.info("🎵 Candidates for %s:", song.full_name())
        for i, candidate in enumerate(candidates, start=1):
            album = f" [{candidate.album.name}]" if candidate.album else ""
            year = (
                tidal.get_album_release_year(candidate.album)
                if candidate.album
                else None
            )
            year_text = str(year) if year is not None else "year unknown"
            logger.info(
                "  %d. %s%s (%s)",
                i,
                candidate.full_name(),
                album,
                year_text,
            )

        playlist_names = ", ".join(f"'{p.name}'" for _, p in missing_from)
        choice = _ask_track_choice(playlist_names, len(candidates))
        if isinstance(choice, SkipChoice):
            if choice == SkipChoice.REMEMBER:
                updated = {
                    **skipped,
                    file_key: sorted(
                        skipped_isrcs | {t.isrc.upper() for t in candidates}
                    ),
                }
                try:
                    _save_skipped_candidates(SKIPPED_CANDIDATES_PATH, updated)
                except (OSError, yaml.YAMLError) as e:
                    logger.error(
                        "Failed to save skipped candidates to %s: %s",
                        SKIPPED_CANDIDATES_PATH,
                        e,
                    )
                    return 1
                skipped.update(updated)
                logger.info(
                    "💾 Remembered %d rejected candidates for %s",
                    len(candidates),
                    song.full_name(),
                )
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

    try:
        skipped = _load_skipped_candidates(SKIPPED_CANDIDATES_PATH)
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as e:
        logger.error(
            "Failed to load skipped candidates from %s: %s",
            SKIPPED_CANDIDATES_PATH,
            e,
        )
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
        if (
            await _import_songs(tidal, yaml_path, config, playlists, ordered, skipped)
            != 0
        ):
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
