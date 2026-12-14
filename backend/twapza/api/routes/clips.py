import json
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from rq import Queue
from sqlmodel import Session, select

from twapza.accounts import ratelimit
from twapza.accounts.plans import NEEDS_CREATOR, NEEDS_PRO
from twapza.accounts.usage import plan_of
from twapza.api.deps import current_user
from twapza.api.routes.projects import get_project_or_404, serve_object
from twapza.api.schemas import (
    AiClipsRequest, CaptionWord, ClipDescription, ClipRead, ClipWord, CorrectionsRequest, ExportRequest, JobRead,
    OverlaysRequest, SimpleClipsRequest, TitleRequest, TranslationRequest, TrimRequest, ZipExportRequest,
)
from twapza.captions.srt import build_srt
from twapza.clipping.descriptions import (
    ClaudeDescriber, ClipCopy, Credit, Describer, clean_titles, compose, credit_text, fallback_copy,
    normalize_hashtags, parse_copy, user_prompt,
)
from twapza.clipping.llm import HighlightError
from twapza.clipping.translation import ClaudeTranslator, Language, Translator
from twapza.config import Settings, get_settings
from twapza.db.models import Clip, ClipSource, JobType, Project, ProjectStatus, User, new_id
from twapza.db.session import get_session, release
from twapza.exports import ExportSettings, export_filename, export_key, zip_filename
from twapza.media.ffmpeg import MediaError
from twapza.queue import completed_job, enqueue_job, get_queue, with_priority
from twapza.storage import Storage, StorageError, get_storage
from twapza.clipping.timeline import is_filler
from twapza.workers.tasks import (
    caption_words, clip_segments, export_clip, load_corrections, word_key, export_zip, generate_ai_clips, generate_simple_clips,
    load_transcript, translate_sentences, translations_prefix, untranslated, write_thumbnail,
)

log = logging.getLogger(__name__)

MIN_TRIMMED_SECONDS = 3.0

router = APIRouter(prefix="/api", tags=["clips"])


def _ready_project(session: Session, project_id: str, user: User) -> Project:
    project = get_project_or_404(session, project_id, user)
    if project.status != ProjectStatus.READY:
        raise HTTPException(status.HTTP_409_CONFLICT, "The video has not finished processing yet.")
    return project


def _clip_or_404(session: Session, clip_id: str, user: User) -> Clip:
    clip = session.get(Clip, clip_id)
    project = session.get(Project, clip.project_id) if clip else None
    if clip is None or project is None or project.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Clip not found.")
    return clip


def _require_editing(user: User) -> None:
    if not plan_of(user).editing:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, NEEDS_CREATOR)


def plan_settings(user: User, settings: ExportSettings) -> ExportSettings:
    """Apply the plan to export settings: watermark on Free; editing extras need Creator."""
    plan = plan_of(user)
    if not plan.editing and (settings.hook_text or settings.cold_open or settings.cut_pauses
                             or settings.cut_fillers or (settings.captions and settings.caption_language)):
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, NEEDS_CREATOR)
    return settings.model_copy(update={"watermark": plan.watermark, "texts": plan.editing})


def get_translator(settings: Settings = Depends(get_settings)) -> Translator | None:
    """Claude, if an API key is configured (replaced by a fake in tests)."""
    key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else ""
    return ClaudeTranslator(api_key=key, model=settings.claude_model) if key else None


def ensure_translated(project: Project, language: str | None, spans: list[tuple[float, float]],
                      user: User, translator: Translator | None, session: Session) -> None:
    """Translate (once, cached) the caption sentences inside ``spans``. Creator and up; a call to
    Claude counts towards the daily AI limit, cached sentences don't."""
    if not language:
        return
    _require_editing(user)
    missing = untranslated(project, load_transcript(project), language, spans)
    if not missing:
        return
    if translator is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Caption translation isn't available on this server (no Claude API key).")
    ratelimit.ai_daily(user.id, plan_of(user).ai_per_day)
    release(session)  # the Claude call takes seconds
    try:
        translate_sentences(project, language, missing, translator)
    except HighlightError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None


