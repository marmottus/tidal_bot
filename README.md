# Tidal Bot

## Import playlists from YAML files

```sh
python -m tidal_bot --import-playlist playlist.yaml
python -m tidal_bot --import-playlist playlist_a.yaml playlist_b.yaml
```

Parses the YAML files, searches each song on Tidal and adds it to every target
playlist it is not already in. Playlists are created if they do not exist,
optionally inside their given folder. Every song missing from at least one
playlist is interactively confirmed once (pick one of the candidates or skip)
and then added to all playlists it is missing from. When playlists were
updated, a summary is sent to Telegram (if `config/telegram.yaml` is
configured). Existing tracks are matched by artist and title. For titles,
punctuation is treated as whitespace, and case and accents are ignored.
Candidate proposals show the release year of the associated album when Tidal
provides it.
Ukrainian Cyrillic titles are transliterated for matching, and trailing
parenthesized or bracketed title variants are also accepted.

At the prompt, `s` remembers the ISRCs of all shown candidates for that YAML
file; `n` skips once. Remembered candidates will not be proposed again,
but new candidates can still appear. Remove an ISRC from
`.session/import/skipped-candidates.yaml` to allow it again. Files are
identified by their absolute paths.

Playlists are then ordered like the song lists. Several files can target the
same playlist: their songs are ordered following the order of the files on the
command line. Tracks that are not in any song list are left where they are.

YAML file format:

```yaml
playlists:
  - name: My Playlist
    folder: My Folder  # optional
    public: true
  - name: Another Playlist
    public: false
songs:
  - artist: Some Artist
    song: Some Song
  - artist: Anka
    song: Bile Lychko
    alphabet: ukrainian
```

Set `alphabet: ukrainian` on an entry when Tidal may display the song title
or artist name in Ukrainian. It enables Ukrainian search variants and matching
for that entry. Transliteration is approximate and may not recover every
spelling. The previous `cyrillic` value remains accepted as an alias.

