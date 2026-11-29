"""Exercise the timed assessment in a production build. Pass a Chrome executable as argv[1]."""

import json
import subprocess
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIST = Path(__file__).resolve().parents[1] / "dist"
DRIVER = """<script>
localStorage.setItem('edgewise-auth', JSON.stringify({version:0,state:{
  user:{id:'fixture'}, accessToken:'fixture', isAuthenticated:true
}}));
document.addEventListener('DOMContentLoaded', async () => {
  const button = text => [...document.querySelectorAll('button')]
    .find(b => !b.disabled && b.textContent.trim().includes(text));
  const timer = () => document.querySelector('[class*="_timer_"]')?.textContent;
  const wait = async (predicate, label) => {
    for (let i = 0; i < 160; i++) {
      if (predicate()) return;
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    throw new Error('Timed out: ' + label + ' (timer: ' + timer() + ')');
  };
  let error;
  try {
    await wait(() => button('开始练习'), 'start'); button('开始练习').click();
    await wait(() => timer() === '00:02' && button('First choice'), 'first countdown');
    button('First choice').click();
    await wait(() => button('Second choice'), 'next item');
    if (timer() === '00:03') throw new Error('Saving an answer reset the block clock');
    await wait(() => button('Third choice'), 'next block after timeout');
    button('跳过本题').click();
    await wait(() => button('Personality choice'), 'personality'); button('Personality choice').click();
    await wait(() => document.body.textContent.includes('练习报告'), 'report');
  } catch (err) { error = String(err); }
  await fetch('/fixture/result', {method:'POST',body:JSON.stringify({error})});
});
</script>"""
SESSION = {
    "id": "fixture",
    "aptitude_blocks": [
        {"category": "first", "label": "First block", "time_limit_sec": 3},
        {"category": "second", "label": "Second block", "time_limit_sec": 30},
    ],
    "aptitude_items": [
        {"category": "first", "id": "first-item", "options": ["First choice"]},
        {"category": "first", "id": "second-item", "options": ["Second choice"]},
        {"category": "second", "id": "third-item", "options": ["Third choice"]},
    ],
    "personality_items": [{"id": "personality", "option_a": "Personality choice", "option_b": "Alternative"}],
}


class BrowserServer(ThreadingHTTPServer):
    request_queue_size = 128


def exercise(chrome):
    answers, results = [], []
    finished = threading.Event()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args):
            super().__init__(*args, directory=DIST)

        def log_message(self, *args):
            pass

        def reply(self, data, content_type="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(data.encode())

        def do_GET(self):
            if self.path == "/assessment":
                html = (DIST / "index.html").read_text()
                return self.reply(html.replace("<head>", "<head>" + DRIVER), "text/html;charset=utf-8")
            if self.path.endswith("/auth/me"):
                return self.reply('{"id":"fixture"}')
            if self.path.startswith("/api/"):
                return self.reply("[]" if self.path.endswith("/recent-sessions") else "{}")
            return super().do_GET()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
            if self.path == "/fixture/result":
                results.append(body)
                finished.set()
            if self.path.endswith("/assessment/sessions/fixture/answers"):
                answers.append(body)
            if self.path.endswith("/assessment/sessions/fixture/complete"):
                return self.reply(json.dumps({**SESSION, "report": {"personality": {}}}))
            self.reply(json.dumps(SESSION))

    with BrowserServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as profile:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proc = subprocess.Popen([chrome, "--headless=new", "--disable-gpu", "--no-first-run",
                                 "--disable-background-networking", f"--user-data-dir={profile}",
                                 f"http://127.0.0.1:{server.server_port}/assessment"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            assert finished.wait(40), "Assessment browser scenario did not finish"
            assert results == [{}], (results, answers)
            assert [row.get("item_id", row.get("block_category")) for row in answers] == [
                "first-item", "first", "third-item", "second", "personality",
            ], answers
            assert answers[1]["block_time_spent_sec"] >= 3, answers
            assert "choice_index" not in answers[2], answers
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            server.shutdown()


if __name__ == "__main__":
    exercise(sys.argv[1])
    print("PASS: assessment retained its deadline, advanced timed blocks and displayed the report")
