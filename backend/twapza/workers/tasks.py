"""RQ task entrypoints. Each takes plain string IDs so it is trivially serialisable."""

import dataclasses
import json
import logging
import re
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path

from sqlmodel import Session, delete, select

from twapza import queue as jobqueue
from twapza.accounts import usage
from twapza import transcription
from twapza.captions.ass import TextBox, build_ass
from twapza.captions.style import FONTS_DIR
from twapza.clipping.highlights import ask_for_candidates, build_highlights
from twapza.clipping.llm import ClaudeHighlighter, HighlightFinder, chunk_transcript
from twapza.clipping.signals import detect_scene_cuts, energy_from_wav, loudness_between
from twapza.clipping.simple import plan_simple_clips
from twapza.clipping.translation import (
    Translator, overlapping, sentence_key, sentence_text, split_sentences, translated_words,
)
from twapza.clipping.timeline import (
    Segment, find_quote, is_filler, pick_teaser, remove_pauses, with_cold_open,
)
from twapza.config import get_settings
from twapza.db.models import Clip, ClipSource, Job, JobStatus, JobType, Project, ProjectStatus
from twapza.db.session import get_engine
from twapza.exports import (
    ExportSettings, export_filename, export_key, output_size, video_filter,
)
from twapza.importing import youtube
from twapza.media import ffmpeg
from twapza.queue import ProgressReporter, run_tracked
from twapza.storage import get_storage
from twapza.transcription import Transcript
from twapza.transcription.base import Word

log = logging.getLogger(__name__)

Progress = Callable[[float], None]


class TaskError(Exception):
    """A failure with a message meant for the user."""


# --- helpers -----------------------------------------------------------------

def _get_project(project_id: str) -> Project:
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise TaskError("Project no longer exists (it may have expired).")
        return project


def _set_project(project_id: str, **fields) -> Project:
    with Session(get_engine()) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise TaskError("Project no longer exists (it may have expired).")
        for name, value in fields.items():
            setattr(project, name, value)
        session.add(project)
        session.commit()
        session.refresh(project)
        return project


def _require_ready(project: Project) -> None:
    if project.status != ProjectStatus.READY:
        raise TaskError("The video has not finished processing yet.")


def load_corrections(project: Project) -> dict[str, str]:
    """Caption fixes from the clip editor, keyed by the word's start time (3 decimals)."""
    storage = get_storage()
    if not storage.exists(project.corrections_key):
        return {}
    try:
        with storage.open(project.corrections_key) as f:
            data = json.loads(f.read().decode("utf-8"))
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def word_key(start: float) -> str:
    return f"{start:.3f}"


def load_transcript(project: Project, *, corrected: bool = True) -> Transcript | None:
    """The cached transcript with the user's caption fixes applied (an empty fix hides a word)."""
    storage = get_storage()
    if not storage.exists(project.transcript_key):
        return None
    with storage.open(project.transcript_key) as f:
        transcript = Transcript.from_json(f.read().decode("utf-8"))
    fixes = load_corrections(project) if corrected else {}
    if not fixes:
        return transcript

    def fixed(word: Word) -> Word:
        fix = fixes.get(word_key(word.start))
        if fix is None:
            return word
        return dataclasses.replace(word, text=f" {fix.strip()}" if fix.strip() else "")

    return dataclasses.replace(transcript, segments=[
        dataclasses.replace(seg, words=[fixed(w) for w in seg.words]) for seg in transcript.segments])


def _save_transcript(project: Project, transcript: Transcript) -> None:
    with get_storage().write_path(project.transcript_key) as dst:
        dst.write_text(transcript.to_json(), encoding="utf-8")


def ensure_transcript(project: Project, on_progress: Progress | None = None) -> Transcript:
    """Load the cached transcript, transcribing the audio first if needed."""
    if (existing := load_transcript(project)) is not None:
        return existing
    if not project.has_audio:
        transcript = Transcript.empty(project.duration or 0)
    else:
        with get_storage().read_path(project.audio_key) as audio:
            transcript = transcription.get_transcriber().transcribe(
                audio, duration=project.duration or 0, on_progress=on_progress,
            )
    _save_transcript(project, transcript)
    return transcript


