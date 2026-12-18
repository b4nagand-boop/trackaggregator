import argparse
import importlib.util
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

musicbrainzngs.set_useragent("trackaggregator", "0.2", "https://github.com/")
http = requests.Session()
http.headers.update({"User-Agent": USER_AGENT})


def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "")).strip(" .")
    return value or "Unknown"


def get_urls(url_file):
    if not url_file.is_file():
        raise FileNotFoundError(f"URL list not found: {url_file}")
    return [
        line.strip()
        for line in url_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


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
    if importlib.util.find_spec("yt_dlp_ejs") is None:
        missing.append("yt-dlp-ejs (install with: pip install -r requirements.txt)")
    if missing:
        print(
            "Warning: missing " + " and ".join(missing)
            + "; YouTube may reject downloads with HTTP 403.",
            file=sys.stderr,
        )


def track_url(entry):
    url = entry.get("webpage_url") or entry.get("url")
    if url and url.startswith(("http://", "https://")):
        return url
    track_id = entry.get("id") or url
    if track_id:
        return f"https://www.youtube.com/watch?v={track_id}"
    return None


def find_musicbrainz_metadata(artist, title, album):
    query = {"artist": artist, "recording": title, "limit": 5}
    if album:
        query["release"] = album

    results = musicbrainzngs.search_recordings(**query).get("recording-list", [])
    wanted_title = normalized_text(title)
    wanted_artist = normalized_text(artist)
    for recording in results:
        if normalized_text(recording.get("title")) != wanted_title:
            continue
        credit = normalized_text(recording.get("artist-credit-phrase"))
        if wanted_artist and (
            not credit or (wanted_artist not in credit and credit not in wanted_artist)
        ):
            continue

        releases = recording.get("release-list", [])
        if not releases:
            continue
        if album:
            release = next(
                (item for item in releases
                 if normalized_text(item.get("title")) == normalized_text(album)),
                None,
            )
            if not release:
                continue
        else:
            release = releases[0]
        date = release.get("date") or recording.get("first-release-date", "")
        genres = recording.get("genre-list") or release.get("genre-list") or []
        return {
            "release_id": release.get("id"),
            "artist": recording.get("artist-credit-phrase"),
            "album": release.get("title"),
            "year": date[:4] if date else "",
            "genre": genres[0].get("name", "") if genres else "",
        }
    return {}


def get_cover_url(release_id):
    if release_id:
        try:
            response = http.get(
                f"https://coverartarchive.org/release/{release_id}",
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            images = response.json().get("images", [])
            image = next((item for item in images if item.get("front")), None)
            if image:
                return image.get("image")
            if images:
                return images[0].get("image")
        except (requests.RequestException, ValueError) as error:
            print(f"  Artwork archive lookup failed: {error}", file=sys.stderr)
    return None


def normalized_text(value):
    return re.sub(r"[^\w]+", " ", str(value or "").casefold()).strip()


def topic_channel_artist(info):
    for channel in (info.get("channel"), info.get("uploader")):
        if isinstance(channel, str) and channel.casefold().endswith(" - topic"):
            return normalized_text(channel[:-8])
    return None


def artist_names(value):
    values = value if isinstance(value, (list, tuple)) else [value]
    names = []
    for item in values:
        if isinstance(item, dict):
            item = item.get("name") or item.get("artist") or ""
        for name in re.split(
            r"\s+(?:feat(?:uring)?\.?|with)\s+|,\s*| & | x ",
            str(item or ""),
            flags=re.IGNORECASE,
        ):
            name = re.sub(r"\s+-\s+Topic$", "", name, flags=re.IGNORECASE)
            if normalized_text(name):
                names.append(normalized_text(name))
    return names


def clean_artist(value):
    if isinstance(value, list):
        value = ", ".join(str(item) for item in value)
    return re.sub(r"\s+-\s+Topic$", "", str(value or ""), flags=re.IGNORECASE).strip()


def title_matches(candidate, requested, artists):
    candidate_text = normalized_text(candidate)
    requested_text = normalized_text(requested)
    if not candidate_text or not requested_text:
        return False
    if candidate_text == requested_text:
        return True

    candidate_parts = re.split(r"\s+[-–—]\s+", str(candidate or ""))
    expected_artists = set(artist_names(artists))
    if len(candidate_parts) > 1 and any(
        normalized_text(part) == requested_text
        and any(
            normalized_text(other) in expected_artists
            for index, other in enumerate(candidate_parts)
            if index != part_index
        )
        for part_index, part in enumerate(candidate_parts)
    ):
        return True

    suffixes = (
        " official audio",
        " official video",
        " lyrics",
        " audio",
        " video",
        " provided to youtube by",
        " visualizer",
    )
    return any(
        candidate_text.startswith(requested_text + suffix)
        for suffix in suffixes
    )


def is_topic_release_track(info, artist, title, album):
    channel_artist = topic_channel_artist(info)
    if not channel_artist:
        return False

    track_title = info.get("track") or info.get("title")
    info_artists = artist_names(
        info.get("artists") or info.get("artist") or info.get("creator")
    )
    title_artists = [*artist_names(artist), *info_artists, channel_artist]
    if not title_matches(track_title, title, title_artists):
        return False

    expected_artists = artist_names(artist)
    if not expected_artists and info_artists:
        expected_artists = info_artists
    if channel_artist not in expected_artists and channel_artist not in info_artists:
        return False

    release_album = normalized_text(info.get("album"))
    requested_album = normalized_text(album)
    if requested_album == "unknown album":
        requested_album = ""
    return not release_album or not requested_album or release_album == requested_album


def cover_thumbnail(info):
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbnails = info.get("thumbnails") or []
    usable = [thumbnail for thumbnail in thumbnails if thumbnail.get("url")]
    if not usable:
        return None
    best = max(
        usable,
        key=lambda thumbnail: (
            thumbnail.get("preference") or 0,
            (thumbnail.get("width") or 0) * (thumbnail.get("height") or 0),
        ),
    )
    return best["url"]


def get_topic_release_cover_url(info, artist, title, album, cookie_options):
    if is_topic_release_track(info, artist, title, album):
        thumbnail = cover_thumbnail(info)
        if thumbnail:
            return thumbnail

    search_terms = " ".join(
        f'"{part}"'
        for part in (title, artist, album)
        if part and normalized_text(part) != "unknown album"
    )
    try:
        with yt_dlp.YoutubeDL({
            **YDL_BASE_OPTIONS,
            **cookie_options,
            "quiet": True,
            "no_warnings": True,
        }) as ydl:
            results = ydl.extract_info(f"ytsearch20:{search_terms}", download=False)
    except yt_dlp.utils.DownloadError as error:
        print(f"  YouTube Topic release lookup failed: {error}", file=sys.stderr)
        return None

    for result in (results or {}).get("entries") or []:
        if result and is_topic_release_track(result, artist, title, album):
            thumbnail = cover_thumbnail(result)
            if thumbnail:
                return thumbnail
    return None


def download_cover(cover_url, destination):
    if not cover_url:
        raise RuntimeError("No album artwork URL was found")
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


def replace_embedded_cover(audio_path, cover_path):
    with tempfile.TemporaryDirectory(dir=audio_path.parent) as temp_dir:
        updated_audio = Path(temp_dir) / audio_path.name
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(audio_path),
                "-i", str(cover_path),
                "-map", "0:a:0",
                "-map", "1:v:0",
                "-map_metadata", "0",
                "-c:a", "copy",
                "-c:v", "mjpeg",
                "-disposition:v:0", "attached_pic",
                "-movflags", "+faststart",
                str(updated_audio),
            ],
            check=True,
        )
        updated_audio.replace(audio_path)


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
            "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1",
            str(source),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def write_m4a(
    source, cover, destination, title, artist, album, year, genre, normalize_audio=True
):
    codec = probe_audio_codec(source)
    if normalize_audio:
        audio_codec_options = [
            "-c:a", "aac", "-b:a", "256k",
            "-af", "loudnorm=I=-14:TP=-1:LRA=11",
        ]
    else:
        audio_codec_options = (
            ["-c:a", "copy"] if codec == "aac" else ["-c:a", "aac", "-b:a", "256k"]
        )
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
    ]
    if cover:
        command.extend(["-i", str(cover)])
    command.extend([
        "-map", "0:a:0",
    ])
    if cover:
        command.extend(["-map", "1:v:0"])
    command.extend([
        *audio_codec_options,
    ])
    if cover:
        command.extend(["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"])
    for key, value in (
        ("title", title),
        ("artist", artist),
        ("album", album),
        ("date", year),
        ("genre", genre),
    ):
        if value:
            command.extend(["-metadata", f"{key}={value}"])
    command.extend(["-movflags", "+faststart", str(destination)])
    subprocess.run(command, check=True)


