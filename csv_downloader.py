import argparse
import csv
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import musicbrainzngs
import requests
import yt_dlp


SCRIPT_DIR = Path(__file__).resolve().parent
USER_AGENT = "trackaggregator/0.2 (https://github.com/)"
REQUEST_TIMEOUT = 30
DENO_PATH = Path(sys.executable).with_name("deno")
DENO_PATH = str(DENO_PATH) if DENO_PATH.is_file() else shutil.which("deno")
YDL_BASE_OPTIONS = {
    **({"js_runtimes": {"deno": {"path": DENO_PATH}}} if DENO_PATH else {}),
}
CSV_COLUMNS = ("title", "artist", "album", "url")
MUSICBRAINZ_CACHE = {}

musicbrainzngs.set_useragent("trackaggregator", "0.2", "https://github.com/")
http = requests.Session()
http.headers.update({"User-Agent": USER_AGENT})


def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "")).strip(" .")
    return value or "Unknown"


def normalized_text(value):
    return re.sub(r"[^\w]+", " ", str(value or "").casefold()).strip()


def read_tracks(csv_file):
    if not csv_file.is_file():
        raise FileNotFoundError(f"CSV file not found: {csv_file}")

    with csv_file.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            raise ValueError("CSV file is empty or has no header row")

        columns = {
            str(name or "").strip().casefold(): name
            for name in reader.fieldnames
        }
        missing = [name for name in CSV_COLUMNS if name not in columns]
        if missing:
            raise ValueError(
                "CSV is missing required column(s): " + ", ".join(missing)
            )

        tracks = []
        for line_number, row in enumerate(reader, start=2):
            track = {
                name: html.unescape(str(row.get(columns[name]) or "").strip())
                for name in CSV_COLUMNS
            }
            if not any(track.values()):
                continue
            if not all(track.values()):
                raise ValueError(
                    f"CSV row {line_number} must include title, artist, album, and URL"
                )
            if not track["url"].startswith(("http://", "https://")):
                raise ValueError(f"CSV row {line_number} has an invalid URL")
            tracks.append(track)
    return tracks


def get_cookie_options(args):
    if args.cookies_from_browser:
        return {"cookiesfrombrowser": (args.cookies_from_browser,)}
    if args.cookies:
        return {"cookiefile": str(args.cookies)}
    return {}


def warn_if_youtube_components_missing():
    missing = []
    if not DENO_PATH:
        missing.append("Deno 2.3+ runtime")
    try:
        import importlib.util
        if importlib.util.find_spec("yt_dlp_ejs") is None:
            missing.append("yt-dlp-ejs (install with: pip install -r requirements.txt)")
    except (ImportError, ValueError):
        missing.append("yt-dlp-ejs (install with: pip install -r requirements.txt)")
    if missing:
        print(
            "Warning: missing " + " and ".join(missing)
            + "; YouTube may reject downloads with HTTP 403.",
            file=sys.stderr,
        )


def find_musicbrainz_metadata(artist, title, album):
    cache_key = tuple(map(normalized_text, (artist, title, album)))
    if cache_key in MUSICBRAINZ_CACHE:
        return MUSICBRAINZ_CACHE[cache_key]

    result = {}
    try:
        recordings = musicbrainzngs.search_recordings(
            artist=artist,
            recording=title,
            release=album,
            limit=10,
        ).get("recording-list", [])
        for recording in recordings:
            if normalized_text(recording.get("title")) != normalized_text(title):
                continue
            credit = normalized_text(recording.get("artist-credit-phrase"))
            wanted_artist = normalized_text(artist)
            if not credit or (wanted_artist not in credit and credit not in wanted_artist):
                continue

            release = next(
                (
                    item for item in recording.get("release-list", [])
                    if normalized_text(item.get("title")) == normalized_text(album)
                ),
                None,
            )
            if not release or not release.get("id"):
                continue

            genres = recording.get("genre-list") or []
            if not genres:
                genres = release.get("genre-list") or []
            result = {
                "release_id": release["id"],
                "year": (release.get("date") or recording.get("first-release-date") or "")[:4],
                "genre": genres[0].get("name", "") if genres else "",
                "track_number": "",
                "disc_number": "",
            }

            release_detail = musicbrainzngs.get_release_by_id(
                release["id"], includes=["recordings", "genres"]
            )
            release_data = release_detail.get("release", {})
            if not result["year"]:
                result["year"] = (release_data.get("date") or "")[:4]
            if not result["genre"]:
                release_genres = release_data.get("genre-list") or []
                result["genre"] = release_genres[0].get("name", "") if release_genres else ""
            for medium_index, medium in enumerate(release_data.get("medium-list", []), start=1):
                for track in medium.get("track-list", []):
                    track_recording = track.get("recording") or {}
                    recording_id = track_recording.get("id")
                    same_recording = recording_id and recording_id == recording.get("id")
                    same_title = (
                        not recording_id
                        and normalized_text(
                            track_recording.get("title") or track.get("title")
                        )
                        == normalized_text(title)
                    )
                    if same_recording or same_title:
                        result["track_number"] = str(
                            track.get("position") or track.get("number") or ""
                        )
                        result["disc_number"] = str(
                            medium.get("position") or medium_index
                        )
                        break
                if result["track_number"]:
                    break
            break
    except (
        musicbrainzngs.WebServiceError,
        requests.RequestException,
        OSError,
        ValueError,
    ) as error:
        print(f"  MusicBrainz lookup failed: {error}", file=sys.stderr)

    MUSICBRAINZ_CACHE[cache_key] = result
    return result


