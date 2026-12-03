"""Teams : c'est l'utilisateur qui entre (03/12/2026). Avec un lien Teams, le contrôle demande à l'assistant une entrée
« à la main » (manual=True : lien ouvert, rien cliqué), seulement à un assistant qui le sait ; les autres plateformes
entrent seules comme avant ; le formulaire l'explique et la vue en grand s'ouvre « main prise ».

Contrôle d'essai (données fictives, port 8099) avec un faux assistant (port 8098) qui note ce qu'on lui demande ;
navigateur et appels HTTP depuis le conteneur d'essai. Rien n'est envoyé aux vrais assistants.

    TEST_DATA_DIR=/tmp/tmtest/data TEST_PORT=8099 ADMIN_PASSWORD=… python tests/teams_off_test.py serve
    PW=… BASE=http://127.0.0.1:8099 python tests/teams_off_test.py
"""
import asyncio
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(os.environ.get("TEST_DIR", "/tmp/wk"))
WPORT = int(os.environ.get("WORKER_PORT", "8098"))
TEAMS = "https://teams.microsoft.com/l/meetup-join/19%3ameeting_essai%40thread.v2/0?context=%7b%7d"
SAFE = "https://eur01.safelinks.protection.outlook.com/?url=" + TEAMS.replace(":", "%3A").replace("/", "%2F") + "&data=x"
TEAMS_NEW = "https://teams.cloud.microsoft/meet/1234567890?p=essai"
TEAMS_LIVE = "https://teams.live.com/meet/9876543210"
ZOOM = "https://us02web.zoom.us/j/1234567890?pwd=essai"
JITSI = "https://meet.ffmuc.net/OmniconfEssaiTeamsOff"


