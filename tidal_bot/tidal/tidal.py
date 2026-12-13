import asyncio
import logging
import time
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar

import yaml
from requests.exceptions import HTTPError, RequestException
from tidalapi.album import Album as TidalAlbum
from tidalapi.exceptions import InvalidISRC, ObjectNotFound, TidalAPIError
from tidalapi.media import Track as TidalTrack
from tidalapi.playlist import Folder as TidalFolder
from tidalapi.playlist import UserPlaylist
from tidalapi.session import Session
from tidalapi.user import LoggedInUser

from tidal_bot.api import AddedTracksResult, Album, Api, Playlist, PlaylistFilter, Track

logger = logging.getLogger("tidal")

T = TypeVar("T")


class FetchWithLimitFunc[T](Protocol):
    def __call__(self, *args: Any, **kwargs: Any) -> Sequence[T]: ...


class RetryFunc[T](Protocol):
    def __call__(self, *args: Any, **kwargs: Any) -> T: ...


def _retry_on_error[T](func: RetryFunc[T], *args: Any, **kwargs: Any) -> T | None:
    backoff_intervals = [1, 2, 5, 10, 30, 60]

    for i, backoff in enumerate(backoff_intervals):
        try:
            return func(*args, **kwargs)
        except ObjectNotFound:
            logger.info("Object not found during API call")
            return None
        except InvalidISRC:
            logger.info("Invalid ISRC during API call")
            return None
        except (HTTPError, TidalAPIError, RequestException) as e:
            logger.warning("Error during API call %s: %s", type(e), e)
            if i == len(backoff_intervals) - 1:
                logger.error("Max retries reached, giving up")
                return None

            logger.info("Retrying in %d seconds...", backoff)
            time.sleep(backoff)

    raise RuntimeError("Unreachable code in _retry_on_error")  # pragma: no cover


def _fetch_with_limit[T](
    func: FetchWithLimitFunc[T], *args: Any, message: str | None = None, **kwargs: Any
) -> Iterator[T]:
    offset = 0
    limit = 50

    while True:
        if message is not None:
            logger.debug(
                "%s at offset %d",
                message,
                offset,
            )

        items = _retry_on_error(func, *args, offset=offset, limit=limit, **kwargs)
        if items is None:
            break

        yield from items

        if len(items) < limit:
            break

        offset += limit

    return


def _parse_album(tidal_album: TidalAlbum) -> Album | None:
    if tidal_album.name is None:
        logger.debug("Tidal album name is None")
        return None

    artists = (
        {tidal_album.artist.name}
        if tidal_album.artist is not None and tidal_album.artist.name is not None
        else set()
    )

    if tidal_album.artists is None:
        logger.debug("Tidal album artists is None")
    else:
        for artist in tidal_album.artists:
            if artist.name is not None and artist.name not in artists:
                artists.add(artist.name)

    return Album(
        name=tidal_album.name,
        total_tracks=tidal_album.num_tracks
        if tidal_album.num_tracks is not None
        else 0,
        artists=artists,
        id=tidal_album.id,
        release_year=(
            tidal_album.release_date.year if tidal_album.release_date else None
        ),
    )


def _parse_track(tidal_track: TidalTrack) -> Track | None:
    if tidal_track.name is None:
        logger.debug("Tidal track name is None")
        return None

    if tidal_track.isrc is None:
        logger.debug("Tidal track ISRC is None")
        return None

    if tidal_track.id is None:
        logger.debug("Tidal track ID is None")
        return None

    if tidal_track.duration is None:
        logger.debug("Tidal track duration is None")
        return None

    if tidal_track.artists is None:
        logger.debug("Tidal track artists is None")
        artists = set()
    else:
        artists = {
            artist.name for artist in tidal_track.artists if artist.name is not None
        }

    album = _parse_album(tidal_track.album) if tidal_track.album else None

    return Track(
        name=tidal_track.name,
        artists=artists,
        isrc=tidal_track.isrc.upper(),
        id=tidal_track.id,
        duration=timedelta(seconds=tidal_track.duration),
        album=album,
    )


