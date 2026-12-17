import argparse
import importlib.util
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
    for recording in results:
        releases = recording.get("release-list", [])
        if not releases:
            continue
        if album:
            release = next(
                (item for item in releases if item.get("title", "").casefold() == album.casefold()),
                releases[0],
            )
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


def get_cover_url(release_id, fallback_url):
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
    return fallback_url


def download_cover(cover_url, destination):
    if not cover_url:
        raise RuntimeError("No album artwork URL was found")
    response = http.get(cover_url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    with tempfile.TemporaryDirectory(dir=destination.parent) as temp_dir:
        source = Path(temp_dir) / "cover-source"
        source.write_bytes(response.content)
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(source),
                "-vf", "scale=1024:1024:force_original_aspect_ratio=increase,crop=1024:1024",
                "-frames:v", "1", "-q:v", "2", str(destination),
            ],
            check=True,
        )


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


def album_directory(album, artist, directories_by_album):
    identity = (artist.casefold(), album.casefold())
    if identity in directories_by_album:
        return directories_by_album[identity]

    name = safe_name(album)
    candidate = SCRIPT_DIR / name
    owner = next(
        (key for key, path in directories_by_album.items() if path == candidate),
        None,
    )
    if owner is not None and owner != identity:
        candidate = SCRIPT_DIR / f"{name} - {safe_name(artist)}"
        suffix = 2
        while candidate in directories_by_album.values():
            candidate = SCRIPT_DIR / f"{name} - {safe_name(artist)} ({suffix})"
            suffix += 1

    directories_by_album[identity] = candidate
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def process_track(url, directories_by_album, cookie_options, normalize_audio=True):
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
    artist = info.get("artist") or info.get("creator") or info.get("uploader") or ""
    if isinstance(artist, list):
        artist = ", ".join(artist)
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

    directory = album_directory(album, artist, directories_by_album)
    cover = directory / "cover.jpg"
    if not cover.exists():
        cover_url = get_cover_url(musicbrainz.get("release_id"), info.get("thumbnail"))
        try:
            download_cover(cover_url, cover)
        except (requests.RequestException, subprocess.CalledProcessError, RuntimeError) as error:
            print(f"  Could not save album artwork: {error}", file=sys.stderr)
            cover = None

    filename = f"{safe_name(artist)} - {safe_name(title)}"
    audio_path = directory / f"{filename}.m4a"
    lyrics_path = directory / f"{filename}.lrc"
    if not audio_path.exists():
        with tempfile.TemporaryDirectory(dir=directory) as temp_dir:
            download_options = {
                **YDL_BASE_OPTIONS,
                **cookie_options,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "format": "bestaudio[acodec^=mp4a]/bestaudio",
                "outtmpl": str(Path(temp_dir) / "audio.%(ext)s"),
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

    cookie_options = get_cookie_options(args)
    warn_if_youtube_components_missing()
    if not urls:
        print(f"No URLs found in {args.url_file}")
        return

    directories_by_album = {}
    for source_url in urls:
        print(f"URL: {source_url}")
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
        for index, entry in enumerate(entries, start=1):
            if not entry:
                continue
            url = track_url(entry)
            if not url:
                print(f"  Skipping entry {index}: no track URL", file=sys.stderr)
                continue
            print(f"[{index}/{len(entries)}] {entry.get('title') or url}")
            try:
                process_track(
                    url,
                    directories_by_album,
                    cookie_options,
                    normalize_audio=not args.no_normalize,
                )
            except (yt_dlp.utils.DownloadError, requests.RequestException, RuntimeError,
                    subprocess.CalledProcessError, OSError, ValueError) as error:
                print(f"  Failed: {error}", file=sys.stderr)
            time.sleep(0.2)


if __name__ == "__main__":
    main()
