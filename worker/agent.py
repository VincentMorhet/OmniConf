"""Agent worker : rejoint une réunion Teams/Zoom dans Chrome (Xvfb), enregistre, et expose
un pont audio WebRTC pour intervenir depuis l'IHM.

API (header X-Agent-Token obligatoire sauf /health) — appelée uniquement par la VM de contrôle.
"""
import asyncio
import datetime as dt
import json
import logging
import os
import re
import shutil
import time
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

import analyst
import claude_api
import importer as importer_mod
import lexicon
import reid
import voiceprints
from audio_bridge import AudioBridge
from meetings import (PLATFORMS, SPEAKER_DEBUG_JS, AccountBusy, Browser, SessionExpired, active_speakers, clean_name, detect_platform, entered, unwrap_url,
                      visible_participants)
from recorder import Recorder, _slug
import slides as slides_mod
from transcriber import API as AI_API, Transcriber, rename_in_doc, save_doc, to_markdown

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

TOKEN = os.environ["AGENT_TOKEN"]
DISPLAY = os.environ.get("DISPLAY", ":99")
SCREEN = os.environ.get("SCREEN_SIZE", "1920x1200")
NAME = os.environ.get("WORKER_NAME", os.uname().nodename)
BOT_NAME = os.environ.get("BOT_DISPLAY_NAME", "Assistant")
ICE = json.loads(os.environ.get("ICE_SERVERS", "[]"))
VNC_PORT = int(os.environ.get("VNC_PORT", "6080"))  # écran distant (websockify), lu par le contrôle
CHANNEL = os.environ.get("CHROME_CHANNEL", "chrome" if shutil.which("google-chrome") else "")

browser = Browser(os.environ.get("PROFILE_DIR", "/srv/webconf/chrome-profile"), SCREEN, CHANNEL,
                  kiosk=os.environ.get("KIOSK", "1") == "1")
recorder = Recorder(os.environ.get("RECORD_DIR", "/srv/webconf/recordings"), DISPLAY, SCREEN)
bridge = AudioBridge(ICE)
transcriber = Transcriber(os.environ.get("RECORD_DIR", "/srv/webconf/recordings"))

state = {"state": "idle", "platform": None, "url": None, "title": None, "since": None, "joined_at": None, "error": None,
         "auto_leave_at": None,
         "owner": None,        # compte OmniConf qui utilise l'assistant (None : libre)
         "viewers": [],        # comptes à qui le propriétaire montre la réunion en direct (écoute, écran, transcription)
         "session_of": None,   # compte dont la session Zoom est chargée dans le navigateur (lui seul y a accès)
         "last_owner": None,   # dernier utilisateur : la dernière transcription en mémoire lui appartient
         "me_name": None}      # nom de cet utilisateur dans les comptes rendus
join_task: asyncio.Task | None = None
watch_task: asyncio.Task | None = None
speaker_task: asyncio.Task | None = None
last_join: tuple | None = None   # (JoinReq, plateforme) d'une entrée échouée : reprise si on la termine à la main
meeting_files: set[str] = set()  # vidéos et transcriptions (radicaux) de la réunion en cours : partage en direct gardé après
# Claude (clé d'API Anthropic de chaque compte, envoyée par le contrôle avant ce qui peut en avoir besoin) : en mémoire
# seulement, jamais sur disque ni dans un journal ; oubliée après AI_TTL sans nouvel envoi
ai_keys: dict[str, tuple[dict, float]] = {}
AI_TTL = float(os.environ.get("AI_KEY_TTL_HOURS", "72")) * 3600
bot_name: str = BOT_NAME
REPORT_AUTO = os.environ.get("REPORT_AUTO", "1") == "1"
reports: dict[str, dict] = {}   # stem -> {state: running|done|error|skipped, step, started, error}
slides_jobs: dict[str, dict] = {}   # stem -> lecture des diapositives après coup {state, step, n, error}

app = FastAPI(title="webconf-worker")


def auth(x_agent_token: str = Header("")):
    if x_agent_token != TOKEN:
        raise HTTPException(401, "bad token")


# Import d'enregistrements faits ailleurs, et transcription après coup des vidéos restées sans transcription
importer = importer_mod.Importer(
    recorder.dir, NAME, launch_report=lambda stem: _launch_report(stem, force=True),
    report_state=lambda stem: reports.get(stem),
    live_stem=lambda: recorder.stem(recorder.file.name) if recorder.active and recorder.file else None)
app.include_router(importer_mod.router(importer, [Depends(auth)]))


@app.on_event("startup")
async def _startup():
    importer.start()             # reprend les imports interrompus (redémarrage, mise à jour)


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat()


def set_state(s: str, **kw):
    if s != state["state"]:
        log.info("state %s -> %s", state["state"], s)
        state["since"] = dt.datetime.now().astimezone().isoformat()
    state["state"] = s
    if s == "idle" or "joined_at" in kw:   # suivi en direct : le temps d'une réunion seulement (ses fichiers restent partagés)
        state["viewers"] = []
    if "joined_at" in kw:
        meeting_files.clear()
    state.update(kw)


class JoinReq(BaseModel):
    url: str
    platform: str | None = None
    display_name: str | None = None
    passcode: str | None = None
    record: bool = True
    title: str | None = None
    duration_min: int | None = None  # quitte automatiquement après N minutes
    transcribe: bool = True          # transcription en direct (si la clé OVH est configurée)
    calendar: dict | None = None     # événement d'agenda (eid Google / id Exchange, organisateur, invités), facultatif
    owner: str | None = None         # compte OmniConf qui lance la réunion (propriétaire des fichiers)
    me_name: str | None = None       # son nom dans les comptes rendus
    as_me: bool = False              # Zoom : entrer avec le compte de l'utilisateur (sa session, ci-dessous)
    as_me_required: bool = False     # session expirée : True -> pas d'entrée ; False -> entrée en invité
    session: list[dict] | None = None  # cookies Zoom de l'utilisateur, chargés le temps de la réunion (jamais journalisés)
    camera_image: str | None = None  # image de la caméra « image » de ce compte (JPEG 1280×720 en base64), facultative
    manual: bool = False             # l'utilisateur entre lui-même (clics, clavier, via « Prendre la main") : l'assistant
                                     # ouvre le lien tel quel, ne clique rien, puis lance enregistrement et transcription
                                     # quand il voit la réunion (Teams depuis le 03/12/2026)

    def __repr__(self):              # la session n'apparaît dans aucun journal
        return f"JoinReq(url={self.url!r}, platform={self.platform!r}, owner={self.owner!r}, as_me={self.as_me})"
    __str__ = __repr__


class OpenReq(BaseModel):
    url: str
    owner: str | None = None
    me_name: str | None = None


class RecReq(BaseModel):
    title: str | None = None
    owner: str | None = None
    me_name: str | None = None


def _take(owner: str | None, me_name: str | None = None):
    """L'assistant est désormais utilisé par ce compte (s'il ne l'est pas déjà par un autre)."""
    if owner and not state.get("owner"):
        state.update(owner=owner, last_owner=owner, me_name=me_name or state.get("me_name"))


class Offer(BaseModel):
    sdp: str
    type: str
    listen_only: bool = False     # spectateur (réunion partagée) : son micro n'est jamais envoyé dans la réunion