def _move_track(playlist: UserPlaylist, index: int, position: int) -> bool:
    # Tidal rejects edits made with an outdated ETag (412), so refresh it first
    playlist._reparse()  # noqa: SLF001
    return playlist.move_by_index(index, position)


class MyTidal(Api):
    def __init__(self) -> None:
        logger.info("Initial Tidal API")

        self._session = Session()
        self._album_release_years: dict[int, int | None] = {}

        self._session_path = (
            Path(__file__).parent.parent.parent / ".session/tidal/session.yaml"
        )
        self._session_path.parent.mkdir(parents=True, exist_ok=True)
        self._authenticated = False

        if self._session_path.exists():
            logger.debug("Load cached Tidal session %s", self._session_path)
            with self._session_path.open() as f:
                session_yaml = yaml.safe_load(f)

            try:
                token_type = session_yaml["token_type"]
                access_token = session_yaml["access_token"]
                refresh_token = session_yaml["refresh_token"]

                if self._session.load_oauth_session(
                    token_type=token_type,
                    access_token=access_token,
                    refresh_token=refresh_token,
                ):
                    logger.info(
                        "Successfully authenticated to Tidal using cached session"
                    )
                    self._authenticated = True
                    return

                logger.warning(
                    "Failed to authenticate to Tidal using cached session, "
                    "creating a new one"
                )
                self._session_path.unlink()
            except (TypeError, KeyError) as e:
                logger.warning(
                    "Error loading cached Tidal session: %s, creating a new one", e
                )
                self._session_path.unlink()

    async def connect(self) -> None:
        if self._authenticated:
            return

        logger.info("Authenticating to Tidal")

        login, future = self._session.login_oauth()

        url = login.verification_uri_complete
        if not url.startswith("https://"):
            url = "https://" + url

        logger.info("URL %s", url)
        try:
            result = await asyncio.wait_for(asyncio.wrap_future(future), timeout=30.0)
            if not result:
                logger.error("Failed to authenticate to Tidal")
                raise OSError("Tidal authentication failed")

            logger.info("Successfully authenticated to Tidal")
        except Exception as e:
            # ensure the future terminates
            login.interval = login.expires_in
            _ = await asyncio.gather(
                asyncio.wrap_future(future), return_exceptions=True
            )
            logger.error("Failed to authenticate to Tidal: %s", e)
            raise

        logger.debug("Saving Tidal session to %s", self._session_path)
        with self._session_path.open("w") as f:
            yaml.dump(
                {
                    "session_id": self._session.session_id,
                    "token_type": self._session.token_type,
                    "access_token": self._session.access_token,
                    "refresh_token": self._session.refresh_token,
                },
                f,
            )

    def create_playlist(
        self,
        playlist_name: str,
        playlist_description: str | None = None,
        parent_folder_name: str | None = None,
        public: bool = False,
    ) -> Playlist | None:
        logger.info("Creating Tidal playlist: %s", playlist_name)

        user = self._session.user

        if not isinstance(user, LoggedInUser):
            logger.error("User is not logged in")
            return None

        if parent_folder_name is not None:
            folders = _retry_on_error(user.favorites.playlist_folders)
            if folders is None:
                logger.error(
                    "Error fetching playlist folders for folder %s",
                    parent_folder_name,
                )
                return None

            tidal_folder: TidalFolder | None = None
            try:
                tidal_folder = next(
                    f
                    for f in folders
                    if f.name is not None and f.name == parent_folder_name
                )
            except StopIteration:
                logger.info("Folder %s not found, creating it", parent_folder_name)

            if tidal_folder is None:
                tidal_folder = _retry_on_error(user.create_folder, parent_folder_name)
                if tidal_folder is None:
                    logger.error(
                        "Error creating playlist folder %s",
                        parent_folder_name,
                    )
                    return None

            parent_folder_id = (
                tidal_folder.id if tidal_folder.id is not None else "root"
            )
        else:
            tidal_folder = _retry_on_error(self._session.folder)
            if tidal_folder is None:
                logger.error("Error fetching root playlist folder")
                return None

            parent_folder_id = "root"

        logger.info("Fetching playlists from folder: %s", tidal_folder.name)
        tidal_playlist: UserPlaylist | None = None
        try:
            tidal_playlist = next(
                p
                for p in _fetch_with_limit(
                    tidal_folder.items,
                    message=f"Fetching playlists from folder {tidal_folder.name}",
                )
                if isinstance(p, UserPlaylist) and p.name == playlist_name
            )
            logger.info("Playlist %s already exists", playlist_name)
        except StopIteration:
            logger.info("Playlist %s not found, creating it", playlist_name)

        existing_tracks: list[Track] = []

        if tidal_playlist is None:
            tidal_playlist = _retry_on_error(
                user.create_playlist,
                playlist_name,
                playlist_name,
                parent_id=parent_folder_id,
            )
            if tidal_playlist is None:
                logger.error("Error creating playlist %s", playlist_name)
                return None

        logger.info("Fetching tracks from playlist: %s", playlist_name)
        for tidal_track in _fetch_with_limit(
            tidal_playlist.tracks,
            message=f"Fetching tracks from playlist {playlist_name}",
        ):
            track = _parse_track(tidal_track)
            if track is not None:
                existing_tracks.append(track)

        logger.info(
            "Playlist %s has %d existing tracks", playlist_name, len(existing_tracks)
        )

        if public and not tidal_playlist.public:
            logger.info("Setting playlist %s to public", playlist_name)
            res = _retry_on_error(tidal_playlist.set_playlist_public)
            if res is None or not res:
                logger.error("Error setting playlist %s to public", playlist_name)
                return None
        elif not public and tidal_playlist.public:
            logger.info("Setting playlist %s to private", playlist_name)
            res = _retry_on_error(tidal_playlist.set_playlist_private)
            if res is None or not res:
                logger.error("Error setting playlist %s to private", playlist_name)
                return None

        if (
            playlist_description is not None
            and playlist_description != tidal_playlist.description
        ):
            logger.info("Updating playlist description for %s", playlist_name)
            res = _retry_on_error(tidal_playlist.edit, description=playlist_description)
            if res is None or not res:
                logger.error(
                    "Error updating playlist description for %s", playlist_name
                )
                return None

        return Playlist(
            name=playlist_name,
            tracks=existing_tracks,
            api_playlist=tidal_playlist,
            uri=tidal_playlist.listen_url,
        )

    def reorganize_playlist(self, playlist: Playlist, *tracks: Track) -> bool | None:
        logger.info("Reorganizing Tidal playlist: %s", playlist.name)

        if not isinstance(playlist.api_playlist, UserPlaylist):
            logger.error("Playlist is not a Tidal UserPlaylist")
            return None

        is_correct_order = True
        found_tracks: list[Track] = []
        track_index = 0
        for track in tracks:
            try:
                found_track_index, found_track = next(
                    (i, t) for i, t in enumerate(playlist.tracks) if t == track
                )
                found_tracks.append(found_track)

                if found_track_index != track_index:
                    logger.debug(
                        "Track %s is at position %d, expected position %d",
                        track.full_name(),
                        found_track_index,
                        track_index,
                    )
                    is_correct_order = False
            except StopIteration:
                continue

            track_index += 1

        if is_correct_order:
            logger.info("Playlist %s is already in correct order", playlist.name)
            return False

        logger.info("Clearing playlist %s", playlist.name)
        result = _retry_on_error(
            playlist.api_playlist.clear, chunk_size=len(playlist.tracks)
        )
        if result is None or not result:
            logger.error("Error clearing playlist %s", playlist.name)
            return None

        playlist.tracks.clear()

        logger.info("Adding tracks to playlist %s", playlist.name)
        for i, track in enumerate(found_tracks):
            logger.info(
                "✅ [%u/%u] Adding track %s to playlist %s",
                i + 1,
                len(found_tracks),
                track.full_name(),
                playlist.name,
            )
            added = _retry_on_error(playlist.api_playlist.add_by_isrc, track.isrc)
            if added is None or not added:
                logger.error(
                    "❌ Error adding track %s to playlist %s",
                    track.full_name(),
                    playlist.name,
                )
            else:
                playlist.tracks.append(track)

        return True

    def order_playlist(self, playlist: Playlist, tracks: Sequence[Track]) -> int | None:
        """Move the given tracks so they appear in the given order.

        The tracks keep the positions they already occupy in the playlist, other
        tracks are left untouched. Returns the number of moves, None on error.
        """
        if not isinstance(playlist.api_playlist, UserPlaylist):
            logger.error("Playlist is not a Tidal UserPlaylist")
            return None

        current = [
            (str(t.id), (t.isrc or "").upper())
            for t in _fetch_with_limit(
                playlist.api_playlist.tracks,
                message=f"Fetching tracks from playlist {playlist.name}",
            )
        ]

        wanted: list[str] = []
        for track in tracks:
            found = next(
                (
                    track_id
                    for track_id, isrc in current
                    if isrc == track.isrc and track_id not in wanted
                ),
                None,
            )
            if found is not None:
                wanted.append(found)

        slots = [i for i, (track_id, _) in enumerate(current) if track_id in wanted]
        order = [track_id for track_id, _ in current]
        for slot, track_id in zip(slots, wanted, strict=False):
            order[slot] = track_id

        ids = [track_id for track_id, _ in current]
        moves = 0
        for position, track_id in enumerate(order):
            if ids[position] == track_id:
                continue

            index = ids.index(track_id, position)
            logger.debug(
                "Moving track %s from position %d to %d", track_id, index, position
            )
            moved = _retry_on_error(_move_track, playlist.api_playlist, index, position)
            if moved is None or not moved:
                logger.error("Error moving track %s in %s", track_id, playlist.name)
                return None

            ids.insert(position, ids.pop(index))
            moves += 1

        return moves

    def merge_playlists(
        self,
        from_playlist: Playlist,
        dest_playlist: Playlist,
    ) -> AddedTracksResult | None:
        logger.info("--------------------------------")
        logger.info(
            "Adding tracks from playlist %s to Tidal playlist: %s",
            from_playlist.name,
            dest_playlist.name,
        )
        logger.info("--------------------------------")

        if not isinstance(dest_playlist.api_playlist, UserPlaylist):
            logger.error("Destination playlist is not a Tidal UserPlaylist")
            return None

        user = self._session.user

        if not isinstance(user, LoggedInUser):
            logger.error("User is not logged in")
            return None

        result = AddedTracksResult()

        for i, track in enumerate(
            sorted(from_playlist.tracks, key=lambda t: t.added_at or datetime.now())
        ):
            logger.debug(
                "⚙️  Processing track %d/%d: %s",
                i + 1,
                len(from_playlist.tracks),
                track.full_name(),
            )

            try:
                existing_track = next(t for t in dest_playlist.tracks if t == track)
                logger.info(
                    "⏭️  Track %s already exists in playlist %s, skipping",
                    existing_track.full_name(),
                    dest_playlist.name,
                )

                result.skipped.append(existing_track)
                result.tracks.append(existing_track)
                continue
            except StopIteration:
                pass

            found_tidal_track = self.search_track(track)
            if found_tidal_track is None:
                logger.warning(
                    "❓ Cannot add track %s to playlist %s: track not found",
                    track.full_name(),
                    dest_playlist.name,
                )
                result.not_found.append(track)
                continue

            logger.info(
                "✅ Adding track %s to playlist %s",
                found_tidal_track.full_name(),
                dest_playlist.name,
            )

            added = _retry_on_error(
                dest_playlist.api_playlist.add_by_isrc, found_tidal_track.isrc
            )
            if added is None or not added:
                logger.error(
                    "❌ Error adding track %s to playlist %s",
                    found_tidal_track.full_name(),
                    dest_playlist.name,
                )
                result.add_error.append(found_tidal_track)
            else:
                result.added.append(found_tidal_track)
                result.tracks.append(found_tidal_track)
                dest_playlist.tracks.append(found_tidal_track)

        return result

    def _search_track_by_isrc(self, track: Track) -> Track | None:
        logger.debug("Search track by ISRC: %s", track.isrc)
        tidal_tracks = _retry_on_error(self._session.get_tracks_by_isrc, track.isrc)
        if tidal_tracks is not None:
            logger.debug("Found %d track(s) by ISRC", len(tidal_tracks))
            for t in tidal_tracks:
                found_track = _parse_track(t)
                if found_track is None:
                    continue
                if found_track == track:
                    logger.info("Found track: %s", found_track)
                    return found_track
        else:
            logger.debug("No track found by ISRC: %s", track.isrc)

        return None

    def _search_track_by_name(self, track: Track) -> Track | None:
        query = f"{track.name} " + " ".join(track.artists)
        logger.debug("Search track by query: %s", query)
        result = _retry_on_error(self._session.search, query, models=[TidalTrack])
        if result is None:
            logger.debug("No result for search query: %s", query)
            return None

        for t in result["tracks"]:
            found_track = _parse_track(t)
            if found_track is None:
                continue

            if found_track == track:
                logger.info("Found track: %s", found_track)
                return found_track

        return None

    def search_tracks(self, query: str, limit: int = 5) -> list[Track]:
        logger.info("Searching Tidal tracks for query: %s", query)

        result = _retry_on_error(
            self._session.search, query, models=[TidalTrack], limit=limit
        )
        if result is None:
            logger.debug("No result for search query: %s", query)
            return []

        tracks: list[Track] = []
        for tidal_track in result["tracks"]:
            found_track = _parse_track(tidal_track)
            if found_track is not None:
                tracks.append(found_track)

        return tracks

    def get_album_release_year(self, album: Album) -> int | None:
        if album.release_year is not None:
            return album.release_year
        if album.id is None:
            return None
        if album.id in self._album_release_years:
            return self._album_release_years[album.id]

        tidal_album = _retry_on_error(self._session.album, str(album.id))
        if tidal_album is None:
            logger.warning(
                "Could not fetch release year for album %s",
                album.name,
            )
            return None

        year = None
        if tidal_album.release_date:
            year = tidal_album.release_date.year
        self._album_release_years[album.id] = year
        return year

    def add_track(self, playlist: Playlist, track: Track) -> bool:
        if not isinstance(playlist.api_playlist, UserPlaylist):
            logger.error("Playlist is not a Tidal UserPlaylist")
            return False

        added = _retry_on_error(playlist.api_playlist.add_by_isrc, track.isrc)
        if added is None or not added:
            logger.error(
                "❌ Error adding track %s to playlist %s",
                track.full_name(),
                playlist.name,
            )
            return False

        playlist.tracks.append(track)
        return True

    def search_track(self, track: Track) -> Track | None:
        logger.info("Searching for track: %s", track.full_name())

        found_track = self._search_track_by_isrc(track)
        if found_track is not None:
            return found_track

        found_track = self._search_track_by_name(track)
        if found_track is not None:
            return found_track

        logger.warning("Track not found: %s", track.full_name())

        return None

    def get_playlists(self, filter: PlaylistFilter | None = None) -> list[Playlist]:
        logger.info("Fetching Tidal playlists")

        user = self._session.user

        if not isinstance(user, LoggedInUser):
            logger.error("User is not logged in")
            return []

        playlists: list[Playlist] = []

        tidal_playlists = _retry_on_error(user.playlists)
        if tidal_playlists is None:
            logger.error("Error fetching user playlists")
            return []

        for tidal_playlist in tidal_playlists:
            if not isinstance(tidal_playlist, UserPlaylist):
                continue

            if tidal_playlist.name is None:
                continue

            if filter is not None and not filter(tidal_playlist.name):
                continue

            logger.info("Fetching tracks from playlist: %s", tidal_playlist.name)

            playlist = Playlist(name=tidal_playlist.name, api_playlist=tidal_playlist)
            for tidal_track in _fetch_with_limit(
                tidal_playlist.tracks,
                message=f"Fetching tracks from playlist {tidal_playlist.name}",
            ):
                track = _parse_track(tidal_track)
                if track is not None:
                    playlist.tracks.append(track)

            playlists.append(playlist)

        return playlists