@router.post("/projects/{project_id}/simple-clips", response_model=JobRead,
             status_code=status.HTTP_202_ACCEPTED)
def create_simple_clips(
    project_id: str,
    body: SimpleClipsRequest,
    session: Session = Depends(get_session),
    queue: Queue = Depends(get_queue),
    user: User = Depends(current_user),
) -> JobRead:
    _ready_project(session, project_id, user)
    job = enqueue_job(session, with_priority(queue, plan_of(user).priority), project_id=project_id,
                      job_type=JobType.SIMPLE_CLIPS,
                      func=generate_simple_clips, target_seconds=body.target_seconds)
    return JobRead.of(job)


@router.post("/projects/{project_id}/ai-clips", response_model=JobRead,
             status_code=status.HTTP_202_ACCEPTED)
def create_ai_clips(
    project_id: str,
    body: AiClipsRequest | None = None,
    session: Session = Depends(get_session),
    queue: Queue = Depends(get_queue),
    settings: Settings = Depends(get_settings),
    user: User = Depends(current_user),
) -> JobRead:
    _ready_project(session, project_id, user)
    if not settings.anthropic_api_key or not settings.anthropic_api_key.get_secret_value():
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "AI highlights need a Claude API key. Add ANTHROPIC_API_KEY to your "
                            ".env file and restart Twapza.")
    ratelimit.ai_daily(user.id, plan_of(user).ai_per_day)
    job = enqueue_job(session, with_priority(queue, plan_of(user).priority), project_id=project_id,
                      job_type=JobType.AI_CLIPS,
                      func=generate_ai_clips, short=bool(body and body.short),
                      focus=(body.focus or "").strip() or None if body else None)
    return JobRead.of(job)


@router.patch("/clips/{clip_id}", response_model=ClipRead)
async def trim_clip(
    clip_id: str,
    body: TrimRequest,
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
    settings: Settings = Depends(get_settings),
    user: User = Depends(current_user),
) -> ClipRead:
    """Change a clip's start/end (the trim slider). Exports of the new range render fresh."""
    clip = _clip_or_404(session, clip_id, user)
    project = _ready_project(session, clip.project_id, user)
    duration = project.duration or 0
    start, end = round(body.start, 3), round(min(body.end, duration), 3)
    if start >= end:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The clip must end after it starts.")
    if end - start < MIN_TRIMMED_SECONDS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"A clip must be at least {MIN_TRIMMED_SECONDS:g} seconds long.")
    if end - start > settings.max_clip_seconds:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"A clip can be at most {settings.max_clip_seconds:g} seconds long.")

    if (clip.start, clip.end) != (start, end):
        clip.description = clip.hashtags = clip.title_options = None  # written for the old range
    clip.start, clip.end = start, end
    transcript = await run_in_threadpool(load_transcript, project)
    if transcript is not None:
        clip.text = transcript.text_between(start, end)
    session.add(clip)
    session.commit()
    session.refresh(clip)
    result = ClipRead.of(clip)
    if not storage.exists(clip.thumbnail_key):
        proxy_key = project.proxy_key  # read before releasing: the commit expired it
        release(session)  # ffmpeg takes a moment
        await run_in_threadpool(_render_thumbnail, storage, proxy_key, clip)
    return result


def _render_thumbnail(storage: Storage, proxy_key: str, clip: Clip) -> bool:
    """Make the clip's thumbnail. False if that isn't possible (no picture, preview missing):
    a missing thumbnail must never break a page or a trim."""
    try:
        with storage.read_path(proxy_key) as proxy:
            write_thumbnail(proxy, clip)
        return True
    except (MediaError, StorageError) as exc:
        log.warning("no thumbnail for clip %s: %s", clip.id, exc)
        return False