class ViewersReq(BaseModel):
    viewers: list[str] = []


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/status", dependencies=[Depends(auth)])
async def status():
    return {**state, "name": NAME, "recording": recorder.active,
            "recording_file": recorder.file.name if recorder.active else None,
            "recording_since": recorder.started_at.isoformat() if recorder.active else None,
            "listeners": bridge.listeners, "transcript": transcriber.status(),
            "vnc_port": VNC_PORT, "lexicon": lexicon.load().version or None,
            "voiceprints": voiceprints.version(), "voiceprints_job": {"state": vp_job.get("state")} if vp_job else None,
            "session_out": bool(session_out), "imports": importer.status(), "features": FEATURES}


FEATURES = ["manual_join"]       # ce que sait faire cet assistant (le contrôle n'envoie « manual » qu'à ceux qui le savent)
MANUAL_NOTE = ("à vous : prenez la main sur l'écran de l'assistant et entrez dans la réunion vous-même ; enregistrement"
               " et transcription démarreront dès que vous y serez")


class LexiconBody(BaseModel):
    text: str


@app.get("/lexicon", dependencies=[Depends(auth)])
async def lexicon_get():
    lex = lexicon.load()
    return {"version": lex.version or None, "text": lex.text, "people": len(lex.people),
            "corrections": len(lex.corrections)}


# ----------------------------------------------------------------------------- empreintes vocales de référence
vp_job: dict = {}


class PrintsBody(BaseModel):
    prints: dict


class ExtractReq(BaseModel):
    names: list[str]
    owners: dict[str, str] = {}
    exclude: dict[str, list[str]] = {}      # voix refusées à l'écoute (par personne)
    refs: dict[str, list[float]] = {}       # empreintes validées (référence pour écarter les phrases parasites)
    negatives: dict[str, list] = {}         # extraits refusés à l'écoute : [[réunion, début]] par personne
    questions: bool = False                 # aussi les voix douteuses à faire confirmer (« Est-ce X ? »)
    recognize: bool = False                 # et nommer d'office les voix reconnues avec certitude (anciennes réunions)
    vetoes: dict[str, dict[str, list[str]]] = {}   # {réunion: {voix: [noms refusés à l'écoute]}}


@app.get("/voiceprints", dependencies=[Depends(auth)])
async def voiceprints_get():
    """Empreintes présentes sur l'assistant (noms et durées, sans les vecteurs)."""
    return {"version": voiceprints.version(),
            "people": {n: {"sec": p.get("sec"), "meetings": p.get("meetings"), "built_at": p.get("built_at")}
                       for n, p in voiceprints.load().items()}}


@app.put("/voiceprints", dependencies=[Depends(auth)])
async def voiceprints_put(body: PrintsBody):
    """Ensemble complet poussé par le contrôle (personnes consentantes seulement : les autres sont effacées)."""
    v = voiceprints.save(body.prints)
    log.info("empreintes vocales %s : %d personne(s)", v, len(voiceprints.load()))
    return {"version": v, "people": sorted(voiceprints.load())}


def _extract_low_priority(names, owners, exclude, refs, negatives, asks, rec=None, vetoes=None):
    try:   # priorité basse (fil de calcul seul) : une réunion qui démarre sur l'assistant reste prioritaire
        os.setpriority(os.PRIO_PROCESS, __import__("threading").get_native_id(), 15)
    except OSError:
        pass
    skip = set(importer.busy_stems()) | ({transcriber.base.name} if transcriber.active and transcriber.base else set())
    return voiceprints.extract(recorder.dir, names, owners, exclude, refs, negatives, asks, rec, skip, vetoes)


async def _vp_extract(names, owners, exclude, refs, negatives, questions, recognize=False, vetoes=None):
    asks = {} if questions else None
    rec = {} if questions and recognize else None
    try:
        res = await asyncio.to_thread(_extract_low_priority, names, owners, exclude, refs, negatives, asks, rec, vetoes)
        vp_job.update(result=res, questions=asks, recognized=rec, state="done")
        if rec:
            log.info("voix reconnues d'office : %s", {s: [a["name"] for a in L] for s, L in rec.items()})
    except Exception as e:
        log.warning("empreintes : %s", e)
        vp_job.update(state="error", error=str(e)[:300])
    vp_job["ended"] = time.time()


@app.post("/voiceprints/extract", dependencies=[Depends(auth)])
async def voiceprints_extract(req: ExtractReq):
    """Recherche (en tâche de fond) des voix candidates des personnes demandées sur les enregistrements de
    l'assistant : empreintes par voix et positions des extraits à écouter, pour validation dans l'IHM."""
    if vp_job.get("state") == "running":
        return {"state": "running"}
    if state["state"] not in ("idle",) or recorder.active or transcriber.active:
        raise HTTPException(409, "assistant occupé (réunion en cours)")
    names = [n for n in req.names if n.strip()][:200]
    vp_job.clear()
    vp_job.update(state="running", started=time.time(), names=names)
    asyncio.create_task(_vp_extract(names, req.owners, req.exclude, req.refs, req.negatives, req.questions,
                                    req.recognize, req.vetoes))
    return {"state": "running"}


class EmbedReq(BaseModel):
    meeting: str
    segs: list[list[float]]


@app.post("/voiceprints/embed", dependencies=[Depends(auth)])
async def voiceprints_embed(req: EmbedReq):
    """Empreinte de quelques passages d'une réunion (passage attribué à quelqu'un en répondant à « Qui parle ? »)."""
    media = recorder.dir / (os.path.basename(req.meeting) + ".mp4")
    if not media.exists():
        raise HTTPException(404, "réunion inconnue")
    if not req.segs or len(req.segs) > 20:
        raise HTTPException(400, "1 à 20 passages")
    segs = [(float(s[0]), float(s[1])) for s in req.segs]
    return {"vectors": await asyncio.to_thread(voiceprints.embed_segments, media, segs)}


@app.get("/voiceprints/extract", dependencies=[Depends(auth)])
async def voiceprints_extract_get():
    """État du calcul ; le résultat (empreintes par voix, extraits, questions) n'est rendu qu'une fois, puis oublié."""
    out = {k: vp_job.get(k) for k in ("state", "error", "started", "ended", "names")}
    if vp_job.get("state") == "done":
        out["result"] = vp_job.pop("result", None)
        out["questions"] = vp_job.pop("questions", None)
        out["recognized"] = vp_job.pop("recognized", None)
        vp_job["state"] = "fetched"
    return out


@app.put("/lexicon", dependencies=[Depends(auth)])
async def lexicon_put(body: LexiconBody):
    """Lexique poussé par le contrôle (modifié dans l'IHM) : pris en compte dès la phrase suivante."""
    if len(body.text) > 200_000:
        raise HTTPException(413, "lexique trop long")
    lex = lexicon.save(body.text)
    log.info("lexique %s : %d personnes, %d corrections", lex.version, len(lex.people), len(lex.corrections))
    return {"version": lex.version or None, "people": len(lex.people), "corrections": len(lex.corrections)}