def youtube_thumbnail(info):
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbnails = [
        item for item in info.get("thumbnails") or []
        if item.get("url")
    ]
    if not thumbnails:
        return None
    return max(
        thumbnails,
        key=lambda item: (
            item.get("preference") or 0,
            (item.get("width") or 0) * (item.get("height") or 0),
        ),
    )["url"]


def download_youtube_cover(cover_url, destination):
    if not cover_url:
        raise RuntimeError("YouTube did not provide album artwork for this track")
    response = http.get(cover_url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    with tempfile.TemporaryDirectory(dir=destination.parent) as temp_dir:
        source = Path(temp_dir) / "cover-source"
        converted = Path(temp_dir) / "cover.jpg"
        source.write_bytes(response.content)
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(source),
                "-vf", "scale=1024:1024:force_original_aspect_ratio=increase,crop=1024:1024",
                "-frames:v", "1", "-q:v", "2", str(converted),
            ],
            check=True,
        )
        converted.replace(destination)


def download_lyrics(artist, title, album, duration, destination):
    params = {"artist_name": artist, "track_name": title}
    if album:
        params["album_name"] = album
    if duration:
        params["duration"] = round(duration)

    response = http.get(
        "https://lrclib.net/api/get",
        params=params,
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code == 404:
        print(f"  No LRCLIB lyrics found for {artist} - {title}")
        return
    response.raise_for_status()
    result = response.json()
    lyrics = result.get("syncedLyrics") or result.get("plainLyrics")
    if not lyrics:
        print(f"  LRCLIB returned no lyrics for {artist} - {title}")
        return
    destination.write_text(
        f"[ti:{title}]\n[ar:{artist}]\n[al:{album}]\n{lyrics.strip()}\n",
        encoding="utf-8",
    )


def probe_audio_codec(source):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1", str(source),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def write_m4a(source, cover, destination, track, metadata, normalize_audio):
    codec = probe_audio_codec(source)
    if normalize_audio:
        audio_options = [
            "-c:a", "aac", "-b:a", "256k",
            "-af", "loudnorm=I=-14:TP=-1:LRA=11",
        ]
    else:
        audio_options = (
            ["-c:a", "copy"] if codec == "aac"
            else ["-c:a", "aac", "-b:a", "256k"]
        )

    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    if cover:
        command.extend(["-i", str(cover)])
    command.extend(["-map", "0:a:0"])
    if cover:
        command.extend(["-map", "1:v:0"])
    command.extend(audio_options)
    if cover:
        command.extend(["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"])

    tags = {
        "title": track["title"],
        "artist": track["artist"],
        "album": track["album"],
        "date": metadata.get("year"),
        "genre": metadata.get("genre"),
        "track": metadata.get("track_number"),
        "disc": metadata.get("disc_number"),
    }
    for key, value in tags.items():
        if value:
            command.extend(["-metadata", f"{key}={value}"])
    command.extend(["-movflags", "+faststart", str(destination)])
    subprocess.run(command, check=True)


def human_size(size):
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024


def human_duration(seconds):
    if seconds is None:
        return "--:--"
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def download_progress_hook(title):
    announced = False
    is_tty = sys.stderr.isatty()
    use_color = is_tty and "NO_COLOR" not in os.environ

    def report(status):
        nonlocal announced
        if status.get("status") == "downloading":
            downloaded = status.get("downloaded_bytes") or 0
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            if is_tty:
                announced = True
                columns = shutil.get_terminal_size((80, 20)).columns
                label_width = max(12, min(len(title), 30))
                bar_width = max(10, min(30, columns - label_width - 35))
                fraction = min(downloaded / total, 1) if total else 0
                filled = int(bar_width * fraction)
                bar = "━" * filled + "─" * (bar_width - filled)
                color = "\033[36m" if use_color else ""
                reset = "\033[0m" if use_color else ""
                percent = f"{fraction * 100:5.1f}%" if total else human_size(downloaded)
                speed = status.get("speed")
                speed_text = f"{human_size(speed)}/s" if speed else "--"
                sys.stderr.write(
                    f"\r{title[:label_width]:<{label_width}} "
                    f"{color}{bar}{reset} {percent}  {speed_text}  "
                    f"ETA {human_duration(status.get('eta'))}"
                )
                sys.stderr.flush()
            elif not announced:
                print(f"  Downloading: {title}", file=sys.stderr)
                announced = True
        elif status.get("status") == "finished" and is_tty:
            color = "\033[32m" if use_color else ""
            reset = "\033[0m" if use_color else ""
            sys.stderr.write(f"\r{color}━ Download complete: {title}{reset}\n")
            sys.stderr.flush()
        elif status.get("status") == "error" and is_tty:
            sys.stderr.write("\n")

    return report


def album_directory(track, directories_by_album, output_dir):
    identity = (normalized_text(track["artist"]), normalized_text(track["album"]))
    if identity in directories_by_album:
        return directories_by_album[identity]
    name = safe_name(track["album"])
    candidate = output_dir / name
    owner = next(
        (key for key, path in directories_by_album.items() if path == candidate),
        None,
    )
    if owner is not None and owner != identity:
        candidate = output_dir / f"{name} - {safe_name(track['artist'])}"
        suffix = 2
        while candidate in directories_by_album.values():
            candidate = output_dir / f"{name} - {safe_name(track['artist'])} ({suffix})"
            suffix += 1
    candidate.mkdir(parents=True, exist_ok=True)
    directories_by_album[identity] = candidate
    return candidate


def process_track(track, directories_by_album, output_dir, cookie_options, normalize_audio):
    with yt_dlp.YoutubeDL({
        **YDL_BASE_OPTIONS,
        **cookie_options,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }) as ydl:
        info = ydl.extract_info(track["url"], download=False)
    if not info:
        raise RuntimeError("Could not read YouTube track information")

    metadata = find_musicbrainz_metadata(track["artist"], track["title"], track["album"])
    directory = album_directory(track, directories_by_album, output_dir)
    cover = directory / "cover.jpg"
    if not cover.exists():
        download_youtube_cover(youtube_thumbnail(info), cover)

    filename = f"{safe_name(track['artist'])} - {safe_name(track['title'])}"
    audio_path = directory / f"{filename}.m4a"
    lyrics_path = directory / f"{filename}.lrc"

    if not audio_path.exists():
        with tempfile.TemporaryDirectory(dir=directory) as temp_dir:
            options = {
                **YDL_BASE_OPTIONS,
                **cookie_options,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bestaudio[acodec^=mp4a]/bestaudio",
                "outtmpl": str(Path(temp_dir) / "audio.%(ext)s"),
                "progress_hooks": [
                    download_progress_hook(f"{track['artist']} - {track['title']}")
                ],
            }
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.extract_info(track["url"], download=True)
            downloaded = [path for path in Path(temp_dir).iterdir() if path.is_file()]
            if len(downloaded) != 1:
                raise RuntimeError(
                    f"Expected one downloaded audio file, found {len(downloaded)}"
                )
            write_m4a(
                downloaded[0], cover, audio_path, track, metadata, normalize_audio
            )

    if not lyrics_path.exists():
        info_duration = info.get("duration")
        try:
            download_lyrics(
                track["artist"], track["title"], track["album"],
                info_duration, lyrics_path,
            )
        except requests.RequestException as error:
            print(f"  Could not fetch lyrics: {error}", file=sys.stderr)
    print(f"  Saved: {audio_path}")
    if not metadata.get("track_number"):
        print("  MusicBrainz track number was not found", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Download tracks from a CSV with Title, Artist, Album, and URL columns."
    )
    parser.add_argument("csv_file", type=Path, help="CSV file containing the track list")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=SCRIPT_DIR,
        metavar="DIRECTORY",
        help=f"directory for downloaded albums and artwork (default: {SCRIPT_DIR})",
    )
    cookies = parser.add_mutually_exclusive_group()
    cookies.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        help="read cookies from a browser supported by yt-dlp",
    )
    cookies.add_argument(
        "--cookies",
        type=Path,
        metavar="FILE",
        help="read cookies from a Netscape-format cookie file",
    )
    parser.add_argument(
        "--no-normalize",
        action="store_true",
        help="disable loudness normalization",
    )
    args = parser.parse_args(argv)
    try:
        tracks = read_tracks(args.csv_file)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    if args.cookies and not args.cookies.is_file():
        parser.error(f"Cookie file not found: {args.cookies}")

    output_dir = args.output_dir.expanduser().resolve()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        parser.error(f"Could not create output directory {output_dir}: {error}")
    cookie_options = get_cookie_options(args)
    warn_if_youtube_components_missing()
    if not tracks:
        print(f"No tracks found in {args.csv_file}")
        return

    directories_by_album = {}
    succeeded = 0
    failed = 0
    print(f"Output directory: {output_dir}")
    for index, track in enumerate(tracks, start=1):
        print(f"\n[{index}/{len(tracks)}] {track['artist']} - {track['title']}")
        try:
            process_track(
                track,
                directories_by_album,
                output_dir,
                cookie_options,
                normalize_audio=not args.no_normalize,
            )
            succeeded += 1
        except (
            yt_dlp.utils.DownloadError,
            requests.RequestException,
            RuntimeError,
            subprocess.CalledProcessError,
            OSError,
            ValueError,
        ) as error:
            print(f"  Failed: {error}", file=sys.stderr)
            failed += 1
        time.sleep(0.2)
    print(f"\nFinished: {succeeded} track(s) processed, {failed} failed.")


if __name__ == "__main__":
    main()