@router.get("/projects/{project_id}/clips", response_model=list[ClipRead])
def list_clips(
    project_id: str,
    source: ClipSource | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> list[ClipRead]:
    get_project_or_404(session, project_id, user)
    query = select(Clip).where(Clip.project_id == project_id)
    if source:
        query = query.where(Clip.source == source)
    # AI clips are stored best-first, so index order is also rank order.
    clips = session.exec(query.order_by(Clip.source, Clip.index)).all()
    return [ClipRead.of(c) for c in clips]


@router.get("/clips/{clip_id}/thumbnail")
def clip_thumbnail(
    clip_id: str,
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
    user: User = Depends(current_user),
) -> Response:
    clip = _clip_or_404(session, clip_id, user)
    if not storage.exists(clip.thumbnail_key):  # e.g. right after a trim, or an older clip
        proxy_key = get_project_or_404(session, clip.project_id, user).proxy_key
        release(session)  # a project page asks for many thumbnails at once; ffmpeg takes a moment
        if not _render_thumbnail(storage, proxy_key, clip):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "This clip has no thumbnail.")
    else:
        release(session)
    return serve_object(storage, clip.thumbnail_key, "image/jpeg")


@router.get("/clips/{clip_id}/subtitles.srt")
def clip_subtitles(clip_id: str, cut_pauses: bool = False, cold_open: bool = False,
                   cut_fillers: bool = False, language: Language | None = None,
                   session: Session = Depends(get_session),
    user: User = Depends(current_user),
    translator: Translator | None = Depends(get_translator),
) -> Response:
    """The clip's speech as an .srt subtitle file (times relative to the clip).

    Pass the same ``cut_pauses`` / ``cold_open`` / ``cut_fillers`` options as the download so the
    timing matches, and ``language`` for translated subtitles.
    """
    clip = _clip_or_404(session, clip_id, user)
    project = _ready_project(session, clip.project_id, user)
    ensure_translated(project, language, [(clip.start, clip.end)], user, translator, session)
    transcript = load_transcript(project)
    srt = None
    if transcript:
        segments = clip_segments(project, clip, transcript, cut_pauses=cut_pauses, cold_open=cold_open,
                                 cut_fillers=cut_fillers)
        words = [w for w in caption_words(project, transcript, language) if not (cut_fillers and is_filler(w))]
        srt = build_srt(words, segments=segments)
    if not srt:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no speech in this clip.")
    name = export_filename(project, clip).removesuffix(".mp4") + ".srt"
    return Response(srt, media_type="application/x-subrip; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.put("/clips/{clip_id}/overlays", response_model=ClipRead)
def set_clip_overlays(clip_id: str, body: OverlaysRequest,
                      session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> ClipRead:
    """Save the texts placed on the clip in the editor (burned in when downloading)."""
    clip = _clip_or_404(session, clip_id, user)
    _require_editing(user)
    clip.overlays = json.dumps([o.model_dump() for o in body.overlays], ensure_ascii=False)
    session.add(clip)
    session.commit()
    session.refresh(clip)
    return ClipRead.of(clip)


@router.get("/clips/{clip_id}/words", response_model=list[ClipWord])
def clip_words_for_editing(clip_id: str, session: Session = Depends(get_session), user: User = Depends(current_user)) -> list[ClipWord]:
    """The clip's caption words, for fixing typos in the clip editor."""
    clip = _clip_or_404(session, clip_id, user)
    project = _ready_project(session, clip.project_id, user)
    raw = load_transcript(project, corrected=False)
    if raw is None:
        return []
    fixes = load_corrections(project)
    out = []
    for w in raw.words:
        if w.end <= clip.start or w.start >= clip.end:
            continue
        original = w.text.strip()
        text = fixes.get(word_key(w.start), original)
        out.append(ClipWord(start=w.start, end=w.end, text=text, original=original))
    return out


@router.put("/projects/{project_id}/corrections", response_model=list[ClipRead])
def save_corrections(
    project_id: str,
    body: CorrectionsRequest,
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
    user: User = Depends(current_user),
) -> list[ClipRead]:
    """Fix caption words (for every clip of the project). A fix equal to the original removes it."""
    project = _ready_project(session, project_id, user)
    _require_editing(user)
    raw = load_transcript(project, corrected=False)
    if raw is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The video has no transcript yet.")
    originals = {word_key(w.start): w.text.strip() for w in raw.words}
    fixes = load_corrections(project)
    for fix in body.fixes:
        key = word_key(fix.start)
        if key not in originals:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "One of the words wasn't found in the transcript.")
        text = " ".join(fix.text.split())
        if text == originals[key]:
            fixes.pop(key, None)
        else:
            fixes[key] = text
    with storage.write_path(project.corrections_key) as dst:
        dst.write_text(json.dumps(fixes, ensure_ascii=False), encoding="utf-8")

    # Captions changed: refresh clip texts and drop cached downloads (they have the old captions).
    transcript = load_transcript(project)
    clips = session.exec(select(Clip).where(Clip.project_id == project_id)).all()
    for clip in clips:
        clip.text = transcript.text_between(clip.start, clip.end)
        session.add(clip)
        storage.delete_prefix(clip.exports_prefix)
    storage.delete_prefix(translations_prefix(project))  # translated from the old words
    session.commit()
    return [ClipRead.of(c) for c in clips]


@router.post("/clips/{clip_id}/translation", response_model=list[CaptionWord])
def translate_clip_captions(
    clip_id: str,
    body: TranslationRequest,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
    translator: Translator | None = Depends(get_translator),
) -> list[CaptionWord]:
    """The clip's caption words translated into ``language`` (source times), for the editor's
    live preview. Translates what isn't cached yet."""
    clip = _clip_or_404(session, clip_id, user)
    project = _ready_project(session, clip.project_id, user)
    ensure_translated(project, body.language, [(clip.start, clip.end)], user, translator, session)
    words = caption_words(project, load_transcript(project), body.language)
    return [CaptionWord(start=w.start, end=w.end, text=w.text.strip())
            for w in words if w.text.strip() and w.end > clip.start and w.start < clip.end]


@router.put("/clips/{clip_id}/title", response_model=ClipRead)
def set_clip_title(clip_id: str, body: TitleRequest, session: Session = Depends(get_session), user: User = Depends(current_user)) -> ClipRead:
    """Change the clip's title (also used as the optional hook text on the video)."""
    clip = _clip_or_404(session, clip_id, user)
    clip.title = " ".join(body.title.split()) or None
    session.add(clip)
    session.commit()
    session.refresh(clip)
    return ClipRead.of(clip)


def get_describer(settings: Settings = Depends(get_settings)) -> Describer | None:
    """Claude, if an API key is configured (replaced by a fake in tests)."""
    key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else ""
    return ClaudeDescriber(api_key=key, model=settings.claude_model) if key else None


def _credit(project: Project) -> Credit:
    return Credit(creator=project.source_channel, title=project.source_title,
                  video_url=project.source_url, channel_url=project.source_channel_url)


def _description(project: Project, clip: Clip) -> ClipDescription:
    if clip.description:
        copy, ai = ClipCopy(clip.description, normalize_hashtags(clip.hashtags or "")), True
    else:
        copy, ai = fallback_copy(title=clip.title, hook=clip.hook, text=clip.text), False
    try:
        titles = clean_titles(json.loads(clip.title_options or "[]"))
    except ValueError:
        titles = []
    if not titles and clip.title:
        titles = [clip.title]
    credit = credit_text(_credit(project))
    return ClipDescription(text=compose(copy.description, copy.hashtags, credit),
                           description=copy.description, hashtags=copy.hashtags, titles=titles,
                           credit=credit, ai=ai)


@router.get("/clips/{clip_id}/description", response_model=ClipDescription)
def get_clip_description(clip_id: str, session: Session = Depends(get_session), user: User = Depends(current_user)) -> ClipDescription:
    """The saved description (or a simple one if none was written yet), with the credit."""
    clip = _clip_or_404(session, clip_id, user)
    return _description(get_project_or_404(session, clip.project_id, user), clip)


@router.post("/clips/{clip_id}/description", response_model=ClipDescription)
def write_clip_description(
    clip_id: str,
    session: Session = Depends(get_session),
    describer: Describer | None = Depends(get_describer),
    user: User = Depends(current_user),
) -> ClipDescription:
    """Have Claude write a new description for the clip (each call gives a fresh one)."""
    clip = _clip_or_404(session, clip_id, user)
    project = get_project_or_404(session, clip.project_id, user)
    _require_editing(user)
    if describer is None:
        return _description(project, clip)  # no API key: the simple description
    ratelimit.ai_daily(user.id, plan_of(user).ai_per_day)
    prompt = user_prompt(clip_text=clip.text, clip_title=clip.title, clip_hook=clip.hook,
                         duration=clip.duration, credit=_credit(project))
    release(session)  # the Claude call takes seconds
    try:
        copy = parse_copy(describer.write(prompt))
    except HighlightError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from None
    if copy is None:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "Claude didn't return a usable description. Try again.")
    clip.description, clip.hashtags = copy.description, " ".join(copy.hashtags)
    if copy.titles:
        clip.title_options = json.dumps(list(copy.titles), ensure_ascii=False)
    session.add(clip)
    session.commit()
    session.refresh(clip)
    return _description(project, clip)