async def _run_join(req: JoinReq, platform: str):
    global last_join
    zoom_note = None
    try:
        async with browser.lock:
            page = await browser.page()
            await page.bring_to_front()
            impl = PLATFORMS.get(platform)
            name = req.display_name or BOT_NAME
            global bot_name
            bot_name = name
            browser.camera.set(req.camera_image, name)   # éteinte ; disponible une fois l'entrée confirmée
            recognized = True
            if req.manual:    # entrée faite par l'utilisateur : le lien tel quel, aucun clic, aucune saisie
                await page.goto(req.url, wait_until="domcontentloaded", timeout=45000)
            elif impl is None:  # autre plateforme : on ouvre la page, finir à la main via l'écran distant
                await page.goto(req.url, wait_until="domcontentloaded", timeout=45000)
            elif platform == "zoom":
                as_me = False
                if req.as_me and req.session:          # session Zoom de l'utilisateur, le temps de la réunion
                    await browser.zoom_load(req.session)
                    state.update(session_of=req.owner, session_kind="meeting")
                    as_me = await browser.zoom_signed_in()
                    if not as_me:
                        await _zoom_release(export=False)
                        _session_report(req.owner, "meeting", None)
                        if req.as_me_required:
                            raise SessionExpired("votre session Zoom a expiré : reconnectez-vous (Réglages > Votre compte"
                                                 " Zoom), ou décochez « avec mon compte »")
                        zoom_note = "session Zoom expirée : entrée en invité"
                else:
                    await browser.zoom_clear()          # jamais la session d'un autre
                recognized = await impl.join(page, req.url, name, set_state, req.passcode, as_me=as_me)
            elif platform == "web":
                recognized = await impl.join(page, req.url, name, set_state, req.passcode)
            else:
                await impl.join(page, req.url, name, set_state)
        if req.manual:
            last_join = (req, platform)       # le chien de garde lance la suite quand la réunion apparaît
            set_state("joining", note=MANUAL_NOTE)
            log.info("entrée à la main : lien ouvert, rien n'est cliqué ; en attente de l'utilisateur")
            return
        note = None
        if platform == "web" and not recognized:
            note = "entrée automatique non confirmée : vérifiez via « Écran » (enregistrement lancé)"
        elif impl is None:
            note = "page ouverte : rejoignez à la main via « Écran » (enregistrement lancé)"
        await _after_join(req, platform, note or zoom_note)
    except asyncio.CancelledError:
        raise
    except AccountBusy as e:          # compte utilisé ailleurs, ou session expirée : on sort sans rien toucher
        log.warning("entrée Zoom avec le compte de l'utilisateur : %s", e)
        browser.camera.reset()
        await browser.blank()
        await _zoom_release(export=False)
        set_state("error", error=str(e)[:300])
    except Exception as e:
        log.exception("join failed")
        await _join_debug(str(e))
        # on garde la page ouverte : l'utilisateur peut terminer à la main via noVNC ; le chien de garde
        # lance alors l'enregistrement et la transcription demandés (voir _watchdog)
        last_join = (req, platform)
        set_state("error", error=str(e)[:300])


async def _after_join(req: JoinReq, platform: str, note: str | None = None, late: dict | None = None):
    """Dans la réunion : enregistrement et transcription demandés au départ.
    `late` : entrée terminée à la main après un échec (le début de la réunion manque, signalé dans le CR)."""
    set_state("in_meeting", note=note, error=None)
    meta = {"platform": platform, "url": req.url, "worker": NAME, "site": _site(req.url, platform), **_live_share_meta()}
    if req.owner:
        meta["owner"] = req.owner
    if late:
        meta["late_start"] = late
    if req.calendar:
        meta["calendar"] = req.calendar
    if req.record and not recorder.active:
        await recorder.start(req.title or _site(req.url, platform), meta)
    if req.transcribe and transcriber.enabled:
        await _start_transcript(req.title or _site(req.url, platform), meta)
    _note_meeting_files()


async def _join_debug(error: str):
    """Entrée échouée : capture d'écran et boutons visibles, pour comprendre (plateformes qui changent)."""
    try:
        page = await browser.page()
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        d = recorder.dir / "debug"
        d.mkdir(exist_ok=True)
        await page.screenshot(path=str(d / f"{stamp}_join-error.png"))
        btns = []
        for fr in page.frames:
            try:
                btns += await fr.evaluate("""() => [...document.querySelectorAll('button,[role=button],input')]
                    .filter(b => b.offsetParent).slice(0, 80)
                    .map(b => [(b.getAttribute('data-tid') || b.id || ''), (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().slice(0, 60), b.disabled || false])""")
            except Exception:
                pass
        (d / f"{stamp}_join-error.json").write_text(json.dumps(
            {"error": error, "url": page.url, "buttons": btns}, ensure_ascii=False, indent=1))
        for old in sorted(d.glob("*_join-error.*"))[:-20]:   # on garde les 10 derniers échecs
            old.unlink(missing_ok=True)
    except Exception as e:
        log.warning("capture de l'échec d'entrée : %s", e)


async def _start_transcript(title: str, meta: dict):
    """Démarre la transcription ; fichiers à côté du MP4 en cours (mêmes horodatages que la vidéo)."""
    if transcriber.active:
        return
    try:
        if recorder.active:
            base, t0 = recorder.file.with_suffix(""), recorder.started_at.timestamp()
        else:
            now = dt.datetime.now().astimezone()
            base, t0 = recorder.dir / f"{now:%Y%m%d-%H%M%S}_{_slug(title)}", now.timestamp()
        await transcriber.start(base, t0, {**meta, "title": title}, bot_names=(clean_name(bot_name), BOT_NAME),
                                me_name=_me_name())
        _start_speaker_loop()
    except Exception as e:
        log.warning("transcription non démarrée : %s", e)
        transcriber.last_error = str(e)[:200]


def _me_name() -> str:
    """Nom de l'utilisateur dans les comptes rendus : « Prénom NOM - Société » -> « Prénom NOM »."""
    if state.get("me_name"):          # nom du compte OmniConf qui a lancé la réunion
        return state["me_name"]
    if os.environ.get("TRANSCRIPT_ME_NAME"):
        return os.environ["TRANSCRIPT_ME_NAME"]
    n = re.sub(r"\s*(\(.*\)|[-–|].*)$", "", clean_name(bot_name or "")).strip()
    # « Camille DURAND » -> « Camille Durand » : mots en capitales remis en casse de nom propre
    return " ".join("-".join(x.capitalize() for x in w.split("-")) if w.isupper() and len(w) > 1 else w
                    for w in n.split()) or "Moi"


# ----------------------------------------------------------------------------- compte rendu final
def _launch_report(stem: str | None, force: bool = False):
    if not stem or not transcriber.enabled or (not REPORT_AUTO and not force):
        return False
    job = reports.get(stem)
    if job and job["state"] == "running":
        return False
    reports[stem] = {"state": "running", "step": "préparation", "started": time.time(), "error": None}
    asyncio.create_task(_report_job(stem))
    return True


async def _report_job(stem: str):
    job = reports[stem]
    try:
        p = recorder.dir / (stem + ".transcript.json")
        doc = json.loads(p.read_text())
        words = sum(len(x["text"].split()) for x in analyst.paragraphs(doc))
        if words < 30:
            job.update(state="skipped", step=None, error="réunion trop courte pour un compte rendu")
            return
        doc = await _reidentify(stem, doc, job)
        rep = await analyst.build_report(transcriber.llm, doc, lambda st: job.update(step=st),
                                         ai=ai_for((doc.get("meta") or {}).get("owner")))
        rep["id"] = f"{NAME}:{stem}"
        (recorder.dir / (stem + ".report.json")).write_text(json.dumps(rep, ensure_ascii=False, indent=1))
        job.update(state="done", step=None, secs=rep["secs"])
        log.info("compte rendu %s : %d s", stem, rep["secs"])
    except Exception as e:
        log.exception("compte rendu %s", stem)
        job.update(state="error", step=None, error=str(e)[:300])


