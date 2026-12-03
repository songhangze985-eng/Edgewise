import asyncio
import http.client
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import websockets

config = json.load(sys.stdin)
chrome_bin = Path(shutil.which("google-chrome") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").resolve()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def proxy(self):
        if self.path == self.server.fail_next_session:
            self.server.fail_next_session = None
            self.send_error(503)
            return
        if self.path == "/api/v1/questions" and self.server.catalog_status is not None:
            self.server.catalog_requests += 1
            self.send_response(self.server.catalog_status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"[]")
            return
        port = config["api_port"] if self.path.startswith("/api/") else 3000
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else None
        excluded = {"host", "connection", "accept-encoding", "content-length"}
        headers = {k: v for k, v in self.headers.items() if k.lower() not in excluded}
        headers["Host"] = f"127.0.0.1:{port}"
        try:
            conn.request(self.command, self.path, body, headers)
            response = conn.getresponse()
            data = response.read()
            if self.path == self.server.delayed_session:
                self.server.session_read.set()
                if not self.server.release_session.wait(timeout=20):
                    raise RuntimeError("Timed out waiting to release the session")
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in {"transfer-encoding", "connection", "content-length", "content-encoding"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        finally:
            conn.close()

    do_GET = proxy
    do_POST = proxy
    do_PATCH = proxy


class BrowserProxyServer(ThreadingHTTPServer):
    # Vite loads many modules concurrently; the default backlog of five can reset requests.
    request_queue_size = 128
    catalog_status = None
    catalog_requests = 0
    delayed_session = None
    fail_next_session = None


proxy = BrowserProxyServer(("127.0.0.1", 0), Proxy)
threading.Thread(target=proxy.serve_forever, daemon=True).start()
debug_port = free_port()


async def exercise(websocket_url):
    async with websockets.connect(websocket_url, max_size=2**24) as ws:
        next_id = 0
        errors = []
        report_url = None
        report_submissions = []

        async def call(method, params=None):
            nonlocal next_id
            next_id += 1
            wanted = next_id
            await ws.send(json.dumps({"id": wanted, "method": method, "params": params or {}}))
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if message.get("method") == "Network.requestWillBeSent":
                    request = message["params"]["request"]
                    if request["url"] == report_url and request["method"] == "POST":
                        report_submissions.append(json.loads(request["postData"]))
                if message.get("method") in ("Runtime.exceptionThrown", "Network.loadingFailed"):
                    errors.append(message.get("params", {}))
                if message.get("id") == wanted:
                    if "error" in message:
                        raise RuntimeError(message["error"])
                    return message.get("result", {})

        async def evaluate(expression):
            result = await call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
            if result.get("exceptionDetails"):
                raise RuntimeError(result["exceptionDetails"])
            return result.get("result", {}).get("value")

        await call("Page.enable")
        await call("Runtime.enable")
        await call("Network.enable")
        async def login_on_navigation(user, token):
            auth = json.dumps({"state": {"user": user, "accessToken": token, "isAuthenticated": True}, "version": 0})
            return await call("Page.addScriptToEvaluateOnNewDocument", {
                "source": f"localStorage.setItem('edgewise-auth', {json.dumps(auth)});",
            })

        async def open_path_in_document(path):
            await evaluate(f"""history.pushState(history.state, '', {json.dumps(path)});
                dispatchEvent(new PopStateEvent('popstate', {{state: history.state}}))""")

        async def click_button(label):
            for _ in range(100):
                clicked = await evaluate(f"""(() => {{
                    const button = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === {json.dumps(label)});
                    if (!button) return false;
                    button.click();
                    return true;
                }})()""")
                if clicked:
                    return
                await asyncio.sleep(0.1)
            observed = await evaluate("({path: location.pathname, text: document.body.innerText.slice(0, 900)})")
            exceptions = [e["exceptionDetails"]["text"] for e in errors if "exceptionDetails" in e]
            raise RuntimeError(f"Button {label} missing: {observed}, {exceptions[-1:]}")

        async def read_session(room_id):
            return await evaluate(f"""fetch('/api/v1/interview/sessions/{room_id}', {{
                headers: {{Authorization: 'Bearer ' + JSON.parse(localStorage.getItem('edgewise-auth')).state.accessToken}}
            }}).then(r => r.json())""")

        login_script = await login_on_navigation(config["user"], config["token"])
        await call("Page.navigate", {"url": f"http://127.0.0.1:{proxy.server_port}/interview/room/new"})
        for _ in range(150):
            if await evaluate("""Boolean(document.querySelector('button[aria-label="开始面试"]'))"""):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Interview room did not render before checking its layout")
        assert not await evaluate("""Boolean(document.querySelector(
            '[aria-labelledby="micro-survey-modal-title"], [aria-label="AI Copilot 准备诊断助手"], nav[aria-label="主导航"]'))""")
        assert not await evaluate("""performance.getEntriesByType('resource')
            .some(entry => new URL(entry.name).pathname.endsWith('/research/survey/pending'))""")
        await open_path_in_document("/")
        for _ in range(150):
            found = await evaluate("Boolean(document.querySelector('[aria-labelledby=\"micro-survey-modal-title\"] button[role=radio]'))")
            if found:
                break
            await asyncio.sleep(0.1)
        else:
            state = await evaluate("({url: location.href, ready: document.readyState, body: document.body.innerText.slice(0, 1200)})")
            raise RuntimeError(f"Survey modal did not appear: {state}; browser errors: {errors[-5:]}")
        clicked = await evaluate("""(() => {
          const dialog = document.querySelector('[aria-labelledby="micro-survey-modal-title"]');
          dialog.querySelector('button[role=radio]').click();
          const submit = [...dialog.querySelectorAll('button')].find(b => b.textContent.includes('提交回答'));
          return !!submit;
        })()""")
        assert clicked
        await asyncio.sleep(0.3)
        await evaluate("""[...document.querySelectorAll('[aria-labelledby="micro-survey-modal-title"] button')].find(b => b.textContent.includes('提交回答')).click()""")
        for _ in range(100):
            if not await evaluate("Boolean(document.querySelector('[aria-labelledby=\"micro-survey-modal-title\"]'))"):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Survey did not close after submission")

        await evaluate("""document.querySelector('[aria-label="AI Copilot 准备诊断助手"]').click()""")
        for _ in range(100):
            clicked = await evaluate("""(() => {
                const button = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '说不清我做了什么');
                if (!button) return false;
                button.click();
                return true;
            })()""")
            if clicked:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Copilot intake option did not appear")
        for _ in range(100):
            accepted = await evaluate("""Boolean(document.querySelector('[class*="result-judgment"]')) &&
                !localStorage.getItem('edgewise:research_event_retry_queue:' +
                    encodeURIComponent(JSON.parse(localStorage.getItem('edgewise-auth')).state.user.id))""")
            if accepted:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Copilot response or event acknowledgement did not arrive")

        await evaluate("""[...document.querySelectorAll('button')].find(b => b.textContent.trim() === '开始经历整理练习').click()""")
        for _ in range(100):
            task_link = await evaluate("""(() => {
                const cta = [...document.querySelectorAll('a')].find(a => a.textContent.trim() === '开始匹配练习');
                if (!cta) return null;
                const triageId = new URL(location.href).searchParams.get('copilot_triage_id');
                if (!triageId || new URL(cta.href).searchParams.get('copilot_triage_id') !== triageId) return null;
                cta.click();
                return triageId;
            })()""")
            if task_link:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Copilot diagnostic ID did not reach the task CTA")
        for _ in range(100):
            if await evaluate(f"location.pathname === '/interview/lobby' && new URL(location.href).searchParams.has('task_entry_click_id') && new URL(location.href).searchParams.get('copilot_triage_id') === {json.dumps(task_link)}"):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Copilot diagnostic ID did not reach the interview lobby")

        await call("Page.navigate", {"url": f"http://127.0.0.1:{proxy.server_port}/series/creator-internship-mirror"})
        for _ in range(100):
            ready = await evaluate("""Boolean(document.querySelector('[data-episode-id]')) &&
                document.visibilityState === 'visible'""")
            if ready:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Creator series episodes did not render")
        await evaluate("""document.querySelector('[data-episode-id]').scrollIntoView({block: 'center'})""")
        await asyncio.sleep(0.5)
        for _ in range(100):
            flushed = await evaluate("""!localStorage.getItem('edgewise:research_event_retry_queue:' +
                encodeURIComponent(JSON.parse(localStorage.getItem('edgewise-auth')).state.user.id))""")
            if flushed:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Creator exposure event was not acknowledged")

        await evaluate("""document.querySelector('[data-episode-id] button').click()""")
        for _ in range(100):
            task_clicked = await evaluate("""(() => {
                const cta = [...document.querySelectorAll('a')].find(a => a.textContent.trim() === '开始匹配练习');
                if (!cta || !new URL(location.href).searchParams.has('series_task_click_id')) return false;
                cta.click();
                return true;
            })()""")
            if task_clicked:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Creator link did not reach the task page")
        for _ in range(100):
            if await evaluate("""location.pathname === '/interview/lobby' &&
                !localStorage.getItem('edgewise:research_event_retry_queue:' +
                    encodeURIComponent(JSON.parse(localStorage.getItem('edgewise-auth')).state.user.id))"""):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Creator task click did not reach the lobby or finish uploading")


        await call("Page.navigate", {"url": f"http://127.0.0.1:{proxy.server_port}/interview/lobby?type=semi"})
        for _ in range(100):
            if await evaluate("""(() => {
                const step = [...document.querySelectorAll('button')].find(b => b.textContent.includes('3. 面试轮数'));
                if (!step) return false;
                step.click();
                return true;
            })()"""):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Interview round settings did not load")

        await evaluate("""(() => {
            const kind = document.querySelector('option[value="hr"]').parentElement;
            kind.value = 'hr';
            kind.dispatchEvent(new Event('change', {bubbles: true}));
            const reverse = [...document.querySelectorAll('label')].find(l => l.textContent.includes('结尾反问'));
            reverse.querySelector('input').click();
        })()""")
        for count in (4, 2):
            await evaluate(f"""[...document.querySelectorAll('button')]
                .find(b => b.textContent.trim() === '{count} 轮').click()""")
            for _ in range(100):
                state = await evaluate("""(() => {
                    const kinds = [...document.querySelectorAll('option[value="hr"]')].map(o => o.parentElement.value);
                    const reverse = [...document.querySelectorAll('label')].find(l => l.textContent.includes('结尾反问'));
                    return {kinds, reverse: reverse.querySelector('input').checked};
                })()""")
                if len(state["kinds"]) == count:
                    break
                await asyncio.sleep(0.1)
            assert state == {"kinds": ["hr"] + ["standard"] * (count - 1), "reverse": True}, state

        await evaluate("performance.clearResourceTimings()")
        await open_path_in_document("/challenge")
        await click_button("投递入场 · 开始一血通关")
        await click_button("释放简历 · 进入 LGD 群面")
        for _ in range(100):
            completed_path = await evaluate(r"""performance.getEntriesByType('resource')
                .map(entry => new URL(entry.name).pathname)
                .find(path => /^\/api\/v1\/interview\/sessions\/[^/]+\/complete$/.test(path))""")
            if completed_path:
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("The challenge failed to save the first-stage result")
        challenge = await read_session(completed_path.split("/")[-2])
        assert challenge["metadata"]["permadeath_outcome"] == "gameover"
        for _ in range(100):
            if await evaluate("""performance.getEntriesByType('resource')
                .map(entry => new URL(entry.name))
                .some(url => url.pathname.endsWith('/research/survey/pending') && url.searchParams.get('context') === 'challenge')"""):
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("A saved challenge outcome did not trigger the survey check")

        await call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": login_script["identifier"]})
        await login_on_navigation(config["practice_account"]["user"], config["practice_account"]["access_token"])
        await call("Page.addScriptToEvaluateOnNewDocument", {
            "source": """localStorage.setItem('edgewise-settings', JSON.stringify({state: {ttsEnabled: false}, version: 0}));""",
        })
        question = config["practice_question"]
        await call("Page.navigate", {"url": f"http://127.0.0.1:{proxy.server_port}/questions/{question['id']}"})
        async def start_question(title):
            await click_button("开始面试")
            for _ in range(30):
                shown = await evaluate("""(document.querySelector('[aria-label="题目字幕"]') ||
                    document.querySelector('#interview-hero-heading'))?.textContent.trim()""")
                if title in (shown or ""):
                    return
                await asyncio.sleep(0.1)
            raise AssertionError((title, shown))

        await click_button("用这题练习")
        await start_question(question["title"])
        session_id = await evaluate("location.pathname.split('/').pop()")
        saved = await read_session(session_id)
        assert saved["metadata"]["question_ids"] == [question["id"]], saved["metadata"]["question_ids"]

        async def open_room_in_document(room_id, mode="room"):
            await open_path_in_document(f"/interview/{mode}/{room_id}")

        await evaluate("document.querySelector('textarea').focus()")
        await call("Input.insertText", {"text": "本场未提交的回答"})
        assert await evaluate("document.querySelector('textarea').value") == "本场未提交的回答"
        hr = config["hr_session"]
        await open_room_in_document(hr["id"])
        await start_question(hr["title"])
        assert await evaluate("document.querySelector('textarea').value") == ""
        write_path = f"/api/v1/interview/sessions/{hr['id']}/score-answer"
        proxy.delayed_session = write_path
        proxy.session_read = threading.Event()
        proxy.release_session = threading.Event()
        answer = "我先核对项目范围，和同事确认需求，再按期完成交付。"
        try:
            await evaluate("document.querySelector('textarea').focus()")
            await call("Input.insertText", {"text": answer})
            await evaluate("document.querySelector('[aria-label=发送回答]').click()")
            assert await asyncio.to_thread(proxy.session_read.wait, 5), write_path
            await evaluate("history.back()")
            await start_question(question["title"])
        finally:
            proxy.release_session.set()
            proxy.delayed_session = None
        assert await evaluate("document.querySelector('textarea').value") == ""
        await asyncio.sleep(2.5)
        left_room = await read_session(hr["id"])
        assert left_room["rounds"][0]["questions"][0]["answer"] == answer
        assert left_room["status"] != "completed", "A late answer acknowledgement completed the room after exit"

        structured_id = config["structured_id"]
        async def check_late_room_redirect(target_id, mode, expected_id):
            path = f"/api/v1/interview/sessions/{target_id}"
            timing = f"performance.getEntriesByName(location.origin + {json.dumps(path)}).length"
            previous_reads = await evaluate(timing)
            proxy.delayed_session = path
            proxy.session_read = threading.Event()
            proxy.release_session = threading.Event()
            try:
                await open_room_in_document(target_id, mode)
                assert await asyncio.to_thread(proxy.session_read.wait, 5), path
                await evaluate("history.back()")
                await start_question(question["title"])
            finally:
                proxy.release_session.set()
                proxy.delayed_session = None
            for _ in range(100):
                if await evaluate(timing) > previous_reads:
                    break
                await asyncio.sleep(0.05)
            else:
                raise RuntimeError(f"Delayed request did not finish: {path}")
            await evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            assert await evaluate("location.pathname") == f"/interview/room/{expected_id}"

        await check_late_room_redirect(structured_id, "room", session_id)
        for mode in ("structured", "oneway"):
            await check_late_room_redirect(hr["id"], mode, session_id)

        await open_room_in_document(hr["id"])
        await start_question(hr["title"])
        report_path = f"/api/v1/interview/sessions/{hr['id']}/complete"
        report_url = await evaluate("location.origin") + report_path
        proxy.fail_next_session = report_path
        await evaluate("document.querySelector('textarea').focus()")
        await call("Input.insertText", {"text": answer})
        await evaluate("document.querySelector('[aria-label=发送回答]').click()")
        for _ in range(100):
            if await evaluate("""[...document.querySelectorAll('button')].some(b =>
                ['重试保存报告', '会修订'].includes(b.textContent.trim()))"""):
                break
            await asyncio.sleep(0.1)
        assert proxy.fail_next_session is None
        assert not await evaluate("document.body.innerText.includes('是否根据反馈修订回答？')"), "Research prompt appeared after a failed save"
        assert (await read_session(hr["id"]))["status"] != "completed"
        await click_button("重试保存报告")
        for _ in range(80):
            if (await read_session(hr["id"]))["status"] == "completed":
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("Retry did not complete the active room")
        assert len(report_submissions) == 2 and report_submissions[0] == report_submissions[1]
        assert report_submissions[1]["transcript"][-1]["text"] == answer
        await click_button("跳过")
        assert await evaluate("location.pathname") == f"/analytics/report/{hr['id']}"

        await open_room_in_document(structured_id, "structured")
        await click_button("进入考场")
        await evaluate("document.querySelector('textarea').focus()")
        await call("Input.insertText", {"text": "结构化面试第一场草稿"})
        assert await evaluate("document.querySelector('textarea').value") == "结构化面试第一场草稿"
        second = config["other_structured_id"]
        proxy.fail_next_session = f"/api/v1/interview/sessions/{second}"
        await open_room_in_document(second, "structured")
        await click_button("重试")
        await click_button("进入考场")
        assert await evaluate("document.querySelector('textarea').value") == ""

        async def wait_for_report(room_id):
            for _ in range(100):
                if await evaluate("location.pathname") == f"/analytics/report/{room_id}":
                    return
                await asyncio.sleep(0.1)
            raise RuntimeError(f"Report did not open: {await evaluate('document.body.innerText')}")

        await open_path_in_document("/interview/structured/lobby")
        await click_button("开始结构化练习")
        await click_button("进入考场")
        structured_session_id = await evaluate("location.pathname.split('/').pop()")
        structured = await read_session(structured_session_id)
        assert structured["metadata"]["mode"] == "structured" and structured["rounds"][0]["type"] == "structured"
        structured_report = f"/api/v1/interview/sessions/{structured_session_id}/complete"
        report_url = await evaluate("location.origin") + structured_report
        report_submissions.clear()
        proxy.fail_next_session = structured_report
        questions = structured["rounds"][0]["questions"]
        assert questions
        for question_row in questions:
            title = json.dumps(question_row["title"])
            for _ in range(80):
                if await evaluate(f"""document.querySelector('textarea') &&
                    [...document.querySelectorAll('p')].some(p => p.textContent.trim() === {title})"""):
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError(f"Structured question did not advance: {title}")
            await evaluate("document.querySelector('textarea').focus()")
            await call("Input.insertText", {"text": answer})
            await click_button("提交并模拟评分")
            await click_button("下一题")
        await click_button("重试保存报告")
        await wait_for_report(structured_session_id)
        assert len(report_submissions) == 2 and report_submissions[0] == report_submissions[1]
        assert (await read_session(structured_session_id))["status"] == "completed"

        timed_structured_id = config["timed_structured_id"]
        await open_room_in_document(timed_structured_id, "structured")
        await click_button("进入考场")
        await wait_for_report(timed_structured_id)
        timed = await read_session(timed_structured_id)
        assert timed["metadata"]["structured_summary"]["reason"] == "time_up"

        oneway = config["legacy_oneway"]
        proxy.fail_next_session = f"/api/v1/interview/sessions/{oneway['id']}"
        await open_room_in_document(oneway["id"], "oneway")
        await click_button("重试")
        for _ in range(50):
            text = await evaluate("document.body.innerText")
            if oneway["title"] in text and "正式题 2 /" in text:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("One-way room did not restore the saved formal question")

        for _ in range(100):
            if await evaluate("Boolean(document.querySelector('textarea'))"):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError(f"One-way text review did not open: {await evaluate('document.body.innerText')}")
        await evaluate("document.querySelector('textarea').focus()")
        final_answer = "我对照验收标准逐项复查，修复了剩余问题并完成交付。"
        await call("Input.insertText", {"text": final_answer})
        await click_button("提交本题")
        await wait_for_report(oneway["id"])
        saved = await read_session(oneway["id"])
        questions = saved["rounds"][0]["questions"]
        expected = [message for q in questions for message in (
            {"role": "interviewer", "text": q["title"]}, {"role": "user", "text": q["answer"]},
        )]
        assert len(questions) == 2 and questions[1]["answer"] == final_answer, questions
        assert saved["metadata"]["transcript"] == expected, saved["metadata"]["transcript"]
        assert saved["metadata"]["messages"] == expected, saved["metadata"]["messages"]

        interrupted = config["interrupted_oneway_id"]
        completion_path = f"/api/v1/interview/sessions/{interrupted}/complete"
        report_url = await evaluate("location.origin") + completion_path
        report_submissions.clear()
        await open_room_in_document(interrupted, "oneway")
        proxy.fail_next_session = completion_path
        await click_button("生成报告")
        await click_button("重试生成报告")
        await wait_for_report(interrupted)
        assert len(report_submissions) == 2 and report_submissions[0] == report_submissions[1]
        assert proxy.fail_next_session is None
        # Reopening a completed interview should read its report without writing it again.
        proxy.fail_next_session = completion_path
        await open_room_in_document(interrupted, "oneway")
        await wait_for_report(interrupted)
        assert proxy.fail_next_session == completion_path
        proxy.fail_next_session = None

        await open_room_in_document(hr["id"], "oneway")
        await start_question(hr["title"])
        assert await evaluate("location.pathname") == f"/interview/room/{hr['id']}"

        demo, retry_demo = config["demo_ids"]
        complete_path = f"/api/v1/interview/sessions/{demo}/complete"
        # Compress only the room's one-second intervals in this browser document.
        await evaluate("""window.originalInterval = window.setInterval;
            window.setInterval = (fn, ms, ...args) => originalInterval(fn, ms === 1000 ? 8 : ms, ...args)""")
        proxy.delayed_session = complete_path
        proxy.session_read = threading.Event()
        proxy.release_session = threading.Event()
        try:
            await open_room_in_document(demo)
            assert await asyncio.to_thread(proxy.session_read.wait, 10), complete_path
            await open_room_in_document(hr["id"])
            await start_question(hr["title"])
        finally:
            proxy.release_session.set()
            proxy.delayed_session = None
        for _ in range(100):
            if await evaluate(f"performance.getEntriesByName(location.origin + {json.dumps(complete_path)}).length"):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("Demo completion response did not reach the browser")
        await evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        assert await evaluate("location.pathname") == f"/interview/room/{hr['id']}", await evaluate("location.pathname")

        saved = await read_session(demo)
        assert saved["status"] == "completed" and saved["duration_minutes"] == 3
        assert saved["metadata"]["transcript"] == saved["metadata"]["messages"]
        assert any(item["role"] == "user" for item in saved["metadata"]["transcript"])

        proxy.fail_next_session = f"/api/v1/interview/sessions/{retry_demo}/complete"
        await open_room_in_document(retry_demo)
        await click_button("重试保存")
        for _ in range(100):
            if await evaluate("location.pathname + location.search") == "/interview/lobby?continuity=1":
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("Acknowledged demo retry did not open the linked lobby")
        saved = await read_session(retry_demo)
        assert saved["status"] == "completed" and saved["duration_minutes"] == 3
        assert proxy.fail_next_session is None
        await evaluate("window.setInterval = window.originalInterval")

        try:
            for catalog_status in (200, 503):
                proxy.catalog_requests = 0
                proxy.catalog_status = catalog_status
                await call("Page.navigate", {
                    "url": f"http://127.0.0.1:{proxy.server_port}/interview/room/{config['legacy_english_id']}",
                })
                await start_question("Tell me about yourself.")
                assert proxy.catalog_requests > 0, catalog_status
        finally:
            proxy.catalog_status = None


try:
    with tempfile.TemporaryDirectory(prefix="edgewise-browser-") as directory:
        chrome = subprocess.Popen([
            chrome_bin, "--headless=new", "--disable-gpu",
            "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
            "--remote-allow-origins=*", f"--remote-debugging-port={debug_port}",
            f"--user-data-dir={directory}", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                try:
                    with urlopen(f"http://127.0.0.1:{debug_port}/json", timeout=1) as response:
                        page = next((tab for tab in json.load(response)
                                     if tab.get("type") == "page" and tab.get("url") == "about:blank"), None)
                    if page:
                        break
                except Exception:
                    pass
                if chrome.poll() is not None:
                    raise RuntimeError("Chrome exited before opening DevTools")
                time.sleep(0.1)
            else:
                raise RuntimeError("Chrome DevTools did not start")
            asyncio.run(exercise(page["webSocketDebuggerUrl"]))
        finally:
            chrome.terminate()
            chrome.wait(timeout=10)
finally:
    proxy.shutdown()
    proxy.server_close()

print("PASS: browser displayed and submitted the survey")