def translations_key(project: Project, language: str) -> str:
    return f"{project.prefix}translations/{language}.json"


def translations_prefix(project: Project) -> str:
    return f"{project.prefix}translations/"


def load_translations(project: Project, language: str) -> dict[str, str]:
    """Cached caption translations: {sentence key: translated text}."""
    storage = get_storage()
    key = translations_key(project, language)
    if not storage.exists(key):
        return {}
    try:
        with storage.open(key) as f:
            data = json.loads(f.read().decode("utf-8"))
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def needs_translation(transcript: Transcript | None, language: str | None) -> bool:
    return bool(language and transcript and transcript.language != language)


def caption_words(project: Project, transcript: Transcript | None, language: str | None) -> list[Word]:
    """The words captions show: the transcript's, or its cached translation (no API calls here;
    sentences that weren't translated yet stay in the spoken language)."""
    words = transcript.words if transcript else []
    if not needs_translation(transcript, language):
        return words
    return translated_words(words, load_translations(project, language))


def untranslated(project: Project, transcript: Transcript | None, language: str | None,
                 spans: list[tuple[float, float]]) -> list[list[Word]]:
    """The sentences inside ``spans`` that have no cached translation yet."""
    if not needs_translation(transcript, language):
        return []
    done = load_translations(project, language)
    sentences = split_sentences(transcript.words)
    seen: set[str] = set()
    out = []
    for start, end in spans:
        for s in overlapping(sentences, start, end):
            key = sentence_key(s[0])
            if key not in done and key not in seen:
                seen.add(key)
                out.append(list(s))
    return out


def translate_sentences(project: Project, language: str, sentences: list[list[Word]],
                        translator: Translator) -> None:
    """Translate and cache ``sentences`` (lines the model skipped stay untranslated)."""
    if not sentences:
        return
    results = translator.translate([sentence_text(s) for s in sentences], language)
    cache = load_translations(project, language)
    for sentence, text in zip(sentences, results):
        if text:
            cache[sentence_key(sentence[0])] = text
    with get_storage().write_path(translations_key(project, language)) as dst:
        dst.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


def _clip(project_id: str, clip_id: str) -> Clip:
    with Session(get_engine()) as session:
        clip = session.get(Clip, clip_id)
        if clip is None or clip.project_id != project_id:
            raise TaskError("This clip no longer exists. Regenerate the clips and try again.")
        return clip


def clip_segments(project: Project, clip: Clip, transcript: Transcript | None, *,
                  cut_pauses: bool = False, cold_open: bool = False,
                  cut_fillers: bool = False) -> list[Segment]:
    """The parts of the source an export plays, in order (see ``clipping/timeline.py``)."""
    words = transcript.words if transcript else []
    segments = [Segment(clip.start, clip.end)]
    if (cut_pauses or cut_fillers) and words:
        segments = remove_pauses(words, clip.start, clip.end, pauses=cut_pauses, fillers=cut_fillers)
    if cold_open and words:
        segments = with_cold_open(segments, _teaser(project, clip, words))
    return segments


def _teaser(project: Project, clip: Clip, words: list) -> Segment | None:
    """Claude's quoted line if it can be found in the clip, else the loudest punchy sentence."""
    if clip.teaser:
        found = find_quote(words, clip.teaser, clip.start, clip.end)
        if found:
            return found
    loudness = None
    storage = get_storage()
    if project.has_audio and storage.exists(project.audio_key):
        try:
            with storage.read_path(project.audio_key) as wav:
                loudness = loudness_between(wav, clip.start, clip.end)
        except (OSError, ValueError):
            log.exception("could not read loudness for %s", clip.id)
    return pick_teaser(words, clip.start, clip.end, loudness)


