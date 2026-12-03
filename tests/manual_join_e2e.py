"""Entrée « à la main » (03/12/2026, faite pour Teams) dans une vraie réunion Jitsi, sur un assistant d'essai (w3).

1. L'assistant reçoit manual=True : il ouvre le lien et NE CLIQUE RIEN (il reste sur la page d'accueil de la réunion,
   « joining » avec la consigne « à vous », sans enregistrer) ; un témoin vérifie qu'il n'est pas dans la réunion.
2. On entre à sa place comme l'utilisateur le ferait via « Prendre la main » : touche Entrée par l'écran distant (VNC).
3. L'assistant voit la réunion : « in_meeting », enregistrement lancé ; le témoin le voit.
Salle Jitsi publique jetable, aucune donnée réelle.

À lancer dans un conteneur d'assistant AUTRE que celui essayé : AGENT_PORT=8001 RFB_PORT=5900 AGENT_TOKEN=… python tests/manual_join_e2e.py
"""
import asyncio
import json
import os
import socket
import struct
import sys
import time
import urllib.request

PORT, RFB, TOKEN = os.environ["AGENT_PORT"], int(os.environ["RFB_PORT"]), os.environ["AGENT_TOKEN"]
BOT = "Essai main"
ROOM = f"https://meet.ffmuc.net/OmniconfMain{int(time.time())}"
OUT = os.environ.get("TEST_DIR", "/tmp/wk")
ok = fails = 0


def check(cond, what):
    global ok, fails
    ok, fails = (ok + 1, fails) if cond else (ok, fails + 1)
    print("  ok  " if cond else "  ÉCHEC", what, flush=True)


def call(method, path, body=None):
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"x-agent-token": TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=60) as x:
        return json.load(x)


def rfb_key(keysym: int):
    """Appui sur une touche par l'écran distant (protocole RFB, sans mot de passe en local), comme « Prendre la main »."""
    s = socket.create_connection(("127.0.0.1", RFB), timeout=10)
    s.recv(12)
    s.sendall(b"RFB 003.008\n")
    n = s.recv(1)[0]
    s.recv(n)
    s.sendall(b"\x01")                  # sécurité : aucune
    s.recv(4)
    s.sendall(b"\x01")                  # partagé
    init = s.recv(24)
    s.recv(struct.unpack(">I", init[20:24])[0])
    for down in (1, 0):
        s.sendall(struct.pack(">BBxxI", 4, down, keysym))
        time.sleep(0.08)
    s.close()


PEER_STATE = """(bot) => {
  const st = APP.store.getState(), parts = st['features/base/participants'];
  const remote = [...(parts.remote?.values?.() || [])].find(p => p.name === bot);
  if (!remote) return { found: false };
  const vt = st['features/base/tracks'].find(t => !t.local && t.participantId === remote.id && t.mediaType === 'video');
  return { found: true, video: !!vt, muted: vt ? !!vt.muted : null };
}"""



async def main():
    from playwright.async_api import async_playwright
    st = call("GET", "/status")
    check(st["state"] == "idle" and "manual_join" in (st.get("features") or []), f"assistant d'essai libre et à jour ({st['state']}, {st.get('features')})")
    call("POST", "/meeting/join", {"url": ROOM + f'#userInfo.displayName="{BOT}"&config.prejoinConfig.enabled=true&config.prejoinPageEnabled=true', "platform": "web", "manual": True,
                                   "record": True, "transcribe": False, "display_name": "NE DOIT PAS SERVIR", "duration_min": 15})
    print("  salle :", ROOM, flush=True)
    time.sleep(6)
    st = call("GET", "/status")
    check(st["state"] == "joining" and "à vous" in (st.get("note") or "") and not st["recording"],
          f"lien ouvert, l'assistant attend l'utilisateur ({st['state']}, enregistrement {st['recording']})")
    async with async_playwright() as pw:
        br = await pw.chromium.launch(channel="chrome", headless=True, args=[
            "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
        ctx = await br.new_context(viewport={"width": 1280, "height": 800}, permissions=["microphone", "camera"])
        pg = await ctx.new_page()
        await pg.goto(ROOM + '#userInfo.displayName="Témoin"&config.prejoinConfig.enabled=false'
                      '&config.startWithAudioMuted=true&config.startWithVideoMuted=true', wait_until="domcontentloaded")
        await pg.wait_for_function("() => window.APP && APP.conference && APP.conference.isJoined && APP.conference.isJoined()", timeout=60000)
        seen = False
        for _ in range(25):
            if (await pg.evaluate(PEER_STATE, BOT)).get("found"):
                seen = True
                break
            await asyncio.sleep(1)
        st = call("GET", "/status")
        check(not seen and st["state"] == "joining" and not st["recording"],
              "25 s plus tard : l'assistant n'est PAS entré tout seul (aucun clic), rien n'est enregistré")
        print("  « Prendre la main » : touche Entrée par l'écran distant", flush=True)
        rfb_key(0xff0d)
        s = {}
        for _ in range(30):
            s = await pg.evaluate(PEER_STATE, BOT)
            if s.get("found"):
                break
            await asyncio.sleep(1)
        check(s.get("found"), "entré par l'« utilisateur » : le témoin voit l'assistant")
        st = {}
        for _ in range(20):
            st = call("GET", "/status")
            if st["state"] == "in_meeting":
                break
            time.sleep(1)
        check(st["state"] == "in_meeting" and st["recording"] and not st.get("note"),
              f"l'assistant voit la réunion : « dans la réunion », enregistrement lancé ({st['state']}, {st['recording']})")
        await pg.screenshot(path=f"{OUT}/manual-peer.png")
        await br.close()
    call("POST", "/meeting/leave")
    time.sleep(3)
    check(call("GET", "/status")["state"] == "idle", "assistant sorti, libre")
    print(f"\n{ok} vérifications réussies, {fails} échecs")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    asyncio.run(main())
