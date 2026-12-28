import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from morphe_builder.cli import _release_is_complete
from morphe_builder.github import GitHubClient, GitHubError
from morphe_builder.models import ReleaseAsset, ReleaseInfo


def _http_error(status_code: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(f"{status_code} Error", response=response)


class GitHubTests(unittest.TestCase):
    def test_exact_asset_selection(self):
        release = ReleaseInfo(
            id=1,
            repo="owner/repo",
            tag="v1",
            name="v1",
            prerelease=False,
            draft=False,
            published_at=None,
            assets=(
                ReleaseAsset(1, "patches-1.mpp", "api", "browser", 10),
                ReleaseAsset(2, "source.zip", "api", "browser", 10),
            ),
        )
        selected = GitHubClient.select_asset(release, r"^patches-[^/]+\.mpp$")
        self.assertEqual(selected.name, "patches-1.mpp")

    def test_ambiguous_asset_selection_fails(self):
        release = ReleaseInfo(
            id=1,
            repo="owner/repo",
            tag="v1",
            name="v1",
            prerelease=False,
            draft=False,
            published_at=None,
            assets=(
                ReleaseAsset(1, "patches-1.mpp", "api", "browser", 10),
                ReleaseAsset(2, "patches-2.mpp", "api", "browser", 10),
            ),
        )
        with self.assertRaises(GitHubError):
            GitHubClient.select_asset(release, r"^patches-[^/]+\.mpp$")

    def test_watcher_requires_completion_assets(self):
        incomplete = ReleaseInfo(
            1, "o/r", "tag", "tag", False, False, None, (ReleaseAsset(1, "app.apk", "api", "browser", 1),)
        )
        complete = ReleaseInfo(
            1,
            "o/r",
            "tag",
            "tag",
            False,
            False,
            None,
            (
                ReleaseAsset(1, "app.apk", "api", "browser", 1),
                ReleaseAsset(2, "build-manifest.json", "api", "browser", 1),
                ReleaseAsset(3, "SHA256SUMS", "api", "browser", 1),
            ),
        )
        self.assertFalse(_release_is_complete(incomplete))
        self.assertTrue(_release_is_complete(complete))

    def test_prune_build_releases_keeps_sources_separate(self):
        current = ReleaseInfo(10, "o/r", "build-morphe-new", "new", False, False, "2026-08-09", ())
        old_stable = ReleaseInfo(9, "o/r", "build-morphe-old", "old", False, False, "2026-08-08", ())
        old_dev = ReleaseInfo(8, "o/r", "build-morphe-dev-old", "dev", False, False, "2026-08-08", ())
        piko = ReleaseInfo(7, "o/r", "build-piko-old", "piko", False, False, "2026-08-08", ())
        client = GitHubClient.__new__(GitHubClient)
        with (
            patch.object(client, "list_releases", return_value=[current, old_stable, old_dev, piko]),
            patch.object(client, "delete_release") as delete_release,
            patch.object(client, "delete_tag") as delete_tag,
        ):
            deleted = client.prune_build_releases("morphe", current, ["morphe", "morphe-dev", "piko"])
        self.assertEqual(deleted, [old_stable])
        delete_release.assert_called_once_with(old_stable)
        delete_tag.assert_called_once_with(old_stable.repo, old_stable.tag)

    def test_publish_resumes_an_incomplete_release(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = []
            for name in ("app.apk", "build-manifest.json", "SHA256SUMS"):
                path = root / name
                path.write_bytes(name.encode())
                files.append(path)
            incomplete = ReleaseInfo(
                1,
                "o/r",
                "tag",
                "tag",
                False,
                False,
                None,
                (ReleaseAsset(1, "build-manifest.json", "api", "browser", 1, "sha256:unused"),),
            )
            complete = ReleaseInfo(
                1,
                "o/r",
                "tag",
                "tag",
                False,
                False,
                None,
                tuple(
                    ReleaseAsset(index, path.name, "api", "browser", path.stat().st_size, "sha256:unused")
                    for index, path in enumerate(files, 1)
                ),
            )
            client = GitHubClient.__new__(GitHubClient)
            client.repository = "o/r"
            with (
                patch.object(client, "get_release_by_tag", side_effect=[incomplete, complete]),
                patch.object(client, "_asset_matches", return_value=True),
                patch.object(client, "upload_asset") as upload,
            ):
                published = client.publish_release("tag", "name", "body", files)
            self.assertEqual(published, complete)
            self.assertEqual({call.args[1].name for call in upload.call_args_list}, {"app.apk", "SHA256SUMS"})

    def test_create_release_recovers_when_500_actually_created_release(self):
        created = ReleaseInfo(42, "o/r", "tag", "name", False, False, "2026-12-10T17:11:23Z", ())
        client = GitHubClient.__new__(GitHubClient)
        client.repository = "o/r"
        client.http = MagicMock()
        client.http.request_json.side_effect = _http_error(500)
        with (
            patch.object(client, "get_release_by_tag", return_value=created) as lookup,
            patch("morphe_builder.github.time.sleep") as sleep,
        ):
            release = client.create_release("tag", "name", "body")
        self.assertEqual(release, created)
        client.http.request_json.assert_called_once()
        lookup.assert_called_once_with("tag", repo="o/r")
        sleep.assert_not_called()

    def test_create_release_retries_transient_500_before_succeeding(self):
        client = GitHubClient.__new__(GitHubClient)
        client.repository = "o/r"
        client.http = MagicMock()
        client.http.request_json.side_effect = [
            _http_error(500),
            {
                "id": 99,
                "tag_name": "tag",
                "name": "name",
                "prerelease": False,
                "draft": False,
                "published_at": "2026-12-10T17:11:23Z",
                "assets": [],
            },
        ]
        with (
            patch.object(client, "get_release_by_tag", return_value=None) as lookup,
            patch("morphe_builder.github.time.sleep") as sleep,
        ):
            release = client.create_release("tag", "name", "body")
        self.assertEqual(release.id, 99)
        self.assertEqual(client.http.request_json.call_count, 2)
        lookup.assert_called_once_with("tag", repo="o/r")
        sleep.assert_called_once_with(2)

    def test_create_release_raises_422_without_retrying_when_release_missing(self):
        client = GitHubClient.__new__(GitHubClient)
        client.repository = "o/r"
        client.http = MagicMock()
        client.http.request_json.side_effect = _http_error(422)
        with (
            patch.object(client, "get_release_by_tag", return_value=None),
            patch("morphe_builder.github.time.sleep") as sleep,
            self.assertRaises(requests.HTTPError),
        ):
            client.create_release("tag", "name", "body")
        client.http.request_json.assert_called_once()
        sleep.assert_not_called()

    def test_delete_release_treats_404_on_retry_as_deleted(self):
        release = ReleaseInfo(10, "o/r", "tag", "name", False, False, None, ())
        client = GitHubClient.__new__(GitHubClient)
        client.http = MagicMock()
        client.http.request_json.side_effect = [_http_error(500), _http_error(404)]
        with patch("morphe_builder.github.time.sleep") as sleep:
            client.delete_release(release)
        self.assertEqual(client.http.request_json.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_upload_asset_recovers_when_retry_sees_422_and_matching_asset(self):
        with tempfile.TemporaryDirectory() as temp:
            asset_path = Path(temp) / "app.apk"
            asset_path.write_bytes(b"apk-bytes")
            release = ReleaseInfo(10, "o/r", "tag", "name", False, False, None, ())
            refreshed = ReleaseInfo(
                10,
                "o/r",
                "tag",
                "name",
                False,
                False,
                None,
                (ReleaseAsset(1, "app.apk", "api", "browser", 9, "sha256:unused"),),
            )
            client = GitHubClient.__new__(GitHubClient)
            client.repository = "o/r"
            client.http = SimpleNamespace(
                _headers=lambda **_kwargs: {},
                session=MagicMock(),
            )
            client.http.session.post.side_effect = [_http_error(500), _http_error(422)]
            with (
                patch.object(client, "get_release_by_tag", return_value=refreshed),
                patch.object(client, "_asset_matches", return_value=True),
                patch("morphe_builder.github.time.sleep") as sleep,
            ):
                client.upload_asset(release, asset_path)
            self.assertEqual(client.http.session.post.call_count, 2)
            sleep.assert_called_once_with(2)


if __name__ == "__main__":
    unittest.main()