def clip_boxes(clip: Clip) -> list[TextBox]:
    """The clip editor's texts as positioned boxes in source time (bad entries are skipped)."""
    try:
        items = json.loads(clip.overlays or "[]")
    except ValueError:
        return []
    boxes = []
    for item in items if isinstance(items, list) else []:
        try:
            start = clip.start + max(0.0, float(item.get("start") or 0))
            end = item.get("end")
            end = clip.end if end is None else min(clip.end, clip.start + float(end))
            boxes.append(TextBox(text=str(item["text"]), x=float(item["x"]), y=float(item["y"]),
                                 size=float(item["size"]), font=str(item.get("font", "montserrat")),
                                 color=str(item.get("color", "#FFFFFF")),
                                 style=str(item.get("style", "outline")), start=start, end=end))
        except (KeyError, TypeError, ValueError, AttributeError):
            log.warning("skipping a bad overlay on clip %s", clip.id)
    return boxes


def render_export(project: Project, clip: Clip, settings: ExportSettings,
                  on_progress: Progress | None = None) -> str:
    """Render a clip with the given settings (if not already rendered). Returns its key."""
    storage = get_storage()
    key = export_key(clip, settings)
    if storage.exists(key):
        if on_progress:
            on_progress(1.0)
        return key
    app = get_settings()
    vf = video_filter(settings, project.width or 0, project.height or 0)
    transcript = load_transcript(project)
    segments = clip_segments(project, clip, transcript, cut_pauses=settings.cut_pauses,
                             cold_open=settings.cold_open, cut_fillers=settings.cut_fillers)
    words = caption_words(project, transcript, settings.caption_language if settings.captions else None)
    if settings.cut_fillers:
        words = [w for w in words if not is_filler(w)]
    hook = clip.title if settings.hook_text else None
    boxes = clip_boxes(clip) if settings.texts else []
    progress = None
    if settings.progress_bar:
        progress = settings.captions.highlight_color if settings.captions else "#FFFFFF"
    with storage.read_path(project.original_key) as src, \
            tempfile.TemporaryDirectory(prefix="twapza-ass-") as tmp:
        if settings.captions or hook or boxes or progress or settings.watermark:
            width, height = output_size(settings, *ffmpeg.probe(src).display_size)
            ass_text = build_ass(words, segments=segments, settings=settings.captions, hook=hook,
                                 hook_full=settings.hook_full, boxes=boxes, progress_color=progress,
                                 watermark=settings.watermark, width=width, height=height)
            if ass_text:
                ass_path = Path(tmp) / "captions.ass"
                ass_path.write_text(ass_text, encoding="utf-8")
                vf = ffmpeg.join_filters(vf, ffmpeg.ass_filter(ass_path, FONTS_DIR))
        with storage.write_path(key) as dst:
            ffmpeg.cut_segments(src, dst, [(seg.start, seg.end) for seg in segments],
                                has_audio=project.has_audio is not False, fps=project.fps,
                                preset=app.export_preset,
                                crf=app.export_crf, video_filter=vf, on_progress=on_progress)
    return key


# --- tasks ---------------------------------------------------------------------

def _plan_check(project: Project, duration: float) -> tuple[str | None, bool]:
    """(why the owner's plan doesn't allow this video or None, whether their jobs get priority)."""
    with Session(get_engine()) as session:
        user = usage.owner(session, project)
        if user is None:
            return None, False
        return usage.video_problem(session, user, duration), usage.plan_of(user).priority