@router.post("/clips/{clip_id}/export", response_model=JobRead, status_code=status.HTTP_202_ACCEPTED)
def create_export(
    clip_id: str,
    body: ExportRequest,
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
    queue: Queue = Depends(get_queue),
    user: User = Depends(current_user),
    translator: Translator | None = Depends(get_translator),
) -> JobRead:
    clip = _clip_or_404(session, clip_id, user)
    project = _ready_project(session, clip.project_id, user)
    settings = plan_settings(user, body.settings).normalized()
    # Translate before queuing, so the worker only renders (and errors show up right here).
    ensure_translated(project, settings.caption_language, [(clip.start, clip.end)], user, translator, session)
    key = export_key(clip, settings)
    name = export_filename(project, clip, settings)
    if storage.exists(key):
        job = completed_job(session, project_id=project.id, job_type=JobType.EXPORT,
                            result_key=key, result_name=name)
    else:
        job = enqueue_job(session, with_priority(queue, plan_of(user).priority), project_id=project.id,
                          job_type=JobType.EXPORT, func=export_clip, result_key=key, result_name=name,
                          clip_id=clip.id, settings_json=settings.model_dump_json())
    return JobRead.of(job)


@router.post("/projects/{project_id}/export-zip", response_model=JobRead,
             status_code=status.HTTP_202_ACCEPTED)