async def _reidentify(stem: str, doc: dict, job: dict) -> dict:
    """Voix recalculées sur toute la réunion (une fois par réunion), avant le compte rendu."""
    media = recorder.dir / (stem + ".mp4")
    if not reid.ENABLED or (doc.get("reid") or {}).get("version") or not media.exists() or not os.path.exists(reid.MODEL):
        return doc
    p = recorder.dir / (stem + ".transcript.json")
    backup = recorder.dir / (stem + ".transcript.avant-reid.json")
    job.update(step="ré-identification des voix")
    try:
        if not backup.exists():
            backup.write_text(p.read_text())
        info = await asyncio.to_thread(reid.reidentify, doc, media)
        if info.get("skipped"):
            log.info("ré-identification %s : %s", stem, info["skipped"])
            return json.loads(p.read_text())
        doc["reid"] = info
        save_doc(recorder.dir / stem, doc)
        log.info("ré-identification %s : %d voix -> %d", stem, info["voix_avant"], info["voix_apres"])
        return doc
    except Exception as e:
        log.warning("ré-identification %s : %s", stem, e)
        return json.loads(p.read_text())        # transcription d'origine, intacte


def _start_speaker_loop():
    global speaker_task
    if speaker_task and not speaker_task.done():
        return
    speaker_task = asyncio.create_task(_speaker_loop())


async def _speaker_loop():
    """Relève ~4 fois/s l'orateur actif affiché par la plateforme (pour nommer les voix)."""
    last_dbg, shots, last_roster = time.time(), [], 0.0
    while transcriber.active:
        try:
            if state["state"] == "in_meeting" and browser.ctx:
                page = await browser.page()
                transcriber.ui_sample(await active_speakers(page))
                if time.time() - last_roster > 10:   # participants visibles (vignettes, liste)
                    last_roster = time.time()
                    transcriber.participants_sample(await visible_participants(page))
                # Des participants parlent mais aucun nom n'est relevé (interface de la plateforme
                # changée ?) : instantanés des éléments « parole » de la page, gardés à côté de la
                # réunion (<stem>.speakerdebug.json) pour adapter SPEAKER_JS
                if time.time() - last_dbg > 30 and len(shots) < 6 and not transcriber.diar.ui_active \
                        and transcriber.meeting_speech_since(20):
                    last_dbg = time.time()
                    shots.append({"at": dt.datetime.now().astimezone().isoformat(), "url": page.url[:200],
                                  **await _speaker_candidates(page)})
                    transcriber.save_extra("speakerdebug", {"platform": state["platform"], "snapshots": shots})
        except Exception as e:
            log.debug("speaker probe: %s", e)
        await asyncio.sleep(0.25)


async def _speaker_candidates(page) -> dict:
    cands = []
    for f in page.frames:
        try:
            cands += [{"frame": f.url[:80], **c} for c in await f.evaluate(SPEAKER_DEBUG_JS)]
        except Exception:
            pass
    return {"active": await active_speakers(page), "candidates": cands[:80]}


def _site(url: str, platform: str) -> str:
    if platform in ("teams", "zoom"):
        return platform
    host = urlparse(url).hostname or platform or "web"
    return host[4:] if host.startswith("www.") else host


async def _watchdog():
    """Détecte la fin de réunion (bouton Quitter disparu), la durée max, et l'entrée terminée à la main."""
    global last_join
    missing = 0
    seen = False  # pour « Autre » : on ne conclut à la fin que si la barre de réunion a été reconnue
    while True:
        await asyncio.sleep(5)
        if state["auto_leave_at"] and dt.datetime.now().astimezone() >= dt.datetime.fromisoformat(state["auto_leave_at"]):
            log.info("durée max atteinte")
            await _leave()
            return
        impl = PLATFORMS.get(state["platform"] or "")
        manual = bool(last_join and last_join[0].manual and state["state"] == "joining")
        if (state["state"] == "error" or manual) and impl is not None and last_join and not browser.lock.locked():
            # entrée faite par l'utilisateur via « Prendre la main » (prévue, ou après un échec de l'entrée
            # automatique) : dès que la réunion apparaît, on reprend comme si l'assistant était entré seul
            try:
                page = await browser.page()
                ok = await (entered(page, impl) if manual else impl.in_meeting(page))
            except Exception:
                ok = False
            if ok:
                req, platform = last_join
                last_join = None
                if manual:
                    log.info("entrée à la main faite par l'utilisateur : enregistrement et transcription lancés")
                    await _after_join(req, platform)
                else:
                    log.info("entrée terminée à la main : enregistrement et transcription lancés")
                    await _after_join(req, platform, note="entrée terminée à la main : enregistrement et transcription lancés",
                                      late={"why": "entrée automatique échouée, terminée à la main",
                                            "at": dt.datetime.now().astimezone().isoformat()})
            continue
        if state["state"] != "in_meeting" or impl is None or browser.lock.locked():
            continue
        try:
            ok = await impl.in_meeting(await browser.page())
        except Exception:
            ok = False
        if ok and not seen:
            seen = True
            if state.get("note"):
                set_state("in_meeting", note=None)
            try:                      # caméra « image » : proposée (éteinte) dans la réunion, l'utilisateur l'allume
                await browser.camera.make_ready(await browser.page())
            except Exception as e:
                log.warning("caméra « image » : %s", e)
        missing = 0 if ok else missing + 1
        if seen and missing >= 6:  # ~30 s sans barre d'outils de réunion
            log.info("réunion terminée (détectée)")
            await _leave(click=False)
            return


@app.post("/meeting/join", dependencies=[Depends(auth)])
async def join(req: JoinReq):
    global join_task, watch_task, last_join
    if state["state"] in ("joining", "lobby", "in_meeting"):
        raise HTTPException(409, f"worker occupé ({state['state']})")
    req.url = unwrap_url(req.url)   # lien safelinks / redirection Google : on rejoint le vrai lien
    platform = req.platform if req.platform in ("teams", "zoom", "web", "open") else detect_platform(req.url)
    leave_at = None
    if req.duration_min:
        leave_at = (dt.datetime.now().astimezone() + dt.timedelta(minutes=req.duration_min)).isoformat()
    last_join = None
    set_state("joining", platform=platform, url=req.url, title=req.title, error=None, note=None, joined_at=_now_iso(),
              auto_leave_at=leave_at, owner=req.owner, last_owner=req.owner or state.get("last_owner"),
              me_name=req.me_name)
    join_task = asyncio.create_task(_run_join(req, platform))
    if watch_task:
        watch_task.cancel()
    watch_task = asyncio.create_task(_watchdog())
    return await status()


async def _leave(click: bool = True):
    global join_task, last_join
    last_join = None
    if join_task and not join_task.done():
        join_task.cancel()
    set_state("leaving")
    await recorder.stop()
    _launch_report(await transcriber.stop())
    impl = PLATFORMS.get(state["platform"] or "")
    if click and impl and browser.ctx:
        try:
            await impl.leave(await browser.page())
            await asyncio.sleep(1)
        except Exception:
            pass
    browser.camera.reset()
    await browser.blank()
    await _zoom_release()
    set_state("idle", platform=None, url=None, title=None, auto_leave_at=None, error=None, note=None, owner=None)


@app.post("/meeting/leave", dependencies=[Depends(auth)])
async def leave():
    if watch_task:
        watch_task.cancel()
    await _leave()
    return await status()


class ExtendReq(BaseModel):
    minutes: int


EXTEND_MAX = dt.timedelta(hours=12)   # le départ automatique n'est jamais repoussé à plus de 12 h d'ici


