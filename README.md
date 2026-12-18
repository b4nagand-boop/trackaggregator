> [!WARNING]
> This project is vibecoded. It may contain bugs, behave unexpectedly, or stop working when YouTube changes.

# trackaggregator

Downloads tracks from YouTube Music playlist and track URLs, organizes them into album folders, adds metadata and album art, and fetches lyrics from LRCLIB.

For each track, the downloader writes an AAC `.m4a` file with embedded title, artist, album, year, genre, and cover art. It also saves a 1024×1024 `cover.jpg` and an `.lrc` lyrics file beside the track.

## Requirements

- Python 3.10 or later
- [FFmpeg](https://ffmpeg.org/) (including `ffprobe`)
- [Deno 2.3 or later](https://docs.deno.com/runtime/getting_started/installation/)

## Setup

Create and activate a virtual environment, then install the Python dependencies:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Install Deno separately and ensure it is available on `PATH`. The `yt-dlp[default]` dependency includes yt-dlp's JavaScript challenge solver; Deno lets yt-dlp run it to retrieve YouTube audio formats.

Create a text file containing one YouTube Music playlist or track URL per line. Blank lines and lines beginning with `#` are ignored. Then pass the file's path to the script:

```sh
python3 main.py mycustomlist.txt
```

The file path is relative to the current working directory unless it is absolute. By default, downloads are saved beside the script. Use `--output-dir` to choose another destination:

```sh
python3 main.py mycustomlist.txt --output-dir ~/Music/trackaggregator
```

Album folders, audio, artwork, and lyrics are saved under the selected output directory. Existing audio and lyrics files are skipped on subsequent runs. Album artwork is taken from a matching YouTube Topic track when available, with Cover Art Archive used as the fallback.

The script shows track progress and a live download bar in interactive terminals. In non-interactive output, it prints concise download status instead.

Audio is loudness-normalized by default to a target of **−14 LUFS** integrated loudness and **−1 dBTP** maximum true peak. Normalization requires re-encoding the audio to AAC at 256 kbps. To disable normalization and preserve AAC streams when possible, use:

```sh
python3 main.py mycustomlist.txt --no-normalize
```

## Optional YouTube cookies

Cookies are not read from a browser unless you explicitly request it. If YouTube requires an authenticated session, choose one of these options:

```sh
# Read cookies from a browser supported by yt-dlp, such as firefox, chrome, or edge
python3 main.py mycustomlist.txt --cookies-from-browser firefox

# Read cookies from a Netscape-format cookies.txt file
python3 main.py mycustomlist.txt --cookies /path/to/cookies.txt
```

The options are mutually exclusive. Browser names and profile support depend on yt-dlp and the browser installed on your computer. Close the browser before running the command if yt-dlp cannot access its cookie database.

### Exporting cookies with Firefox for Android

Firefox for Android supports add-ons, though the available extensions and their interfaces can vary by Firefox version. To use cookies from your signed-in YouTube account:

1. In Firefox for Android, open **Menu → Add-ons** and install a reputable cookie-export extension from Mozilla Add-ons that can export cookies in **Netscape `cookies.txt` format**. Review its permissions; an extension that exports cookies can access sensitive account data.
2. Sign in to YouTube or YouTube Music in Firefox, then use the extension on the YouTube site to export cookies for YouTube (including relevant `youtube.com` domains) as a Netscape-format text file. Do not use a JSON export unless it can be converted to Netscape format.
3. Transfer the file securely to the computer where you run trackaggregator, then point `--cookies` to it.

Treat the exported file like a password: do not share it, commit it, or leave it in a public folder. Delete it when you no longer need it, and sign out of YouTube or revoke active sessions if the file may have been exposed. Cookie exports expire and may need to be recreated.