def ingest_project(job_id: str, project_id: str) -> None:
    """Probe the upload, extract audio, build the preview proxy and queue transcription."""

    def body(progress: ProgressReporter) -> None:
        settings = get_settings()
        storage = get_storage()
        project = _set_project(project_id, status=ProjectStatus.PROCESSING, error=None)

        progress.update(0, "Inspecting video", force=True)
        with storage.read_path(project.original_key) as src:
            info = ffmpeg.probe(src)
            if info.duration > settings.max_duration_seconds:
                raise ffmpeg.MediaError(
                    f"Video is {info.duration / 60:.0f} min long; "
                    f"the limit is {settings.max_duration_min:.0f} min."
                )
            problem, priority = _plan_check(project, info.duration)
            if problem:
                raise ffmpeg.MediaError(problem)
            project = _set_project(
                project_id,
                duration=info.duration, width=info.width, height=info.height, fps=info.fps,
                video_codec=info.video_codec, audio_codec=info.audio_codec,
                has_audio=info.has_audio,
            )

            if info.has_audio:
                with storage.write_path(project.audio_key) as dst:
                    ffmpeg.extract_audio(
                        src, dst, duration=info.duration,
                        on_progress=progress.stage(2, 15, "Extracting audio"),
                    )

            with storage.write_path(project.proxy_key) as dst:
                ffmpeg.make_proxy(
                    src, dst, max_height=settings.proxy_height, has_audio=info.has_audio,
                    duration=info.duration,
                    on_progress=progress.stage(15, 100, "Building preview"),
                )

        project = _set_project(project_id, status=ProjectStatus.READY)
        with Session(get_engine()) as session:
            usage.record_usage(session, project, info.duration)  # this month's minutes
        if info.has_audio:
            # Queue now (not after this job) so the UI sees it as soon as ingest finishes.
            with Session(get_engine()) as session:
                jobqueue.enqueue_job(session, jobqueue.with_priority(jobqueue.get_queue(), priority),
                                     project_id=project_id,
                                     job_type=JobType.TRANSCRIBE, func=transcribe_project)
        else:
            _save_transcript(project, Transcript.empty(info.duration))

    if not run_tracked(job_id, body):
        _mark_project_failed(project_id, job_id)


def _mark_project_failed(project_id: str, job_id: str) -> None:
    with Session(get_engine()) as session:
        job = session.get(Job, job_id)
        project = session.get(Project, project_id)
        if project is None:
            return
        project.status = ProjectStatus.FAILED
        if job is not None and job.status == JobStatus.CANCELED:
            project.error = "Import was canceled."
        else:
            project.error = (job.error if job else None) or "Processing failed"
        session.add(project)
        session.commit()


def safe_filename(title: str, ext: str = "mp4") -> str:
    """A download/display filename from a video title."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title)
    name = re.sub(r"\s+", " ", name).strip(" .")[:120].strip() or "YouTube video"
    return f"{name}.{ext}"


def import_youtube(job_id: str, project_id: str, url: str) -> None:
    """Download a YouTube video (the user confirmed the rights) as the original, then ingest."""

    def body(progress: ProgressReporter) -> None:
        settings = get_settings()
        progress.update(0, "Looking up the video", force=True)
        info = youtube.fetch_info(url)
        if info.is_live:
            raise TaskError("Live streams can't be imported. Wait until the stream has ended.")
        if info.duration and info.duration > settings.max_duration_seconds:
            raise TaskError(
                f"Video is {info.duration / 60:.0f} min long; "
                f"the limit is {settings.max_duration_min:.0f} min."
            )
        problem, priority = _plan_check(_get_project(project_id), info.duration or 0)
        if problem:  # checked again after downloading, but this saves the download
            raise TaskError(problem)
        project = _set_project(project_id, filename=safe_filename(info.title), ext="mp4",
                               source_title=info.title, source_channel=info.channel,
                               source_channel_url=info.channel_url)
        storage = get_storage()
        with storage.write_path(project.original_key) as dst:
            youtube.download_video(
                url, dst, max_height=settings.youtube_max_height,
                on_progress=progress.stage(2, 100, "Downloading from YouTube"),
            )
            size = dst.stat().st_size
        _set_project(project_id, size_bytes=size, status=ProjectStatus.QUEUED)
        with Session(get_engine()) as session:
            jobqueue.enqueue_job(session, jobqueue.with_priority(jobqueue.get_queue(), priority),
                                 project_id=project_id, job_type=JobType.INGEST, func=ingest_project)

    if not run_tracked(job_id, body):
        _mark_project_failed(project_id, job_id)


def transcribe_project(job_id: str, project_id: str) -> None:
    def body(progress: ProgressReporter) -> None:
        project = _get_project(project_id)
        _require_ready(project)
        ensure_transcript(project, progress.stage(0, 100, "Transcribing"))

    run_tracked(job_id, body)


def _replace_clips(project: Project, source: ClipSource, clips: list[Clip],
                   on_progress: Progress) -> list[Clip]:
    """Swap a project's clips of ``source`` for ``clips`` and render their thumbnails."""
    storage = get_storage()
    with Session(get_engine()) as session:
        old = session.exec(select(Clip).where(
            Clip.project_id == project.id, Clip.source == source)).all()
        for clip in old:
            storage.delete_prefix(clip.thumbs_prefix)
            storage.delete_prefix(clip.exports_prefix)
        session.exec(delete(Clip).where(Clip.project_id == project.id, Clip.source == source))
        session.add_all(clips)
        session.commit()
        for clip in clips:
            session.refresh(clip)

    with storage.read_path(project.proxy_key) as proxy:
        for i, clip in enumerate(clips):
            try:
                write_thumbnail(proxy, clip)
            except ffmpeg.MediaError as exc:  # a missing thumbnail must not fail the clips
                log.warning("no thumbnail for clip %s: %s", clip.id, exc)
            on_progress((i + 1) / len(clips))
    on_progress(1.0)
    return clips