def album_directory(album, artist, directories_by_album, output_dir):
    identity = (artist.casefold(), album.casefold())
    if identity in directories_by_album:
        return directories_by_album[identity]

    name = safe_name(album)
    candidate = output_dir / name
    owner = next(
        (key for key, path in directories_by_album.items() if path == candidate),
        None,
    )
    if owner is not None and owner != identity:
        candidate = output_dir / f"{name} - {safe_name(artist)}"
        suffix = 2
        while candidate in directories_by_album.values():
            candidate = output_dir / f"{name} - {safe_name(artist)} ({suffix})"
            suffix += 1

    directories_by_album[identity] = candidate
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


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
        state = status.get("status")
        if state == "downloading":
            downloaded = status.get("downloaded_bytes") or 0
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            speed = status.get("speed")
            eta = status.get("eta")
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
                speed_text = f"{human_size(speed)}/s" if speed else "--"
                sys.stderr.write(
                    f"\r{title[:label_width]:<{label_width}} "
                    f"{color}{bar}{reset} {percent}  {speed_text}  ETA {human_duration(eta)}"
                )
                sys.stderr.flush()
            elif not announced:
                print(f"  Downloading: {title}", file=sys.stderr)
                announced = True
        elif state == "finished" and is_tty:
            color = "\033[32m" if use_color else ""
            reset = "\033[0m" if use_color else ""
            sys.stderr.write(f"\r{color}━ Download complete: {title}{reset}\n")
            sys.stderr.flush()
        elif state == "error" and is_tty:
            sys.stderr.write("\n")

    return report