def create_zip_export(
    project_id: str,
    body: ZipExportRequest,
    session: Session = Depends(get_session),
    queue: Queue = Depends(get_queue),
    user: User = Depends(current_user),
    translator: Translator | None = Depends(get_translator),
) -> JobRead:
    project = _ready_project(session, project_id, user)
    if not plan_of(user).zip:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, NEEDS_PRO)
    settings = plan_settings(user, body.settings)
    query = select(Clip).where(Clip.project_id == project_id, Clip.source == body.source)
    if body.clip_ids is not None:
        query = query.where(Clip.id.in_(body.clip_ids))
    clips = session.exec(query.order_by(Clip.index)).all()
    if not clips:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "There are no clips to export.")
    settings = settings.normalized()
    ensure_translated(project, settings.caption_language, [(c.start, c.end) for c in clips], user, translator, session)
    zip_key = f"{project.prefix}zips/{new_id()}.zip"
    job = enqueue_job(session, with_priority(queue, plan_of(user).priority), project_id=project_id,
                      job_type=JobType.EXPORT_ZIP,
                      func=export_zip, result_key=zip_key, result_name=zip_filename(project),
                      clip_ids=[c.id for c in clips], settings_json=settings.model_dump_json(),
                      zip_key=zip_key)
    return JobRead.of(job)