@app.post("/meeting/extend", dependencies=[Depends(auth)])
async def extend(req: ExtendReq):
    """Repousse le départ automatique de la réunion en cours (« Prolonger ») de N minutes, à partir de l'heure
    prévue (ou de maintenant si elle vient de passer) ; sans effet sur une réunion sans départ automatique."""
    if state["state"] not in ("joining", "lobby", "in_meeting") or not state["auto_leave_at"]:
        raise HTTPException(409, "pas de départ automatique prévu")
    if not 1 <= req.minutes <= 720:
        raise HTTPException(400, "durée invalide")
    now = dt.datetime.now().astimezone()
    new = min(max(dt.datetime.fromisoformat(state["auto_leave_at"]), now) + dt.timedelta(minutes=req.minutes),
              now + EXTEND_MAX)
    state["auto_leave_at"] = new.isoformat()
    log.info("départ automatique repoussé à %s (+%d min)", new.strftime("%H:%M"), req.minutes)
    return await status()


@app.post("/meeting/mute", dependencies=[Depends(auth)])
async def mute():
    """Bascule le micro dans la réunion (raccourci clavier de la plateforme)."""
    impl = PLATFORMS.get(state["platform"] or "")
    if not impl:
        raise HTTPException(400, "pas de réunion")
    await impl.toggle_mute(await browser.page())
    return {"ok": True}


@app.post("/browser/open", dependencies=[Depends(auth)])
async def open_url(req: OpenReq):
    """Ouvre une URL (ex: se connecter une fois à un compte Teams, la session est conservée ; Zoom : Réglages >
    Votre compte Zoom, la session de chacun n'est chargée que pour ses réunions)."""
    if state["state"] in ("joining", "lobby", "in_meeting"):
        raise HTTPException(409, "réunion en cours")
    if state.get("session_of") and state["session_of"] != req.owner:
        raise HTTPException(409, "session Zoom d'un autre compte chargée")
    browser.camera.reset()           # page ouverte à la main : pas de caméra « image »
    await browser.goto(req.url)
    _take(req.owner, req.me_name)
    set_state("manual", platform=None, url=req.url, joined_at=_now_iso())
    return await status()


session_out: dict = {}    # session Zoom rendue en fin de réunion (rafraîchie par Zoom), en attente du contrôle


def _session_report(owner: str | None, kind: str, cookies: list | None):
    session_out.clear()
    if owner:
        session_out.update(owner=owner, kind=kind, cookies=cookies, expired=cookies is None,
                           at=dt.datetime.now().astimezone().isoformat(timespec="seconds"))


async def _zoom_release(export: bool = True):
    """Fin d'une réunion (ou d'une connexion) avec la session Zoom d'un utilisateur : la session, telle que Zoom l'a
    rafraîchie, est rendue au contrôle (`/zoom/session/out`), puis retirée du navigateur."""
    who, kind = state.get("session_of"), state.get("session_kind") or "meeting"
    if not who:
        return
    try:
        if export:
            signed = await browser.zoom_signed_in()
            _session_report(who, kind, await browser.zoom_cookies() if signed else None)
    except Exception as e:
        log.warning("session Zoom en fin de réunion : %s", e)
    finally:
        await browser.zoom_clear()
        state.update(session_of=None, session_kind=None)
        log.info("session Zoom de %s retirée du navigateur", who)


class CaptureReq(BaseModel):
    owner: str
    me_name: str | None = None


@app.post("/zoom/capture/start", dependencies=[Depends(auth)])
async def zoom_capture_start(req: CaptureReq):
    """Page de connexion Zoom ouverte pour un utilisateur, qui s'y connecte lui-même par l'écran distant (lui seul y
    a accès) ; « finish » rend sa session au contrôle et la retire du navigateur."""
    if state["state"] in ("joining", "lobby", "in_meeting", "leaving") or recorder.active:
        raise HTTPException(409, "assistant en réunion")
    if state.get("session_of") and state["session_of"] != req.owner:
        raise HTTPException(409, "session Zoom d'un autre compte chargée")
    async with browser.lock:
        await browser.zoom_clear()
        state.update(session_of=req.owner, session_kind="capture")
        await browser.goto("https://zoom.us/signin")
    _take(req.owner, req.me_name)
    set_state("manual", platform=None, url="https://zoom.us/signin", error=None, joined_at=_now_iso())
    return await status()


@app.post("/zoom/capture/finish", dependencies=[Depends(auth)])
async def zoom_capture_finish(req: CaptureReq):
    if state.get("session_of") != req.owner or state.get("session_kind") != "capture":
        raise HTTPException(409, "pas de connexion Zoom en cours pour ce compte sur cet assistant")
    async with browser.lock:
        if not await browser.zoom_signed_in():
            return {"signed_in": False}
        cookies = await browser.zoom_cookies()
        await browser.zoom_clear()
        state.update(session_of=None, session_kind=None)
        await browser.blank()
    set_state("idle", platform=None, url=None, error=None, owner=None)
    log.info("session Zoom de %s rendue au contrôle et retirée du navigateur", req.owner)
    return {"signed_in": True, "cookies": cookies}


@app.post("/zoom/capture/cancel", dependencies=[Depends(auth)])
async def zoom_capture_cancel(req: CaptureReq):
    if state.get("session_of") != req.owner or state.get("session_kind") != "capture":
        raise HTTPException(409, "pas de connexion Zoom en cours pour ce compte sur cet assistant")
    await _zoom_release(export=False)
    await browser.blank()
    set_state("idle", platform=None, url=None, error=None, owner=None)
    return await status()


@app.get("/zoom/session/out", dependencies=[Depends(auth)])
async def zoom_session_out():
    """Session rendue en fin de réunion (une seule fois, puis oubliée)."""
    out = dict(session_out)
    session_out.clear()
    return out


@app.post("/browser/reset", dependencies=[Depends(auth)])
async def reset():
    browser.camera.reset()
    await browser.blank()
    await _zoom_release()
    if state["state"] in ("manual", "error"):
        set_state("idle", platform=None, url=None, error=None, owner=None)
    return await status()


@app.post("/recording/start", dependencies=[Depends(auth)])
async def rec_start(req: RecReq):
    _take(req.owner, req.me_name)
    name = await recorder.start(req.title or state["title"] or state["platform"] or "enregistrement",
                                {"platform": state["platform"], "url": state["url"], "worker": NAME, **_live_share_meta(),
                                 **({"owner": state["owner"]} if state.get("owner") else {})})
    _note_meeting_files()
    return {"file": name}


@app.post("/recording/stop", dependencies=[Depends(auth)])
async def rec_stop():
    return {"file": await recorder.stop()}


class TransReq(BaseModel):
    title: str | None = None
    owner: str | None = None
    me_name: str | None = None


@app.post("/transcript/start", dependencies=[Depends(auth)])
async def transcript_start(req: TransReq):
    if not transcriber.enabled:
        raise HTTPException(400, "clé OVH AI Endpoints non configurée sur ce worker")
    _take(req.owner, req.me_name)
    await _start_transcript(req.title or state["title"] or _site(state["url"] or "", state["platform"] or "web"),
                            {"platform": state["platform"], "url": state["url"], "worker": NAME, **_live_share_meta(),
                             **({"owner": state["owner"]} if state.get("owner") else {})})
    _note_meeting_files()
    return transcriber.status()


@app.post("/transcript/stop", dependencies=[Depends(auth)])
async def transcript_stop():
    _launch_report(await transcriber.stop())
    return transcriber.status()


@app.post("/transcript/analyze", dependencies=[Depends(auth)])
async def transcript_analyze():
    """Point d'étape immédiat (sinon automatique toutes les ANALYSIS_EVERY secondes)."""
    if not transcriber.active:
        raise HTTPException(400, "pas de transcription en cours")
    if not transcriber.maybe_analyze(force=True) and not transcriber.analysis["running"]:
        raise HTTPException(400, "rien de nouveau à analyser pour l'instant")
    return transcriber.analysis_status()


