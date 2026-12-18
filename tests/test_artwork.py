import unittest
from unittest.mock import patch

from main import get_topic_release_cover_url, is_topic_release_track, title_matches


class ArtworkMatchingTests(unittest.TestCase):
    def test_unknown_album_does_not_block_topic_release_match(self):
        info = {
            "channel": "Example Artist - Topic",
            "track": "Example Song",
            "artist": "Example Artist",
            "album": "Example Album",
        }

        self.assertTrue(
            is_topic_release_track(
                info, "Example Artist", "Example Song", "Unknown album"
            )
        )

    def test_unknown_album_is_omitted_from_topic_search(self):
        source = {"title": "Unrelated upload"}
        topic_result = {
            "channel": "Example Artist - Topic",
            "track": "Example Song",
            "artist": "Example Artist",
            "album": "Example Album",
            "thumbnail": "https://example.test/cover.jpg",
        }
        ydl = unittest.mock.MagicMock()
        ydl.__enter__.return_value.extract_info.return_value = {
            "entries": [topic_result]
        }

        with patch("main.yt_dlp.YoutubeDL", return_value=ydl):
            cover_url = get_topic_release_cover_url(
                source, "Example Artist", "Example Song", "Unknown album", {}
            )

        self.assertEqual(cover_url, "https://example.test/cover.jpg")
        query = ydl.__enter__.return_value.extract_info.call_args.args[0]
        self.assertNotIn("Unknown album", query)

    def test_known_album_still_rejects_a_different_release(self):
        info = {
            "channel": "Example Artist - Topic",
            "track": "Example Song",
            "artist": "Example Artist",
            "album": "Live Album",
        }

        self.assertFalse(
            is_topic_release_track(
                info, "Example Artist", "Example Song", "Studio Album"
            )
        )

    def test_artist_prefixed_title_matches(self):
        self.assertTrue(
            title_matches("Example Artist - Example Song", "Example Song", ["Example Artist"])
        )

    def test_live_version_is_not_mistaken_for_studio_track(self):
        self.assertFalse(
            title_matches("Example Song - Live", "Example Song", ["Example Artist"])
        )


if __name__ == "__main__":
    unittest.main()
