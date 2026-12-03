"""Réunions Teams désactivées (03/12/2026) : aucun lancement vers Teams, ni immédiat, ni planifié, ni par « Ouvrir une
page » ; les autres plateformes marchent comme avant ; le formulaire prévient dès qu'un lien Teams est collé.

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
        return {"name": name, "online": True, "state": "idle", "owner": None, "viewers": [], "recording": False,
                "listeners": 0, "vnc_port": 8096, "transcript": {"active": False, "enabled": True}}
    A.worker_status = worker_status

    @A.app.get("/test/calls")
    async def test_calls():
        return calls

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
    check(c.get("/api/config").json().get("teamsJoin") is False, "configuration : Teams désactivé")
    for what, url, plat in (("lien Teams", TEAMS, None), ("lien Teams caché derrière Safe Links (Outlook)", SAFE, None),
                            ("nouveau domaine teams.cloud.microsoft", TEAMS_NEW, None), ("Teams gratuit (teams.live.com)", TEAMS_LIVE, None),
                            ("plateforme « Teams » choisie à la main", JITSI, "teams")):
        r = c.post("/api/meetings", json={"url": url, "platform": plat})
        check(r.status_code == 403 and "Teams désactivées" in r.json().get("detail", ""), f"{what} : refusé ({r.status_code})")
    check(joins() == [], "l'assistant n'a reçu AUCUNE demande d'entrée en réunion")
    r = c.post("/api/meetings", json={"url": ZOOM})
    j = joins()
    check(r.status_code == 200 and len(j) == 1 and j[0]["body"]["platform"] == "zoom", "Zoom : lancé comme avant")
    r = c.post("/api/meetings", json={"url": JITSI})
    check(r.status_code == 200 and len(joins()) == 2, "autre webconf (Jitsi) : lancée comme avant")
    when = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
    r = c.post("/api/schedule", json={"url": TEAMS, "when": when})
    check(r.status_code == 403, "planifier une réunion Teams : refusé")
    r = c.post("/api/schedule", json={"url": ZOOM, "when": when})
    check(r.status_code == 200, "planifier une réunion Zoom : accepté")
    c.post("/test/clear")
    r = c.post("/api/workers/wA/open", json={"url": TEAMS})
    check(r.status_code == 403 and not c.get("/test/calls").json(), "« Ouvrir une page » sur Teams : refusé")
    r = c.post("/api/workers/wA/open", json={"url": "https://example.org/"})
    check(r.status_code == 200 and len(c.get("/test/calls").json()) == 1, "« Ouvrir une page » ailleurs : comme avant")
    c.post("/test/clear")
    c.post("/test/sched-teams")
    item = {}
    for _ in range(40):                   # le planificateur passe toutes les 15 s
        item = next(x for x in c.get("/test/schedule").json() if x["id"] == "teamsold01")
        if item["status"] != "pending":
            break
        time.sleep(1)
    check(item.get("status") == "missed" and "Teams" in (item.get("result") or "") and joins() == [],
          f"réunion Teams planifiée avant la désactivation : non lancée, marquée « manquée » ({item.get('status')}, {item.get('result')})")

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
            await pg.wait_for_function("() => window.cfg && cfg.teamsJoin === false || document.querySelector('#f-url').placeholder.indexOf('Teams') < 0", timeout=10000)
            return pg

        pg = await page(1280, 900)
        ph = await pg.get_attribute("#f-url", "placeholder")
        opts = await pg.evaluate("() => [...document.querySelectorAll('#f-platform option')].map(o => o.value)")
        check("Teams" not in ph and "teams" not in opts, f"formulaire : Teams n'est plus proposé ({ph!r}, {opts})")
        check(await pg.locator("#f-teamsOff").is_hidden() and await pg.locator("#btnStart").is_enabled(), "au départ : pas d'avertissement")
        await pg.fill("#f-url", SAFE)
        check(await pg.locator("#f-teamsOff").is_visible() and await pg.locator("#btnStart").is_disabled(),
              "lien Teams collé : avertissement, bouton « Envoyer l'assistant » grisé")
        await pg.screenshot(path=str(OUT / "teams-off.png"))
        await pg.press("#f-url", "Enter")
        await pg.wait_for_timeout(1500)
        check(joins() == [], "Entrée sur un lien Teams : rien n'est lancé")
        await pg.fill("#f-url", ZOOM)
        check(await pg.locator("#f-teamsOff").is_hidden() and await pg.locator("#btnStart").is_enabled(), "lien Zoom : bouton de nouveau actif")
        await pg.click("#btnStart")
        for _ in range(20):
            if joins():
                break
            await pg.wait_for_timeout(300)
        check(len(joins()) == 1 and joins()[0]["body"]["platform"] == "zoom", "Zoom lancé depuis le formulaire")

        m = await page(390, 844)
        await m.fill("#f-url", TEAMS)
        ov = await m.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
        check(await m.locator("#f-teamsOff").is_visible() and ov, "téléphone : avertissement lisible, sans débordement")
        await m.screenshot(path=str(OUT / "teams-off-phone.png"))
        await br.close()
    print(f"\n{ok} ok, {fails} échec(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    serve() if sys.argv[1:] == ["serve"] else asyncio.run(run())
