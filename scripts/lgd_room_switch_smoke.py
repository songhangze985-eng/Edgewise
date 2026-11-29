"""Exercise late LGD scoring in a production build. Pass a Chrome executable as argv[1]."""
import json
import subprocess
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIST = Path(__file__).resolve().parents[1] / "dist"
# Hold A's score until the browser has actually seated the participant in B.
DRIVER = """<script>
localStorage.setItem('edgewise-auth', JSON.stringify({version:0,state:{
  user:{id:'fixture'}, accessToken:'fixture', isAuthenticated:true
}}));
document.addEventListener('DOMContentLoaded', async () => {
  const delay = () => new Promise(resolve => setTimeout(resolve, 50));
  const skip = () => document.querySelector('[aria-label="快进至下一阶段"]');
  const start = () => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '开始');
  const phase = () => skip()?.previousElementSibling.textContent;
  const wait = async predicate => {
    for (let i = 0; i < 200; i++) { if (predicate()) return; await delay(); }
    throw new Error('Timed out waiting for ' + predicate);
  };
  try {
    await wait(start);
    if (!start().disabled) throw new Error('Start is enabled before the room has loaded');
    await fetch('/fixture/room-ready');
    await wait(() => start() && !start().disabled); start().click();
    for (const label of ['审题','按序发言','自由抢答','总结汇报','考官追问']) {
      await wait(() => phase() === label); skip().click();
    }
    history.pushState({}, '', '/lgd/room/second');
    dispatchEvent(new PopStateEvent('popstate'));
    await wait(() => start() && !start().disabled); start().click(); await wait(() => phase() === '审题');
    await fetch('/fixture/release');
    await fetch('/fixture/saved');
    const afterRelease = phase();
    if (afterRelease !== '审题') throw new Error('Late score changed the next room: ' + afterRelease);
    for (const label of ['审题','按序发言','自由抢答','总结汇报','考官追问']) {
      await wait(() => phase() === label); skip().click();
    }
    const revise = () => [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '会修订');
    await wait(revise);
    revise().click();
    await wait(() => document.body.textContent.includes('请重试研究反馈') && revise() && !revise().disabled);
    revise().click();
    await wait(() => !revise());
    await fetch('/fixture/result', {method:'POST',body: JSON.stringify({phase:afterRelease, retried:true})});
  } catch (error) {
    await fetch('/fixture/result', {method:'POST',body: JSON.stringify({error:String(error)})});
  }
});
</script>"""


class BrowserServer(ThreadingHTTPServer):
    request_queue_size = 128


def exercise(chrome):
    room_ready = threading.Event()
    release = threading.Event()
    saved = threading.Event()
    finished = threading.Event()
    handoffs, sessions, followups, results = [], [], [], []

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args):
            super().__init__(*args, directory=DIST)

        def log_message(self, *args):
            pass

        def reply(self, data, mime="application/json", status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(data.encode())

        def do_GET(self):
            if self.path == "/fixture/room-ready":
                room_ready.set()
            elif self.path == "/fixture/release":
                release.set()
            elif self.path == "/fixture/saved":
                saved.wait(10)
            elif self.path.startswith("/lgd/room/"):
                html = (DIST / "index.html").read_text()
                return self.reply(html.replace("<head>", "<head>" + DRIVER), "text/html;charset=utf-8")
            elif self.path.startswith("/api/v1/lgd/rooms/"):
                room = self.path.rsplit("/", 1)[1]
                if room == "first":
                    room_ready.wait(10)
                return self.reply(json.dumps(dict(id=room, topic=room, api_mode="fast_script_only")))
            elif self.path.endswith("/auth/me"):
                return self.reply('{"id":"fixture"}')
            elif self.path.endswith("/recent-sessions"):
                return self.reply("[]")
            elif not self.path.startswith("/api/"):
                return super().do_GET()
            self.reply("{}")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
            if self.path.endswith("/lgd/score"):
                release.wait(10)
                return self.reply('{"score":88}')
            if self.path.endswith("/lgd/handoff"):
                handoffs.append(body["room_id"])
            elif self.path.endswith("/research-followup"):
                followups.append(body)
                if len(followups) == 1:
                    return self.reply('{"detail":"请重试研究反馈"}', status=503)
            elif self.path.endswith("/complete"):
                sessions.append((body["metadata"]["room_id"], body["score"]))
                saved.set()
            elif self.path == "/fixture/result":
                results.append(body)
                finished.set()
            self.reply('{"id":"saved"}')

    with BrowserServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as profile:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proc = subprocess.Popen([chrome, "--headless=new", "--disable-gpu", "--no-first-run",
                                 "--disable-background-networking", f"--user-data-dir={profile}",
                                 f"http://127.0.0.1:{server.server_port}/lgd/room/first"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            assert finished.wait(40), "Room switch scenario did not finish"
            assert results == [{"phase": "审题", "retried": True}], results
            assert handoffs == ["first", "second"], handoffs
            assert sessions == [("first", 88), ("second", 88)], sessions
            assert len(followups) == 2 and followups[0] == followups[1], followups
            assert followups[0]["revised"] and followups[0]["submission_id"], followups
        finally:
            room_ready.set()
            release.set()
            saved.set()
            proc.terminate()
            proc.wait(timeout=10)
            server.shutdown()


if __name__ == "__main__":
    exercise(sys.argv[1])
    print("PASS: room switching preserved the originating score and follow-up retry reused its submission ID")