@app.get("/transcript/analysis", dependencies=[Depends(auth)])
async def transcript_analysis():
    return transcriber.analysis_doc()


def _report_paths(name: str):
    stem = recorder.stem(name)
    return stem, recorder.dir / (stem + ".transcript.json"), recorder.dir / (stem + ".report.json")


@app.get("/recordings/{name}/report", dependencies=[Depends(auth)])
async def recording_report(name: str, fmt: str = "json", variant: str = "travail"):
    """fmt=json|md|docx ; variant=travail (complet) ou diffusion (sans intervenants, réserves ni méthode)."""
    variant = variant if variant in analyst.VARIANTS else "travail"
    stem, tp, rp = _report_paths(name)
    if not tp.exists():
        raise HTTPException(404, "pas de transcription")
    doc = json.loads(tp.read_text())
    rep = json.loads(rp.read_text()) if rp.exists() else None
    if fmt == "json":
        return {"report": rep, "job": reports.get(stem), "speakers": doc.get("speakers"),
                "labels": analyst.report_labels(rep, doc) if rep else None,
                "me_name": analyst.me_label(doc), "meta": doc.get("meta"),
                "analysis": doc.get("analysis"), "live": transcriber.active and transcriber.base and transcriber.base.name == stem}
    if not rep:
        raise HTTPException(404, "pas de compte rendu")
    if fmt == "md":
        return Response(analyst.report_markdown(rep, doc, variant), media_type="text/markdown; charset=utf-8")
    if fmt == "docx":
        data = await asyncio.to_thread(analyst.report_docx, rep, doc, variant)
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    raise HTTPException(400, "format inconnu")


@app.post("/recordings/{name}/report", dependencies=[Depends(auth)])
async def recording_report_build(name: str):
    """(Re)génère le compte rendu, par ex. après avoir renommé les intervenants ou si la génération a échoué."""
    stem, tp, _ = _report_paths(name)
    if not tp.exists():
        raise HTTPException(404, "pas de transcription")
    if transcriber.active and transcriber.base and transcriber.base.name == stem:
        raise HTTPException(409, "transcription en cours : le compte rendu sera généré à la fin de la réunion")
    ij = importer.for_stem(stem)
    if ij and ij["stage"] in ("attente", "conversion", "transcription"):
        raise HTTPException(409, "transcription après coup en cours : le compte rendu suivra")
    if not _launch_report(stem, force=True):
        raise HTTPException(409, "compte rendu déjà en cours de génération")
    return reports[stem]


class SpeakerReq(BaseModel):
    id: str
    name: str | None = None
    via: str | None = None       # « question » : nom donné en répondant à « Est-ce X ? » (voix confirmée)
    expect: list[float] | None = None   # passages écoutés (début, s) qui doivent appartenir à cette voix


@app.post("/transcript/speakers", dependencies=[Depends(auth)])
async def transcript_rename_live(req: SpeakerReq):
    if not transcriber.rename_speaker(req.id, req.name):
        raise HTTPException(404, "intervenant inconnu")
    return {"ok": True, "speakers": transcriber.labels()}


@app.patch("/recordings/{name}/speakers", dependencies=[Depends(auth)])
async def recording_rename_speaker(name: str, req: SpeakerReq):
    """Renomme un intervenant d'une transcription (en cours ou terminée)."""
    if transcriber.active and transcriber.base and recorder.stem(name) == transcriber.base.name:
        return await transcript_rename_live(req)
    p = recorder.transcript_path(name, "json")
    if not p:
        raise HTTPException(404, "pas de transcription")
    doc = json.loads(p.read_text())
    if req.expect and req.name:
        # question calculée avant une nouvelle transcription : le même numéro peut désigner une autre voix
        raw = [r for r in doc.get("raw") or [] if r.get("spk") == req.id]
        hit = sum(any(r["t"] - 0.5 <= t <= (r.get("te") or r["t"]) + 0.5 for r in raw) for t in req.expect)
        if hit * 2 < len(req.expect):
            raise HTTPException(409, "voix changée depuis la question (transcription refaite)")
    if not rename_in_doc(doc, req.id, req.name, req.via):
        raise HTTPException(404, "intervenant inconnu")
    if (transcriber.base and recorder.stem(name) == transcriber.base.name and req.id in transcriber.diar.spk
            and not doc.get("reid")):
        # réunion qui vient de finir, voix pas encore recalculées : état mémoire = fichier (après la ré-identification,
        # le fichier a d'autres voix S1… : c'est lui qu'on modifie, la mémoire de la réunion n'est plus à jour)
        transcriber.rename_speaker(req.id, req.name)
        return {"ok": True, "speakers": transcriber.labels()}
    save_doc(p.parent / recorder.stem(p.name), doc)
    return {"ok": True, "speakers": doc["speakers"]}


@app.get("/debug/speakers", dependencies=[Depends(auth)])
async def debug_speakers():
    """Diagnostic : ce que voit la détection d'orateur actif dans la page de réunion."""
    page = await browser.page()
    cands = []
    for f in page.frames:
        try:
            cands += [{"frame": f.url[:80], **c} for c in await f.evaluate(SPEAKER_DEBUG_JS)]
        except Exception:
            pass
    return {"active": await active_speakers(page), "candidates": cands[:80],
            "recent": transcriber.diar.ui[-20:], "speakers": transcriber.labels()}


@app.get("/transcript/slides", dependencies=[Depends(auth)])
async def transcript_slides(after: int = 0):
    """Diapositives lues à l'écran pendant la réunion en cours (après les `after` premières)."""
    return transcriber.slides_after(max(0, after))


@app.get("/slides/{stem}/{n}", dependencies=[Depends(auth)])
async def slide_image(stem: str, n: int):
    p = recorder.dir / f"{os.path.basename(stem)}.slide-{n:03d}.jpg"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


async def _slides_job(stem: str):
    """Lit après coup les diapositives d'une réunion enregistrée (images de la vidéo)."""
    job = slides_jobs[stem]
    try:
        mp4, tp = recorder.dir / (stem + ".mp4"), recorder.dir / (stem + ".transcript.json")
        rmeta_p = recorder.dir / (stem + ".mp4.json")
        rmeta = json.loads(rmeta_p.read_text()) if rmeta_p.exists() else {}
        try:
            rec_t0 = dt.datetime.fromisoformat(rmeta["started_at"]).timestamp()
        except (KeyError, ValueError):
            rec_t0 = mp4.stat().st_mtime
        doc = json.loads(tp.read_text()) if tp.exists() else None
        offset = (doc.get("t0") or rec_t0) - rec_t0 if doc else 0.0   # temps vidéo -> temps transcription
        dur = recorder._duration(rmeta, False) or 0
        for old in recorder.dir.glob(f"{stem}.slide-*.jpg"):
            old.unlink(missing_ok=True)
        found: list = []
        reader = slides_mod.SlideReader(transcriber.http, AI_API, recorder.dir / stem, found,
                                        on_change=lambda: job.update(n=len(found)))
        await reader.from_video(mp4, offset, progress=lambda tv: job.update(
            step=f"{int(tv // 60)} min" + (f" sur {int(dur // 60)}" if dur else "")))
        doc = json.loads(tp.read_text()) if tp.exists() else {   # relu : renommages faits entre-temps
            "meta": {k: rmeta.get(k) for k in ("title", "platform", "url", "site", "started_at", "ended_at")},
            "t0": rec_t0, "speakers": {}, "paragraphs": [], "raw": []}
        doc["slides"] = found
        save_doc(recorder.dir / stem, doc)
        job.update(state="done", step=None, n=len(found), error=reader.error if not found else None)
        log.info("diapositives %s : %d", stem, len(found))
    except Exception as e:
        log.exception("diapositives %s", stem)
        job.update(state="error", step=None, error=str(e)[:300])


