"""Slow work must not hold a pooled database connection.

A session keeps its connection from its first query until it's closed. Routes that went on to do
slow work (receive a 16 MB upload chunk, run ffmpeg for a thumbnail, wait for Claude) held it the
whole time; a few busy requests used up the pool and every other request failed with
"QueuePool limit of size 5 overflow 10 reached". ``db.session.release`` gives it back first.
"""

import json

import pytest

from tests.conftest import make_test_video, requires_ffmpeg, upload_file
from twapza.db.session import get_engine


def checked_out() -> int:
    return get_engine().pool.checkedout()


@pytest.fixture
def clip(client, tmp_path):
    result = upload_file(client, make_test_video(tmp_path / "talk.mp4", seconds=20))
    pid = result["project"]["id"]
    assert client.post(f"/api/projects/{pid}/simple-clips", json={"target_seconds": 15}).status_code == 202
    return client.get(f"/api/projects/{pid}/clips").json()[0]


@requires_ffmpeg
def test_claude_calls_hold_no_connection(client, app, clip):
    from twapza.api.routes.clips import get_describer, get_translator

    seen = {}

    class Describer:
        def write(self, prompt):
            seen["describe"] = checked_out()
            return json.dumps({"description": "A hook.", "hashtags": ["a"], "titles": ["T"]})

    class Translator:
        def translate(self, lines, language):
            seen["translate"] = checked_out()
            return [f"[{language}] {line}" for line in lines]

    app.dependency_overrides[get_describer] = lambda: Describer()
    app.dependency_overrides[get_translator] = lambda: Translator()

    r = client.post(f"/api/clips/{clip['id']}/description")
    assert r.status_code == 200 and "A hook." in r.json()["text"]  # saved after the call
    assert client.post(f"/api/clips/{clip['id']}/translation", json={"language": "nl"}).status_code == 200
    assert seen == {"describe": 0, "translate": 0}


@requires_ffmpeg
def test_thumbnails_and_trims_render_without_a_connection(client, clip, monkeypatch):
    import twapza.api.routes.clips as routes

    seen = []
    original = routes._render_thumbnail

    def render(*args):
        seen.append(checked_out())
        return original(*args)

    monkeypatch.setattr(routes, "_render_thumbnail", render)
    # A new start time needs a new thumbnail (they are stored per start time).
    r = client.patch(f"/api/clips/{clip['id']}", json={"start": clip["start"] + 1, "end": clip["end"]})
    assert r.status_code == 200 and r.json()["start"] == round(clip["start"] + 1, 3)
    assert client.get(f"/api/clips/{clip['id']}/thumbnail").status_code == 200
    assert seen and all(n == 0 for n in seen)


@requires_ffmpeg
def test_upload_chunks_are_received_without_a_connection(client, tmp_path, monkeypatch):
    from twapza.storage import get_storage

    storage = get_storage()
    seen = []
    original = type(storage).write_part

    def write_part(self, *args):
        seen.append(checked_out())
        return original(self, *args)

    monkeypatch.setattr(type(storage), "write_part", write_part)
    upload_file(client, make_test_video(tmp_path / "v.mp4", seconds=2))
    assert seen and all(n == 0 for n in seen)