def process_track(
    url, directories_by_album, cookie_options, covers_checked, output_dir,
    normalize_audio=True,
):
    with yt_dlp.YoutubeDL({
        **YDL_BASE_OPTIONS,
        **cookie_options,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("Could not read track information")

    title = info.get("track") or info.get("title") or "Unknown title"
    artist = clean_artist(
        info.get("artist") or info.get("creator") or info.get("uploader")
    )
    album = info.get("album") or info.get("series") or ""
    genre = info.get("genre") or ""
    if isinstance(genre, list):
        genre = ", ".join(genre)
    year = str(info.get("release_year") or info.get("release_date") or "")[:4]
    duration = info.get("duration")

    try:
        musicbrainz = find_musicbrainz_metadata(artist, title, album)
    except (musicbrainzngs.WebServiceError, requests.RequestException, OSError) as error:
        print(f"  MusicBrainz lookup failed: {error}", file=sys.stderr)
        musicbrainz = {}
    artist = artist or musicbrainz.get("artist") or "Unknown artist"
    album = album or musicbrainz.get("album") or "Unknown album"
    year = year or musicbrainz.get("year") or "Unknown"
    genre = genre or musicbrainz.get("genre") or "Unknown"

    directory = album_directory(album, artist, directories_by_album, output_dir)
    cover = directory / "cover.jpg"
    if directory not in covers_checked:
        topic_cover_url = get_topic_release_cover_url(
            info, artist, title, album, cookie_options
        )
        cover_saved = False
        if topic_cover_url:
            try:
                download_cover(topic_cover_url, cover)
                cover_saved = True
            except (requests.RequestException, subprocess.CalledProcessError, RuntimeError) as error:
                print(f"  Could not save YouTube Topic artwork: {error}", file=sys.stderr)

        if not cover_saved:
            archive_cover_url = get_cover_url(musicbrainz.get("release_id"))
            if archive_cover_url:
                try:
                    download_cover(archive_cover_url, cover)
                    cover_saved = True
                except (requests.RequestException, subprocess.CalledProcessError, RuntimeError) as error:
                    print(f"  Could not save Cover Art Archive artwork: {error}", file=sys.stderr)

        if not cover_saved and not cover.exists():
            print("  No YouTube Topic or Cover Art Archive artwork found", file=sys.stderr)
        if cover_saved:
            covers_checked.add(directory)
    cover = cover if cover.exists() else None

    filename = f"{safe_name(artist)} - {safe_name(title)}"
    audio_path = directory / f"{filename}.m4a"
    lyrics_path = directory / f"{filename}.lrc"
    if audio_path.exists():
        if cover and directory in covers_checked:
            replace_embedded_cover(audio_path, cover)
    else:
        with tempfile.TemporaryDirectory(dir=directory) as temp_dir:
            download_options = {
                **YDL_BASE_OPTIONS,
                **cookie_options,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bestaudio[acodec^=mp4a]/bestaudio",
                "outtmpl": str(Path(temp_dir) / "audio.%(ext)s"),
                "progress_hooks": [download_progress_hook(f"{artist} - {title}")],
            }
            with yt_dlp.YoutubeDL(download_options) as ydl:
                ydl.extract_info(url, download=True)
            downloaded = [path for path in Path(temp_dir).iterdir() if path.is_file()]
            if len(downloaded) != 1:
                raise RuntimeError(f"Expected one downloaded audio file, found {len(downloaded)}")
            write_m4a(
                downloaded[0], cover, audio_path, title, artist, album, year, genre,
                normalize_audio=normalize_audio,
            )

    if not lyrics_path.exists():
        download_lyrics(artist, title, album, duration, lyrics_path)
    print(f"  Saved: {audio_path}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Download tracks from YouTube Music playlist or track URLs."
    )
    parser.add_argument("url_file", type=Path, help="text file containing one URL per line")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=SCRIPT_DIR,
        metavar="DIRECTORY",
        help=f"directory for downloaded albums and artwork (default: {SCRIPT_DIR})",
    )
    cookie_source = parser.add_mutually_exclusive_group()
    cookie_source.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        help="read cookies from a browser supported by yt-dlp (for example, firefox or chrome)",
    )
    cookie_source.add_argument(
        "--cookies",
        type=Path,
        metavar="FILE",
        help="read cookies from a Netscape-format cookie file",
    )
    parser.add_argument(
        "--no-normalize",
        action="store_true",
        help="disable loudness normalization (enabled by default)",
    )
    args = parser.parse_args(argv)
    try:
        urls = get_urls(args.url_file)
    except OSError as error:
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
    if not urls:
        print(f"No URLs found in {args.url_file}")
        return

    directories_by_album = {}
    covers_checked = set()
    processed_count = 0
    failed_count = 0
    print(f"Output directory: {output_dir}")
    for source_index, source_url in enumerate(urls, start=1):
        print(f"\n[{source_index}/{len(urls)}] Reading URL: {source_url}")
        try:
            with yt_dlp.YoutubeDL({
                **YDL_BASE_OPTIONS,
                **cookie_options,
                "quiet": True,
                "no_warnings": True,
                "extract_flat": "in_playlist",
                "skip_download": True,
            }) as ydl:
                result = ydl.extract_info(source_url, download=False)
        except yt_dlp.utils.DownloadError as error:
            print(f"  Could not read URL: {error}", file=sys.stderr)
            continue

        entries = list(result.get("entries") or []) if result else []
        if not entries and result and track_url(result):
            entries = [result]
        if not entries:
            print("  No tracks found", file=sys.stderr)
            continue
        valid_entries = [entry for entry in entries if entry and track_url(entry)]
        if not valid_entries:
            print("  No tracks with usable URLs found", file=sys.stderr)
            continue
        print(f"  Found {len(valid_entries)} track(s)")
        for index, entry in enumerate(valid_entries, start=1):
            url = track_url(entry)
            print(f"\n  Track {index}/{len(valid_entries)}: {entry.get('title') or url}")
            try:
                process_track(
                    url,
                    directories_by_album,
                    cookie_options,
                    covers_checked,
                    output_dir,
                    normalize_audio=not args.no_normalize,
                )
                processed_count += 1
            except (yt_dlp.utils.DownloadError, requests.RequestException, RuntimeError,
                    subprocess.CalledProcessError, OSError, ValueError) as error:
                print(f"  Failed: {error}", file=sys.stderr)
                failed_count += 1
            time.sleep(0.2)
    print(f"\nFinished: {processed_count} track(s) processed, {failed_count} failed.")


if __name__ == "__main__":
    main()
