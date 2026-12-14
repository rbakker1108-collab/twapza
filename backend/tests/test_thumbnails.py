"""Clip thumbnails: never "nothing was written" (production error, a clip at the end of a video)."""

import subprocess

import pytest

from tests.conftest import make_test_video, requires_ffmpeg, upload_file
from twapza.media import ffmpeg
from twapza.storage import get_storage


def video_with_longer_sound(path, *, picture: float = 4, sound: float = 6):
    """Like many phone recordings: the picture stops before the sound does."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc=duration={picture}:size=320x240:rate=25",
         "-f", "lavfi", "-i", f"sine=duration={sound}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )
    return path


@requires_ffmpeg
def test_a_frame_past_the_end_of_the_picture_uses_the_last_frame(tmp_path):
    src = video_with_longer_sound(tmp_path / "v.mp4")
    assert 3.5 < ffmpeg.video_duration(src) < 4.5
    dst = tmp_path / "thumb.jpg"
    ffmpeg.extract_frame(src, dst, 5.0)  # ffmpeg alone would exit 0 and write nothing here
    assert dst.stat().st_size > 0


@requires_ffmpeg
def test_no_picture_at_all_is_a_readable_error(tmp_path):
    src = tmp_path / "audio.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=2",
                    "-c:a", "aac", str(src)], check=True)
    with pytest.raises(ffmpeg.MediaError, match="no picture"):
        ffmpeg.extract_frame(src, tmp_path / "t.jpg", 1.0)


def test_two_writes_of_the_same_key_at_once_both_succeed():
    """They used to share one temp file, and one deleted the other's half-written file."""
    storage = get_storage()
    with storage.write_path("projects/p/thumbs/c/1000.jpg") as first:
        first.write_bytes(b"first")
        with storage.write_path("projects/p/thumbs/c/1000.jpg") as second:
            assert second != first
            second.write_bytes(b"second")
    with storage.open("projects/p/thumbs/c/1000.jpg") as f:
        assert f.read() == b"first"  # the last one to finish wins; neither failed


@requires_ffmpeg
def test_a_thumbnail_that_cant_be_made_is_a_404_not_a_server_error(client, tmp_path, monkeypatch):
    result = upload_file(client, make_test_video(tmp_path / "talk.mp4", seconds=20))
    pid = result["project"]["id"]
    assert client.post(f"/api/projects/{pid}/simple-clips", json={"target_seconds": 15}).status_code == 202
    clip = client.get(f"/api/projects/{pid}/clips").json()[0]

    def no_picture(*args, **kwargs):
        raise ffmpeg.MediaError("This video has no picture to make a thumbnail from.")

    monkeypatch.setattr(ffmpeg, "extract_frame", no_picture)
    # A trim needs a new thumbnail; it still succeeds, and the thumbnail is simply missing.
    r = client.patch(f"/api/clips/{clip['id']}", json={"start": clip["start"] + 1, "end": clip["end"]})
    assert r.status_code == 200
    assert client.get(f"/api/clips/{clip['id']}/thumbnail").status_code == 404