def write_thumbnail(proxy: Path, clip: Clip) -> None:
    with get_storage().write_path(clip.thumbnail_key) as dst:
        ffmpeg.extract_frame(proxy, dst, clip.thumbnail_at)


def generate_simple_clips(job_id: str, project_id: str, target_seconds: float) -> None:
    def body(progress: ProgressReporter) -> None:
        settings = get_settings()
        project = _get_project(project_id)
        _require_ready(project)

        progress.update(0, "Loading transcript", force=True)
        transcript = ensure_transcript(project, progress.stage(0, 80, "Transcribing (only needed once)"))

        progress.update(80, "Finding cut points", force=True)
        spans = plan_simple_clips(
            project.duration or transcript.duration, transcript.words, target_seconds,
            window=settings.snap_window_seconds, min_len=settings.min_clip_seconds,
        )
        clips = [
            Clip(project_id=project_id, source=ClipSource.SIMPLE, index=i + 1,
                 start=span.start, end=span.end, suggested_start=span.start,
                 suggested_end=span.end, text=transcript.text_between(span.start, span.end))
            for i, span in enumerate(spans)
        ]
        _replace_clips(project, ClipSource.SIMPLE, clips,
                       progress.stage(85, 100, "Creating thumbnails"))

    run_tracked(job_id, body)


def load_scene_cuts(project: Project, on_progress: Progress | None = None) -> list[float]:
    """Scene cuts of the video, detected once and cached as ``scenes.json``."""
    storage = get_storage()
    if storage.exists(project.scenes_key):
        with storage.open(project.scenes_key) as f:
            return json.loads(f.read())
    with storage.read_path(project.proxy_key) as proxy:
        cuts = detect_scene_cuts(proxy, duration=project.duration, on_progress=on_progress)
    with storage.write_path(project.scenes_key) as dst:
        dst.write_text(json.dumps(cuts))
    return cuts


SHORT_LENGTHS = (20.0, 45.0)  # the optional "short & loopable" style


def get_highlighter(*, short: bool = False, focus: str | None = None) -> HighlightFinder:
    """The Claude-backed highlight finder (replaced by a fake in tests)."""
    settings = get_settings()
    key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else ""
    if not key:
        raise TaskError("AI highlights need a Claude API key. Add ANTHROPIC_API_KEY to your .env "
                        "file and restart Twapza.")
    min_len, max_len = SHORT_LENGTHS if short else (settings.highlight_min_seconds,
                                                     settings.highlight_max_seconds)
    return ClaudeHighlighter(api_key=key, model=settings.claude_model, effort=settings.claude_effort,
                             max_per_chunk=settings.highlights_per_chunk, short=short,
                             min_len=min_len, max_len=max_len, focus=focus)