@app.post("/recordings/{name}/slides", dependencies=[Depends(auth)])
async def recording_slides(name: str):
    """(Re)lit les diapositives d'un enregistrement ; ensuite, régénérer le compte rendu pour en tenir compte."""
    stem = recorder.stem(name)
    if not (recorder.dir / (stem + ".mp4")).exists():
        raise HTTPException(404, "pas de vidéo")
    if not transcriber.enabled:
        raise HTTPException(400, "clé OVH AI Endpoints absente")
    if transcriber.active and transcriber.base and transcriber.base.name == stem:
        raise HTTPException(409, "réunion en cours : les diapositives sont déjà lues en direct")
    if (slides_jobs.get(stem) or {}).get("state") == "running":
        raise HTTPException(409, "lecture des diapositives déjà en cours")
    slides_jobs[stem] = {"state": "running", "step": "démarrage", "n": 0, "error": None, "started": time.time()}
    asyncio.create_task(_slides_job(stem))
    return slides_jobs[stem]


# ----------------------------------------------------------------------------- audio d'un passage
@app.get("/recordings/{name}/audio", dependencies=[Depends(auth)])
async def recording_audio(name: str, start: float = 0.0, end: float | None = None, fmt: str = "mp3"):
    """Audio de la réunion (son de la réunion + micro de l'IHM), en mono 16 kHz : tout ou un passage.
    `start`/`end` sont en secondes depuis le début de la vidéo."""
    p = recorder.path(recorder.stem(name) + ".mp4")
    if not p:
        raise HTTPException(404, "pas de vidéo")
    if fmt not in ("mp3", "wav"):
        raise HTTPException(400, "format : mp3 ou wav")
    cmd = ["ffmpeg", "-loglevel", "error", "-nostdin"]
    if start > 0:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += ["-i", str(p)]
    if end is not None and end > start:
        cmd += ["-t", f"{end - start:.2f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000"]
    cmd += ["-c:a", "libmp3lame", "-b:a", "48k", "-f", "mp3"] if fmt == "mp3" else ["-c:a", "pcm_s16le", "-f", "wav"]
    proc = await asyncio.create_subprocess_exec(*cmd, "pipe:1", stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)

    async def body():
        try:
            while chunk := await proc.stdout.read(65536):
                yield chunk
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
    return StreamingResponse(body(), media_type="audio/mpeg" if fmt == "mp3" else "audio/wav")


# ----------------------------------------------------------------------------- compte rendu final (déposé par Claude)
class FinalCR(BaseModel):
    markdown: str
    pdf_b64: str | None = None
    author: str | None = None


def _final_paths(name: str):
    stem = recorder.stem(name)
    return recorder.dir / f"{stem}.cr-final.md", recorder.dir / f"{stem}.cr-final.pdf", recorder.dir / f"{stem}.cr-final.json"


@app.put("/recordings/{name}/final", dependencies=[Depends(auth)])
async def recording_final_put(name: str, req: FinalCR):
    stem = recorder.stem(name)
    if not (recorder.dir / (stem + ".mp4")).exists() and not (recorder.dir / (stem + ".transcript.json")).exists():
        raise HTTPException(404, "réunion inconnue")
    md, pdf, info = _final_paths(name)
    data = None
    if req.pdf_b64:   # vérifié avant d'écrire quoi que ce soit
        import base64
        import binascii
        try:
            data = base64.b64decode(req.pdf_b64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(400, "PDF : base64 invalide")
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "le fichier joint n'est pas un PDF")
    md.write_text(req.markdown)
    if data:
        pdf.write_bytes(data)
    else:
        pdf.unlink(missing_ok=True)
    meta = {"at": dt.datetime.now().astimezone().isoformat(), "author": req.author, "md_chars": len(req.markdown),
            "pdf_bytes": pdf.stat().st_size if pdf.exists() else None}
    info.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    return meta


@app.get("/recordings/{name}/final", dependencies=[Depends(auth)])
async def recording_final_get(name: str, fmt: str = "json"):
    md, pdf, info = _final_paths(name)
    if fmt == "md" and md.exists():
        return Response(md.read_text(), media_type="text/markdown; charset=utf-8")
    if fmt == "pdf" and pdf.exists():
        return FileResponse(pdf, media_type="application/pdf")
    if fmt == "json" and info.exists():
        return json.loads(info.read_text())
    raise HTTPException(404, "pas de compte rendu final")


@app.get("/transcript", dependencies=[Depends(auth)])
async def transcript_live(after: int = 0):
    """Transcription en direct : paragraphes mis en forme après `after` + lignes brutes en attente."""
    return transcriber.snapshot(max(0, after))


@app.get("/recordings/{name}/transcript", dependencies=[Depends(auth)])
async def recording_transcript(name: str, fmt: str = "json"):
    p = recorder.transcript_path(name, "json")
    if not p:
        raise HTTPException(404, "pas de transcription")
    doc = json.loads(p.read_text())
    if fmt == "md":
        return Response(to_markdown(doc), media_type="text/markdown; charset=utf-8")
    return doc


_cr_titles: dict[str, tuple[float, str | None]] = {}


def _cr_title(p) -> str | None:
    """Titre du compte rendu (pour des listes plus parlantes que « teams » ou « zoom ») ; mis en cache."""
    try:
        mt = p.stat().st_mtime
    except FileNotFoundError:
        return None
    c = _cr_titles.get(p.name)
    if not c or c[0] != mt:
        try:
            c = (mt, (json.loads(p.read_text()).get("cr") or {}).get("titre"))
        except (ValueError, OSError):
            c = (mt, None)
        _cr_titles[p.name] = c
    return c[1]


@app.get("/recordings", dependencies=[Depends(auth)])
async def recordings():
    items = recorder.list()
    for x in items:
        stem = recorder.stem(x["name"])
        x["report"] = (recorder.dir / (stem + ".report.json")).exists()
        x["cr_title"] = _cr_title(recorder.dir / (stem + ".report.json")) if x["report"] else None
        x["final_cr"] = (recorder.dir / (stem + ".cr-final.json")).exists()
        x["report_job"] = reports.get(stem)
        x["slides_job"] = slides_jobs.get(stem)
        x["import_job"] = importer.public(importer.for_stem(stem))
    return items


@app.get("/recordings/{name}", dependencies=[Depends(auth)])
async def recording_file(name: str):
    p = recorder.path(name)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, media_type="video/mp4", filename=p.name)


@app.get("/recordings/{name}/thumb", dependencies=[Depends(auth)])
async def recording_thumb(name: str):
    t = await recorder.thumbnail(name)
    if not t:
        raise HTTPException(404)
    return FileResponse(t, media_type="image/jpeg", headers={"Cache-Control": "max-age=300"})


class RenameReq(BaseModel):
    title: str


class MetaReq(BaseModel):
    owner: str | None = None
    shared_with: list[str] | None = None