def serve():
    data = Path(os.environ.get("TEST_DATA_DIR", "/tmp/tmtest/data"))     # jamais le DATA_DIR du vrai contrôle
    data.mkdir(parents=True, exist_ok=True)
    (data / "voice_questions.json").write_text(json.dumps({"items": {}, "answers": {}}))
    (data / "voice_consents.json").write_text("[]")
    os.environ.pop("TEAMS_JOIN", None)
    old = os.environ.get("OLD_WORKER") == "1"      # assistant pas encore à jour (sans « manual_join »)
    os.environ.update(DATA_DIR=str(data), ADMIN_LOGIN="essai", ADMIN_NAME="Compte Essai", COOKIE_SECURE="0",
                      SECRET_KEY=os.urandom(16).hex(), AGENT_TOKEN="essai-sans-secret", WORKERS=f"wA=http://127.0.0.1:{WPORT}")
    sys.path.insert(0, str(ROOT / "control"))
    os.chdir(ROOT / "control")
    import app as A
    import uvicorn
    from fastapi import FastAPI, Request

    calls = []
    W = FastAPI()

    @W.api_route("/{rest:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
    async def w_any(rest: str, request: Request):
        if request.method == "POST" and rest in ("meeting/join", "browser/open"):
            calls.append({"path": rest, "body": json.loads(await request.body() or b"{}")})
            return {"state": "joining"}
        return [] if rest in ("imports", "voices", "recordings") else {}

    async def worker_status(name):
        st = {"name": name, "online": True, "state": "idle", "owner": None, "viewers": [], "recording": False,
              "listeners": 0, "vnc_port": 8096, "transcript": {"active": False, "enabled": True}}
        if not A_old["old"]:
            st["features"] = ["manual_join"]
        return st
    A_old = {"old": old}
    A.worker_status = worker_status

    @A.app.get("/test/calls")
    async def test_calls():
        return calls

    @A.app.post("/test/old")
    async def test_old(on: int = 1):
        A_old["old"] = bool(on)
        return {"ok": True}

    @A.app.post("/test/clear")
    async def test_clear():
        calls.clear()
        return {"ok": True}

    @A.app.post("/test/sched-teams")
    async def test_sched():               # une réunion Teams planifiée AVANT la désactivation, à l'heure maintenant
        items = A.load_schedule()
        when = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat()
        items.append({"id": "teamsold01", "url": TEAMS, "platform": None, "when": when, "status": "pending", "owner": "essai",
                      "record": True, "transcribe": True})
        A.save_schedule(items)
        return {"ok": True}

    @A.app.get("/test/schedule")
    async def test_schedule():
        return A.load_schedule()

    async def main():
        s1 = uvicorn.Server(uvicorn.Config(A.app, host="127.0.0.1", port=int(os.environ.get("TEST_PORT", "8099")), log_level="warning"))
        s2 = uvicorn.Server(uvicorn.Config(W, host="127.0.0.1", port=WPORT, log_level="warning"))
        await asyncio.gather(s1.serve(), s2.serve())
    asyncio.run(main())


ok = fails = 0


def check(cond, what):
    global ok, fails
    ok, fails = (ok + 1, fails) if cond else (ok, fails + 1)
    print("  ok  " if cond else "  ÉCHEC", what, flush=True)


async def run():
    import httpx
    from playwright.async_api import async_playwright
    BASE, PW = os.environ["BASE"], os.environ["PW"]
    c = httpx.Client(base_url=BASE, timeout=30)
    assert c.post("/api/login", json={"login": "essai", "password": PW}).status_code == 200
    joins = lambda: [x for x in c.get("/test/calls").json() if x["path"] == "meeting/join"]

    print("— API")
    check(c.get("/api/config").json().get("teamsManual") is True, "configuration : Teams en entrée à la main")
    for what, url, plat in (("lien Teams", TEAMS, None), ("lien Teams caché derrière Safe Links (Outlook)", SAFE, None),
                            ("nouveau domaine teams.cloud.microsoft", TEAMS_NEW, None), ("Teams gratuit (teams.live.com)", TEAMS_LIVE, None),
                            ("plateforme « Teams » choisie à la main", JITSI, "teams")):
        c.post("/test/clear")
        r = c.post("/api/meetings", json={"url": url, "platform": plat})
        j = joins()
        check(r.status_code == 200 and r.json().get("manual") is True and len(j) == 1 and j[0]["body"]["manual"] is True
              and j[0]["body"]["platform"] == "teams", f"{what} : entrée À LA MAIN demandée (manual)")
    check(joins()[0]["body"]["url"] == JITSI, "lien transmis tel quel")
    c.post("/test/clear")
    c.post("/api/meetings", json={"url": SAFE})
    check(joins()[0]["body"]["url"].startswith("https://teams.microsoft.com/l/meetup-join/"), "Safe Links : le vrai lien Teams est ouvert")
    c.post("/test/clear")
    r = c.post("/api/meetings", json={"url": ZOOM})
    j = joins()
    check(r.status_code == 200 and r.json().get("manual") is False and j[0]["body"]["manual"] is False and j[0]["body"]["platform"] == "zoom",
          "Zoom : l'assistant entre seul comme avant")
    c.post("/test/clear")
    r = c.post("/api/meetings", json={"url": JITSI})
    check(r.status_code == 200 and joins()[0]["body"]["manual"] is False, "autre webconf (Jitsi) : entrée automatique comme avant")
    c.post("/test/old", params={"on": 1})
    c.post("/test/clear")
    r = c.post("/api/meetings", json={"url": TEAMS})
    check(r.status_code == 409 and "à jour" in r.json().get("detail", "") and joins() == [],
          "assistant pas encore à jour : Teams refusé (jamais d'entrée automatique par erreur)")
    r = c.post("/api/meetings", json={"url": TEAMS, "worker": "wA"})
    check(r.status_code == 409 and joins() == [], "idem en choisissant l'assistant")
    r = c.post("/api/meetings", json={"url": ZOOM})
    check(r.status_code == 200 and len(joins()) == 1, "assistant pas à jour : Zoom marche toujours")
    c.post("/test/old", params={"on": 0})
    when = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
    check(c.post("/api/schedule", json={"url": TEAMS, "when": when}).status_code == 200, "planifier une réunion Teams : accepté")
    c.post("/test/clear")
    r = c.post("/api/workers/wA/open", json={"url": TEAMS})
    check(r.status_code == 200 and len(c.get("/test/calls").json()) == 1, "« Ouvrir une page » sur Teams : de nouveau permis")
    c.post("/test/clear")
    c.post("/test/sched-teams")
    item = {}
    for _ in range(40):                   # le planificateur passe toutes les 15 s
        item = next(x for x in c.get("/test/schedule").json() if x["id"] == "teamsold01")
        if item["status"] != "pending":
            break
        time.sleep(1)
    j = joins()
    check(item.get("status") == "started" and len(j) == 1 and j[0]["body"]["manual"] is True,
          f"réunion Teams planifiée : ouverte à l'heure, entrée à la main ({item.get('status')})")

    print("— IHM")
    async with async_playwright() as pw:
        br = await pw.chromium.launch(channel="chrome", headless=True)

        async def page(w, h):
            ctx = await br.new_context(viewport={"width": w, "height": h}, timezone_id="Europe/Paris")
            pg = await ctx.new_page()
            await pg.goto(BASE + "/")
            await pg.fill("#loginId", "essai")
            await pg.fill("#pw", PW)
            await pg.click("#loginForm button")
            await pg.wait_for_selector("#startForm", state="visible", timeout=15000)
            await pg.wait_for_timeout(800)
            return pg

        c.post("/test/clear")
        pg = await page(1280, 900)
        check(await pg.locator("#f-teamsManual").is_hidden() and await pg.inner_text("#btnStart") == "Envoyer l'assistant", "au départ : rien de particulier")
        await pg.fill("#f-url", SAFE)
        check(await pg.locator("#f-teamsManual").is_visible() and await pg.inner_text("#btnStart") == "Ouvrir la réunion Teams"
              and await pg.locator("#btnStart").is_enabled(), "lien Teams collé : explication, bouton « Ouvrir la réunion Teams »")
        await pg.screenshot(path=str(OUT / "teams-manual.png"))
        await pg.fill("#f-url", ZOOM)
        check(await pg.locator("#f-teamsManual").is_hidden() and await pg.inner_text("#btnStart") == "Envoyer l'assistant", "lien Zoom : comme avant")
        await pg.fill("#f-url", TEAMS)
        await pg.click("#btnStart")
        await pg.wait_for_function("() => document.body.classList.contains('focus')", timeout=10000)
        await pg.wait_for_timeout(500)
        hand = await pg.evaluate("() => document.querySelector('#fHand').classList.contains('on')")
        check(hand and len(joins()) == 1 and joins()[0]["body"]["manual"] is True, "lancé : vue en grand, « main prise » d'office")
        await pg.goto(BASE + "/#home")
        await pg.wait_for_timeout(800)
        await pg.fill("#f-url", ZOOM)
        await pg.click("#btnStart")
        await pg.wait_for_function("() => document.body.classList.contains('focus')", timeout=10000)
        await pg.wait_for_timeout(500)
        check(not await pg.evaluate("() => document.querySelector('#fHand').classList.contains('on')"), "Zoom : vue en grand sans prendre la main")

        m = await page(390, 844)
        await m.fill("#f-url", TEAMS)
        ov = await m.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
        check(await m.locator("#f-teamsManual").is_visible() and ov, "téléphone : explication lisible, sans débordement")
        await m.screenshot(path=str(OUT / "teams-manual-phone.png"))
        await br.close()
    print(f"\n{ok} ok, {fails} échec(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    serve() if sys.argv[1:] == ["serve"] else asyncio.run(run())