def generate_ai_clips(job_id: str, project_id: str, short: bool = False,
                      focus: str | None = None) -> None:
    def body(progress: ProgressReporter) -> None:
        settings = get_settings()
        storage = get_storage()
        project = _get_project(project_id)
        _require_ready(project)
        finder = get_highlighter(short=short, focus=focus)  # fail fast on a missing key
        min_len, max_len = SHORT_LENGTHS if short else (settings.highlight_min_seconds,
                                                         settings.highlight_max_seconds)
        duration = project.duration or 0

        progress.update(0, "Loading transcript", force=True)
        transcript = ensure_transcript(project, progress.stage(0, 30, "Transcribing (only needed once)"))
        chunks = chunk_transcript(transcript, chunk_seconds=settings.highlight_chunk_seconds,
                                  overlap=settings.highlight_overlap_seconds)
        if not chunks:
            raise TaskError("AI highlights need speech, but no words were found in this video.")

        try:
            cuts = load_scene_cuts(project, progress.stage(30, 45, "Detecting scene changes"))
        except Exception:  # noqa: BLE001 - a nice-to-have signal; never fail the job on it
            log.exception("scene detection failed for %s", project_id)
            cuts = []

        progress.update(45, "Measuring audio energy", force=True)
        energy = None
        if project.has_audio and storage.exists(project.audio_key):
            with storage.read_path(project.audio_key) as wav:
                energy = energy_from_wav(wav).score

        candidates = ask_for_candidates(
            finder, chunks, video_title=project.filename, video_duration=duration,
            min_len=min_len, max_len=max_len, concurrency=settings.claude_concurrency,
            on_progress=progress.stage(50, 90, f"Claude is reviewing {len(chunks)} part(s) of the video"),
        )

        progress.update(90, "Ranking moments", force=True)
        best = build_highlights(
            candidates, words=transcript.words, scene_cuts=cuts, energy=energy, duration=duration,
            min_len=min_len, max_len=max_len, limit=settings.max_highlights,
        )
        if not best:
            raise TaskError("Claude didn't find any moments that would work as standalone clips.")

        clips = [
            Clip(project_id=project_id, source=ClipSource.AI, index=i + 1, start=c.start, end=c.end,
                 suggested_start=c.start, suggested_end=c.end,
                 text=transcript.text_between(c.start, c.end), title=c.title, hook=c.hook,
                 score=c.score, reason=c.reason, teaser=c.teaser or None)
            for i, c in enumerate(best)
        ]
        _replace_clips(project, ClipSource.AI, clips, progress.stage(92, 100, "Creating thumbnails"))

    run_tracked(job_id, body)


def export_clip(job_id: str, project_id: str, clip_id: str, settings_json: str) -> None:
    def body(progress: ProgressReporter) -> None:
        project = _get_project(project_id)
        clip = _clip(project_id, clip_id)
        settings = ExportSettings.model_validate_json(settings_json)
        render_export(project, clip, settings, progress.stage(0, 100, "Rendering clip"))

    run_tracked(job_id, body)


def export_zip(job_id: str, project_id: str, clip_ids: list[str], settings_json: str,
               zip_key: str) -> None:
    def body(progress: ProgressReporter) -> None:
        storage = get_storage()
        project = _get_project(project_id)
        settings = ExportSettings.model_validate_json(settings_json)
        clips = [_clip(project_id, cid) for cid in clip_ids]
        total = sum(c.duration for c in clips) or 1.0

        done = 0.0
        rendered: list[tuple[Clip, str]] = []
        for n, clip in enumerate(clips, start=1):
            start_pct = 95 * done / total
            end_pct = 95 * (done + clip.duration) / total
            stage = progress.stage(start_pct, end_pct, f"Rendering clip {n} of {len(clips)}")
            rendered.append((clip, render_export(project, clip, settings, stage)))
            done += clip.duration

        progress.update(95, "Creating ZIP", force=True)
        with storage.write_path(zip_key) as dst:
            # Video is already compressed: store, don't deflate.
            with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                for clip, key in rendered:
                    with storage.read_path(key) as path:
                        zf.write(path, arcname=export_filename(project, clip, settings))

    run_tracked(job_id, body)