@app.patch("/recordings/{name}/meta", dependencies=[Depends(auth)])
async def recording_meta(name: str, req: MetaReq):
    """Propriétaire et partage d'une réunion (décidés par le contrôle, qui vérifie les droits)."""
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    if "shared_with" in fields:
        fields["shared_with"] = sorted({str(x).strip().lower() for x in fields["shared_with"] if str(x).strip()})[:50]
    if not fields or not _update_file_meta(recorder.stem(name), fields):
        raise HTTPException(404)
    return {"ok": True, **fields}


@app.patch("/recordings/{name}", dependencies=[Depends(auth)])
async def recording_rename(name: str, req: RenameReq):
    if not recorder.rename(name, req.title.strip()[:200]):
        raise HTTPException(404)
    return {"ok": True}


@app.get("/disk", dependencies=[Depends(auth)])
async def disk():
    u = shutil.disk_usage(recorder.dir)
    return {"total": u.total, "used": u.used, "free": u.free}


@app.delete("/recordings/{name}", dependencies=[Depends(auth)])
async def recording_delete(name: str):
    busy = (recorder.stem(transcriber.base.name),) if transcriber.active and transcriber.base else ()
    busy += tuple(k for k, j in reports.items() if j["state"] == "running")
    busy += importer.busy_stems()                 # import ou transcription après coup en cours
    if not recorder.delete(name, busy):
        raise HTTPException(400, "impossible de supprimer")
    return {"ok": True}


@app.get("/screenshot", dependencies=[Depends(auth)])
async def screenshot(w: int = 640):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-f", "x11grab", "-video_size", SCREEN, "-i", DISPLAY,
        "-frames:v", "1", "-vf", f"scale={min(max(w, 160), 1920)}:-2", "-q:v", "6", "-f", "mjpeg", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    if not out:
        raise HTTPException(500, "capture impossible")
    return Response(out, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/webrtc/offer", dependencies=[Depends(auth)])
async def webrtc_offer(o: Offer):
    return await bridge.handle_offer(o.sdp, o.type, listen_only=o.listen_only)


@app.post("/meeting/viewers", dependencies=[Depends(auth)])
async def meeting_viewers(req: ViewersReq):
    """Partage en direct décidé par le propriétaire (le contrôle vérifie les droits) ; oublié à la fin de la réunion."""
    if state["state"] == "idle":
        raise HTTPException(409, "aucune réunion en cours")
    old = set(state.get("viewers") or [])
    state["viewers"] = sorted({str(x).strip().lower() for x in req.viewers if str(x).strip()} - {state.get("owner")})[:50]
    files = _apply_live_share(old, set(state["viewers"]))
    log.info("réunion partagée en direct avec %s (%d fichier(s) mis à jour)", ", ".join(state["viewers"]) or "personne", files)
    return {"viewers": state["viewers"], "files": files}


# ---------------------------------------------------------------- partage en direct -> partage de la réunion enregistrée
# Les comptes à qui le propriétaire montre la réunion en direct gardent ensuite l'accès à son enregistrement, à sa
# transcription et à son compte rendu (« shared_with », comme « Partager avec… »). « live_viewers » retient ceux venus
# du partage en direct : retirés du direct pendant la réunion, ils perdent aussi l'accès (pas un partage fait à la main).
def _live_share_meta() -> dict:
    v = sorted(state.get("viewers") or [])
    return {"shared_with": v, "live_viewers": v} if v else {}


def _note_meeting_files():
    if recorder.active and recorder.file:
        meeting_files.add(recorder.stem(recorder.file.name))
    if transcriber.active and transcriber.base:
        meeting_files.add(transcriber.base.name)


def _file_meta(stem: str) -> dict:
    if recorder.active and recorder.file and recorder.stem(recorder.file.name) == stem:
        return recorder.meta
    if transcriber.active and transcriber.base and transcriber.base.name == stem:
        return transcriber.meta
    for f, inner in ((recorder.dir / (stem + ".mp4.json"), False), (recorder.dir / (stem + ".transcript.json"), True)):
        try:
            d = json.loads(f.read_text())
            return (d.get("meta") or {}) if inner else d
        except (OSError, ValueError):
            continue
    return {}


def _update_file_meta(stem: str, fields: dict) -> bool:
    """Métadonnées d'une réunion : vidéo, transcription sur disque, et copies en mémoire si elle est en cours (sinon la
    prochaine sauvegarde de la transcription en cours effacerait le changement)."""
    ok = recorder.update_meta(stem + (".mp4" if (recorder.dir / (stem + ".mp4")).exists() else ".transcript.json"), fields)
    if transcriber.active and transcriber.base and transcriber.base.name == stem:
        transcriber.meta.update(fields)
        ok = True
    return ok


def _apply_live_share(old: set, new: set) -> int:
    _note_meeting_files()
    removed, n = old - new, 0
    for stem in sorted(meeting_files):
        meta = _file_meta(stem)
        lv = set(meta.get("live_viewers") or [])
        shared = (set(meta.get("shared_with") or []) - (removed & lv)) | new
        fields = {"shared_with": sorted(shared - {meta.get("owner")})[:50], "live_viewers": sorted((lv - removed) | new)}
        if fields["shared_with"] != sorted(meta.get("shared_with") or []) or fields["live_viewers"] != sorted(lv):
            n += _update_file_meta(stem, fields)
    return n


# ---------------------------------------------------------------- Claude : clé d'API de chaque compte
class AiReq(BaseModel):
    owner: str
    ai: dict | None = None        # {"key", "report", "now"} ; None : oublier

    def __repr__(self):
        return f"AiReq(owner={self.owner!r}, ai={'oui' if self.ai else 'non'})"
    __str__ = __repr__


class AiCheckReq(BaseModel):
    key: str
    models: list[str] = []

    def __repr__(self):
        return f"AiCheckReq(models={self.models!r})"
    __str__ = __repr__


def _ai_clean(ai: dict | None) -> dict | None:
    if not isinstance(ai, dict) or not isinstance(ai.get("key"), str) or len(ai["key"].strip()) < 20:
        return None
    out = {"key": ai["key"].strip(),
           "report": ai.get("report") if ai.get("report") in claude_api.REPORT_MODELS else None,
           "now": ai.get("now") if ai.get("now") in claude_api.NOW_MODELS else None}
    return out if out["report"] or out["now"] else None


def ai_for(owner: str | None) -> dict | None:
    hit = ai_keys.get(owner or "")
    if not hit:
        return None
    if time.time() - hit[1] > AI_TTL:
        ai_keys.pop(owner, None)
        return None
    return hit[0]


@app.post("/ai/remember", dependencies=[Depends(auth)])
async def ai_remember(req: AiReq):
    """Réglage Claude d'un compte (clé, modèles), envoyé par le contrôle ; None : oublié aussitôt."""
    ai = _ai_clean(req.ai)
    if ai:
        ai_keys[req.owner] = (ai, time.time())
    else:
        ai_keys.pop(req.owner, None)
    return {"ok": True, "report": ai and ai["report"], "now": ai and ai["now"]}


@app.post("/ai/check", dependencies=[Depends(auth)])
async def ai_check(req: AiCheckReq):
    """Essai d'une clé sur les modèles choisis (question minuscule) : « ok » ou l'erreur, modèle par modèle."""
    if len(req.key.strip()) < 20:
        raise HTTPException(400, "clé trop courte")
    return {"models": await claude_api.check(req.key.strip(), req.models)}


transcriber.ai_lookup = lambda: ai_for(state.get("owner") or (transcriber.meta or {}).get("owner"))


@app.on_event("shutdown")
async def shutdown():
    await recorder.stop(finalize=False)   # pas de conversion pendant l'arrêt : le fichier fragmenté reste lisible
    await bridge.close_all()
