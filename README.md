> [!WARNING]
> This project is vibecoded. It may contain bugs, behave unexpectedly, or stop working when YouTube changes.

# trackaggregator

Downloads tracks from the YouTube Music playlists listed in `playlists.txt`, organizes them into album folders, adds metadata and album art, and fetches lyrics from LRCLIB.

For each track, the downloader writes an AAC `.m4a` file with embedded title, artist, album, year, genre, and cover art. It also saves a 1024×1024 `cover.jpg` and an `.lrc` lyrics file beside the track.

## Requirements

- Python 3.10 or later
- [FFmpeg](https://ffmpeg.org/) (including `ffprobe`)
- [Deno 2.3 or later](https://docs.deno.com/runtime/getting_started/installation/)
- Firefox, for yt-dlp's browser-cookie option

## Setup

Create and activate a virtual environment, then install the Python dependencies:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Install Deno separately and ensure it is available on `PATH`. The `yt-dlp[default]` dependency includes yt-dlp's JavaScript challenge solver; Deno lets yt-dlp run it to retrieve YouTube audio formats.

Add one YouTube Music playlist URL per line to `playlists.txt`, then run:

```sh
python downloader.py
```

Downloads are saved beside the script. Existing audio and lyrics files are skipped on subsequent runs.
