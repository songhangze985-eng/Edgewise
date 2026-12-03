import json
import csv
import io
from datetime import datetime, timezone
import asyncio
import os
import shutil
import socket
import subprocess
import tempfile
import time
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

source = Path(__file__).resolve().parents[1] / "backend" / "app"
python = sys.executable
mongo_uri = os.environ.get("EDGEWISE_TEST_MONGO_URI")
mongo_db_name = f"edgewise_smoke_{uuid4().hex}"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port, path, body=None, token=None, *, method=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps(body).encode() if body is not None else None
    with urlopen(Request(f"http://127.0.0.1:{port}{path}", payload, headers, method=method), timeout=5) as response:
        return json.load(response)


def upload_smoke_resume(port, token, project):
    boundary = uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="sample.txt"\r\n'
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"测试候选人\n{project}\r\n--{boundary}--\r\n"
    ).encode()
    submit = Request(f"http://127.0.0.1:{port}/api/v1/resume/upload", body, {
        "Content-Type": f"multipart/form-data; boundary={boundary}", "Authorization": f"Bearer {token}",
    })
    with urlopen(submit, timeout=10) as response:
        assert response.status == 201
        return json.load(response)


async def check_resume_questions(port, token, env):
    from redis.asyncio import Redis

    first = upload_smoke_resume(port, token, "Python 数据项目")
    prefix = "/api/v1/questions"
    personal = prefix + "?scope=mine&type=resume_specific"
    first_ids = {q["id"] for q in request(port, personal, token=token)}
    assert len(first_ids) == 2
    uploads = await asyncio.gather(*(asyncio.to_thread(upload_smoke_resume, port, token, name) for name in ("Python 甲项目", "SQL 乙项目")))
    latest = max(uploads, key=lambda r: (r["uploaded_at"], r["id"]))
    project = latest["parsed_data"]["projects"][0]["name"]
    async with Redis.from_url(env["REDIS_URL"], decode_responses=True) as redis:
        await redis.delete(f"user:{first['user_id']}:resume_questions", "questions:all", "cache:questions:list_all")
    mine = request(port, personal, token=token)
    assert len(mine) == 2 and not (first_ids & {q["id"] for q in mine})
    for question in mine:
        loaded = request(port, f"{prefix}/{question['id']}", token=token)
        assert loaded["source_project"] == project
    public = request(port, prefix, token=token)
    assert public and all(q["type"] != "resume_specific" for q in public)
    assert request(port, f"{prefix}/{public[0]['id']}")["title"] == public[0]["title"]
    upload_smoke_resume(port, token, "本次无相关经历")
    assert request(port, personal, token=token) == []
    print("PASS: concurrent resume uploads selected one complete question batch after index loss; an empty batch retired it")


async def check_assessment_concurrency(port, token):
    prefix = "/api/v1/assessment/sessions"
    started = request(port, prefix, {}, token)
    answers = f"{prefix}/{started['id']}/answers"
    item_ids = [item["id"] for item in started["aptitude_items"][:2]]

    await asyncio.gather(*(
        asyncio.to_thread(request, port, answers, {
            "section": "aptitude", "item_id": item_id, "choice_index": 0,
        }, token)
        for item_id in item_ids
    ))
    completed = request(port, f"{prefix}/{started['id']}/complete", {}, token)
    assert [item["id"] for item in completed["aptitude_items"] if item["answered"]] == item_ids
    assert sum(row["answered"] for row in completed["report"]["aptitude"]["by_category"].values()) == 2
    print("PASS: assessment retained concurrent answers and scored both in the report")


async def check_experience_publication(port, token, admin_token, env):
    from redis.asyncio import Redis

    prefix = "/api/v1/experiences"
    submitted = request(port, prefix, {
        "company": "面经存储验证公司", "role": "产品经理", "stage": "一面", "date_month": "2026-01",
        "questions": ["团队如何验证产品优先级？"],
    }, token)
    experience_id = submitted["id"]
    reviewer = Path(__file__).resolve().parent / "autoloop" / "ugc-reviewer.py"
    cli = await asyncio.to_thread(
        subprocess.run, [python, str(reviewer), "--json"], env=env, capture_output=True, text=True, check=True,
    )
    audit = json.loads(cli.stdout)
    assert audit["data_source"] == "redis_live"
    assert {row["experience_id"] for row in audit["batch_reviews"]} == {experience_id}

    async with Redis.from_url(env["REDIS_URL"], decode_responses=True) as redis:
        await redis.delete("experiences:pending", f"experience:{experience_id}")
        queue = request(port, prefix + "/review-queue", token=admin_token)
        assert [row["id"] for row in queue] == [experience_id]
        try:
            request(port, f"{prefix}/{experience_id}")
            raise AssertionError("Pending experience was public")
        except HTTPError as exc:
            assert exc.code == 404

        async def approve():
            try:
                row = await asyncio.to_thread(
                    request, port, f"{prefix}/{experience_id}/review", {"decision": "approved"}, admin_token,
                )
                assert row["status"] == "approved"
                return 200
            except HTTPError as exc:
                return exc.code

        assert sorted(await asyncio.gather(approve(), approve())) == [200, 409]
        await redis.delete("experiences:approved", f"experience:{experience_id}")
        assert request(port, prefix + "/review-queue", token=admin_token) == []
        [public] = request(port, prefix)
        assert public["id"] == experience_id and public["author_id"] is None
    print("PASS: experience HTTP queues survived Redis index loss, concurrent review had one winner, and the CLI read its queue")


async def check_schedule_lifecycle(port, token, user_id, admin_token, env):
    from motor.motor_asyncio import AsyncIOMotorClient
    from redis.asyncio import Redis

    prefix = "/api/v1/schedule"
    migrate = "/api/v1/system/migrate-redis-to-mongo"
    legacy_id = "schedule-smoke-legacy"
    redis_key = f"schedule:{legacy_id}"
    legacy = {
        "id": legacy_id, "user_id": user_id, "company": "旧日程", "stage": "一面", "job_id": "",
        "at": "2030-01-01T11:00:00+08:00", "result": "待定", "note": "历史备注",
        "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
    }
    created = request(port, prefix, {"company": "新日程", "stage": "二面", "at": "2030-01-01T04:00:00Z"}, token)
    async with Redis.from_url(env["REDIS_URL"], decode_responses=True) as redis:
        await redis.hset(redis_key, mapping=legacy)
        report = request(port, migrate, {}, admin_token)
        assert report["migration"]["errors"] == 0, report
        assert [row["id"] for row in request(port, prefix, token=token)] == [legacy_id, created["id"]]
        assert all(row["id"] != legacy_id for row in request(port, prefix, token=admin_token))
        try:
            request(port, f"{prefix}/{legacy_id}", {"note": "其他账号的写入"}, admin_token, method="PATCH")
            raise AssertionError("Another account updated the schedule")
        except HTTPError as exc:
            assert exc.code == 403, exc.code

        await asyncio.gather(
            asyncio.to_thread(request, port, f"{prefix}/{legacy_id}", {"at": "2030-01-01T05:00:00Z"}, token, method="PATCH"),
            asyncio.to_thread(request, port, f"{prefix}/{legacy_id}", {"note": "两个并发字段"}, token, method="PATCH"),
        )
        [first, second] = request(port, prefix, token=token)
        assert first["id"] == created["id"]
        assert (second["id"], second["at"], second["note"]) == (legacy_id, "2030-01-01T05:00:00Z", "两个并发字段")

        delete = Request(f"http://127.0.0.1:{port}{prefix}/{legacy_id}",
                         headers={"Authorization": f"Bearer {token}"}, method="DELETE")
        with urlopen(delete, timeout=5) as response:
            assert response.status == 204
        mongo = AsyncIOMotorClient(env["MONGODB_URI"])
        try:
            stored = await mongo[env["MONGODB_DB_NAME"]].resumes_jobs.find_one({"_id": redis_key})
            assert {key: value for key, value in stored.items() if not key.startswith("_")} == {"deleted": True}
        finally:
            mongo.close()
        assert not await redis.exists(redis_key)
        await redis.hset(redis_key, mapping={**legacy, "updated_at": "2099-01-01T00:00:00Z"})
        await redis.zadd(f"user:{user_id}:schedule", {legacy_id: 1})
        assert request(port, migrate, {}, admin_token)["migration"]["errors"] == 0
        assert not await redis.exists(redis_key)
        assert await redis.zrange(f"user:{user_id}:schedule", 0, -1) == []
        assert request(port, prefix, token=token) == [created]
    print("PASS: HTTP schedule imports work without legacy indexes, concurrent edits merge, and deleted hashes stay retired")


async def check_job_lifecycle(port, token, user_id, admin_token, env):
    from motor.motor_asyncio import AsyncIOMotorClient
    from redis.asyncio import Redis

    prefix = "/api/v1/jobs"
    migrate = "/api/v1/system/migrate-redis-to-mongo"
    job_id, resume_id = "job-smoke-legacy", "job-smoke-resume"
    job_key = f"job:{job_id}"
    legacy = {
        "id": job_id, "user_id": user_id, "title": "职位数据分析师", "raw_text": "需要 Python 与 SQL。",
        "keywords": '["Python", "SQL"]', "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
    }
    created = request(port, prefix, {"raw_text": "数据工程师", "keywords": ["Spark"]}, token)
    async with Redis.from_url(env["REDIS_URL"], decode_responses=True) as redis:
        await redis.hset(job_key, mapping=legacy)
        assert request(port, migrate, {}, admin_token)["migration"]["errors"] == 0
        await redis.delete(job_key)
        assert [row["id"] for row in request(port, prefix, token=token)] == [created["id"], job_id]
        assert all(row["id"] != job_id for row in request(port, prefix, token=admin_token))

        mongo = AsyncIOMotorClient(env["MONGODB_URI"])
        try:
            collection = mongo[env["MONGODB_DB_NAME"]].resumes_jobs
            await collection.insert_one({"_id": f"resume:{resume_id}", "id": resume_id, "user_id": user_id,
                                         "parsed_data": {"skills": ["Python"]}})
            match_route = f"{prefix}/{job_id}/match?resume_id={resume_id}"
            match = request(port, match_route, token=token)
            assert (match["coverage"], match["jd_only"]) == (50.0, ["SQL"])
            try:
                request(port, match_route, token=admin_token)
                raise AssertionError("Another account saw the job match")
            except HTTPError as exc:
                assert exc.code == 403, exc.code

            schedule = request(port, "/api/v1/schedule", {
                "company": "职位关联验证", "stage": "一面", "at": "2030-02-01T09:00:00Z", "job_id": job_id,
            }, token)
            assert schedule["job_id"] == job_id
            session = request(port, "/api/v1/interview/sessions", {
                "job_id": job_id, "metadata": {"resume_id": resume_id}, "rounds": [{
                    "name": "岗位与简历", "question_count": 1,
                    "mix": {"general": 0, "resume_specific": 1, "professional": 0},
                }],
            }, token)
            assert session["position"] == legacy["title"]
            session_route = f"/api/v1/interview/sessions/{session['id']}"
            saved = request(port, session_route, token=token)["metadata"]["context_handoff"]["resume_json"]
            assert (saved["resume_id"], saved["core_tags"]) == (resume_id, ["Python"])
            probes = request(port, f"{session_route}/post-deep-dive-probes", {}, token)
            assert probes["resume_json"] == saved
            assert any(q.get("jd_align") == "gap_fill" and q.get("keywords") == ["SQL"]
                       for row in session["rounds"] for q in row["questions"])

            delete = Request(f"http://127.0.0.1:{port}{prefix}/{job_id}",
                             headers={"Authorization": f"Bearer {token}"}, method="DELETE")
            with urlopen(delete, timeout=5) as response:
                assert response.status == 204
            stored = await collection.find_one({"_id": job_key})
            assert {key: value for key, value in stored.items() if not key.startswith("_")} == {"deleted": True}
        finally:
            mongo.close()

        await redis.hset(job_key, mapping=legacy)
        await redis.sadd(f"user:{user_id}:jobs", job_id)
        assert request(port, migrate, {}, admin_token)["migration"]["errors"] == 0
        assert not await redis.exists(job_key)
        assert job_id not in await redis.smembers(f"user:{user_id}:jobs")
        assert request(port, prefix, token=token) == [created]
    print("PASS: HTTP jobs remained available to resume matching, interview rounds and scheduling after Redis key loss")


async def check_story_lifecycle(port, token, user_id, admin_token, env):
    from motor.motor_asyncio import AsyncIOMotorClient
    from redis.asyncio import Redis

    prefix = "/api/v1/stories"
    migrate = "/api/v1/system/migrate-redis-to-mongo"
    indexed, cached, unknown = "indexed-smoke", "cache-smoke", "unknown-smoke"
    base = {"user_id": user_id, "themes": ["leadership"], "updated_at": "2026-01-01T00:00:00Z"}
    mongo = AsyncIOMotorClient(env["MONGODB_URI"])
    try:
        collection = mongo[env["MONGODB_DB_NAME"]].resumes_jobs
        for story_id in (indexed, unknown):
            await collection.insert_one({**base, "_id": f"story:{story_id}", "id": story_id, "title": story_id})
        async with Redis.from_url(env["REDIS_URL"], decode_responses=True) as redis:
            key = f"user:{user_id}:stories"
            await redis.sadd(key, indexed)
            await redis.set(f"story:{cached}", json.dumps({**base, "id": cached, "title": cached}))
            assert request(port, migrate, {}, admin_token)["migration"]["errors"] == 0
            await redis.delete(key, f"story:{cached}")
            assert {row["id"] for row in request(port, prefix, token=token)} == {indexed, cached}
            assert not request(port, prefix, token=admin_token)
            try:
                request(port, f"{prefix}/{unknown}", {"title": "不能恢复"}, token, method="PATCH")
                raise AssertionError("An ambiguous historical story was displayed")
            except HTTPError as exc:
                assert exc.code == 404

            created = request(port, prefix, {"title": "故事持久化", "S": "背景", "T": "目标", "A": "动作",
                                             "R": "结果", "themes": ["teamwork"]}, token)
            story_id = created["id"]
            await asyncio.gather(
                asyncio.to_thread(request, port, f"{prefix}/{story_id}", {"title": "并发标题"}, token, method="PATCH"),
                asyncio.to_thread(request, port, f"{prefix}/{story_id}", {"R": "并发结果"}, token, method="PATCH"),
            )
            [updated] = [row for row in request(port, prefix, token=token) if row["id"] == story_id]
            assert (updated["title"], updated["R"]) == ("并发标题", "并发结果")
            assert request(port, f"{prefix}/{story_id}", token=token, method="DELETE") == {"message": "ok"}
            stored = await collection.find_one({"_id": f"story:{story_id}"})
            assert {field: value for field, value in stored.items() if not field.startswith("_")} == {"deleted": True}
            await redis.set(f"story:{story_id}", json.dumps({**created, "user_id": user_id}))
            await redis.sadd(key, story_id)
            assert request(port, migrate, {}, admin_token)["migration"]["errors"] == 0
            assert not await redis.exists(f"story:{story_id}")
            assert {row["id"] for row in request(port, prefix, token=token)} == {indexed, cached}
            events = [fields for _, fields in await redis.xrange(f"research:event:{user_id}")
                      if fields["event"] == "story.theme_coverage"]
            assert json.loads(events[-1]["props"])["story_count"] == 2
    finally:
        mongo.close()
    print("PASS: HTTP stories restored proven legacy records, merged edits and blocked deleted records from returning")


async def check_coding_concurrency(port):
    auth_path = "/api/v1/auth"
    credentials = {"email": "coding-smoke@example.test", "password": "Testing123!"}
    request(port, f"{auth_path}/register", {**credentials, "name": "Coding Smoke"})
    token = request(port, f"{auth_path}/login", credentials)["access_token"]
    prefix = "/api/v1/coding/sessions"
    started = request(port, prefix, {"mode": "interview"}, token)
    session_id = started["id"]
    question_id = started["rounds"][0]["questions"][0]["id"]
    attempts = [
        asyncio.to_thread(request, port, f"{prefix}/{session_id}/attempts", {
            "question_id": question_id, "language": "javascript", "source": source,
            "kind": "submit", "tests_passed": 2, "tests_total": 2,
        }, token)
        for source in ("first", "second")
    ]
    metadata = asyncio.to_thread(
        request, port, f"/api/v1/interview/sessions/{session_id}/metadata",
        {"metadata": {"smoke_tag": "kept"}}, token, method="PATCH",
    )
    await asyncio.gather(*attempts, metadata)
    completed = request(port, f"{prefix}/{session_id}/complete", {}, token)
    cached = request(port, f"/api/v1/interview/sessions/{session_id}", token=token)
    assert {item["source"] for item in completed["code_attempts"]} == {"first", "second"}
    assert cached["score"] == completed["score"] == 100
    assert cached["metadata"]["smoke_tag"] == "kept"
    assert cached["code_attempts"] == completed["code_attempts"]
    print("PASS: coding retained concurrent submissions and published the complete report")
    return token


async def check_practice_round_concurrency(port, token):
    interview = "/api/v1/interview/sessions"
    case = request(port, "/api/v1/case/sessions", {"case_id": "case_market_size"}, token)
    case_url = f"/api/v1/case/sessions/{case['id']}"
    await asyncio.gather(
        asyncio.to_thread(request, port, f"{case_url}/clarify", {
            "round_index": 0, "text": "目标市场是哪座城市？",
        }, token),
        asyncio.to_thread(request, port, f"{case_url}/step", {
            "round_index": 0, "step_id": "data", "answer": "按人群规模、渗透率和购买频次计算。",
        }, token),
    )
    question = request(port, f"{interview}/{case['id']}", token=token)["rounds"][0]["questions"][0]
    assert question["clarifications_log"][0]["matched"]
    assert question["case_steps"][0]["step"] == "data"

    negotiation = request(port, interview, {
        "rounds": [{"name": "Negotiation", "type": "negotiation", "reverse_qa": True}],
    }, token)
    room = f"{interview}/{negotiation['id']}"
    await asyncio.gather(
        asyncio.to_thread(request, port, f"{room}/negotiation/turn", {
            "round_index": 0, "message": "我希望税前月薪 22000 至 25000 元。",
        }, token),
        asyncio.to_thread(request, port, f"{room}/reverse-qa", {
            "round_index": 0, "questions": ["入职前三个月的目标是什么？"],
        }, token),
    )
    completed = request(port, f"{room}/complete", {"duration_minutes": 5}, token)
    assert completed["status"] == "completed"
    saved = completed["rounds"][0]
    assert len(saved["negotiation"]["turns"]) == len(saved["reverse_qa_items"]) == 1
    print("PASS: concurrent Case steps, clarifications, negotiations and reverse questions reached their reports")


def check_lgd_completion(port, token):
    interview = "/api/v1/interview/sessions"
    started = request(port, interview, {"type": "lgd"}, token)
    completed = request(port, f"{interview}/{started['id']}/complete", {
        "transcript": [
            {"role": "agent", "speaker": "小林", "text": "我建议从三方面分析。"},
            {"role": "user", "speaker": "你", "text": "同意小林。我们分工调研，我来写方案。还剩五分钟，建议先收敛两个优先方向。"},
        ],
        "metadata": {"user_role": "timekeeper"},
    }, token)
    report = request(port, "/api/v1/lgd/handoff", token=token)
    assert completed["status"] == "completed"
    assert completed["lgd_metrics"]["spoke"] is True
    assert report == completed["metadata"]["lgd_report"]
    print("PASS: LGD completion persisted the report and published the matching handoff")


async def check_practice_completion_with_withdrawal(port, token):
    from pymongo import MongoClient

    consent = "/api/v1/research/consent"
    sessions = "/api/v1/interview/sessions"
    accepted = await asyncio.gather(*(
        asyncio.to_thread(request, port, consent, {"accepted": True, "experiment_arm": "11"}, token)
        for _ in range(5)
    ))
    assert len({result["accepted_at"] for result in accepted}) == 1, accepted
    public_user = request(port, "/api/v1/auth/me", token=token)
    with MongoClient(mongo_uri) as mongo:
        db = mongo[mongo_db_name]
        record = db.users.find_one({"_id": f"user:{public_user['id']}"})
        assert record["experiment_assignment"] == public_user["experiment_assignment"]
        assert record["experiment_assignment"]["arm"] == "11"
        assert record["referral_incentive_assignment"]["type"] == public_user["referral_incentive"]
        assert db.research_events.count_documents({
            "user_id": public_user["id"], "event": "research.arm.assigned",
        }) == 1
        assert db.research_events.count_documents({
            "user_id": public_user["id"], "event": "research.consent.granted",
        }) == 1
    print("PASS: concurrent first consents saved one grant event, assignment and incentive")
    followup = request(port, sessions, {"type": "interview"}, token)
    followup_path = f"{sessions}/{followup['id']}"
    request(port, f"{followup_path}/complete", {"duration_minutes": 1}, token)
    followup_payload = {"viewed_feedback": True, "revised": True, "submission_id": "retry-smoke"}
    response = request(port, f"{followup_path}/research-followup", followup_payload, token)
    assert request(port, f"{followup_path}/research-followup", followup_payload, token) == response
    try:
        request(port, f"{followup_path}/research-followup", {**followup_payload, "revised": False}, token)
        raise AssertionError("A follow-up ID accepted a changed submission")
    except HTTPError as exc:
        assert exc.code == 409
    assert response["metadata"]["research_path"]["revised"] and "research_followup_deliveries" not in response
    with MongoClient(mongo_uri) as mongo:
        events = mongo[mongo_db_name].research_events
        for event in ("feedback.view", "answer.revise"):
            assert events.count_documents({"event": event, "props.session_id": followup["id"]}) == 1
    print("PASS: research follow-up retries kept one session update and one copy of each event")
    practice = request(port, sessions, {
        "type": "interview",
        "topic": "实验指派练习",
        "metadata": {"source": "experiment_assigned_practice", "task_continuity": "linked"},
    }, token)
    await asyncio.gather(
        asyncio.to_thread(request, port, f"{sessions}/{practice['id']}/complete", {"duration_minutes": 1}, token),
        asyncio.to_thread(request, port, consent, {"accepted": False}, token),
    )
    context = request(port, "/api/v1/research/experiment", token=token)
    assert context["experiment_practice_completed"] is True, context
    assert context["continuity_prefill"]["topic"] == practice["topic"], context
    current_consent = request(port, "/api/v1/auth/me", token=token)["research_consent"]
    assert current_consent["accepted"] is False, current_consent
    print("PASS: concurrent practice completion and consent withdrawal both reached their read endpoints")


async def check_legacy_invite_allocation(port, redis_port):
    from pymongo import MongoClient
    from redis.asyncio import from_url

    auth = "/api/v1/auth"
    credentials = {"email": "legacy-invite-smoke@example.test", "password": "Testing123!"}
    user = request(port, f"{auth}/register", {**credentials, "name": "Legacy invite smoke"})
    token = request(port, f"{auth}/login", credentials)["access_token"]
    with MongoClient(mongo_uri) as mongo:
        db = mongo[mongo_db_name]
        key = f"user:{user['id']}"
        assert db.users.update_one({"_id": key}, {"$unset": {"invite_code": ""}}).modified_count == 1
        old_index = f"index:user:invite_code:{user['invite_code']}"
        db.system_indexes.delete_one({"_id": old_index})
        async with from_url(f"redis://127.0.0.1:{redis_port}/0") as redis:
            await redis.delete(key, f"user:invite_code:{user['invite_code']}")
        profiles = await asyncio.gather(*(
            asyncio.to_thread(request, port, f"{auth}/me", token=token) for _ in range(5)
        ))
        code = db.users.find_one({"_id": key})["invite_code"]
        assert code and {profile["invite_code"] for profile in profiles} == {code}
        indexes = list(db.system_indexes.find({"user_id": user["id"], "invite_code": {"$exists": True}}))
        assert [index["invite_code"] for index in indexes] == [code], indexes
    print("PASS: concurrent legacy profiles resolved one committed invitation code")


async def check_posttest_completion_recovery(redis):
    from fastapi import HTTPException
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.schemas import ResearchConsentUpdate
    from app.research import events
    from app.research.survey_engine import get_pending_survey_items
    from app.services.research_service import get_posttest_status, set_research_consent, submit_posttest_answer
    from app.services.research_survey_service import run_daily_derive

    consent = {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"}
    due = "2026-01-08T00:00:00+00:00"
    users = mongo_store.collection("users")
    withdrawn = SimpleNamespace(id="posttest-withdrawal-smoke", is_admin=False)
    withdrawn_key = f"user:{withdrawn.id}"
    await set_json(redis, withdrawn_key, {"id": withdrawn.id, "research_consent": consent, "posttest_due_at": due})
    update_one = users.update_one

    async def withdraw_before_completion(query, update, **kwargs):
        if query.get("_id") == withdrawn_key and update.get("$set", {}).get("posttest_session_id"):
            await set_research_consent(redis, withdrawn, ResearchConsentUpdate(accepted=False))
        return await update_one(query, update, **kwargs)

    with patch.object(users, "update_one", side_effect=withdraw_before_completion):
        try:
            await submit_posttest_answer(redis, withdrawn, "同意撤回前提交的答卷")
            raise AssertionError("Posttest committed after withdrawal")
        except HTTPException as exc:
            assert exc.status_code == 409
    record = await users.find_one({"_id": withdrawn_key})
    assert record["research_consent"]["accepted"] is False and "posttest_session_id" not in record

    learner = SimpleNamespace(id="posttest-retry-smoke", is_admin=False)
    key = f"user:{learner.id}"
    await set_json(redis, key, {"id": learner.id, "research_consent": consent, "posttest_due_at": due})
    with patch("app.core.document_updates.refresh_json_cache", side_effect=OSError("publication interrupted")):
        try:
            await submit_posttest_answer(redis, learner, "可重试答卷")
            raise AssertionError("Expected cache publication failure")
        except OSError as exc:
            assert str(exc) == "publication interrupted"
    saved = await users.find_one({"_id": key})
    result = await submit_posttest_answer(redis, learner, "可重试答卷")
    assert await users.find_one({"_id": key}) == saved
    assert json.loads(await redis.get(key))["posttest_session_id"] == result["id"] == saved["posttest_session_id"]
    receipt = await mongo_store.collection("system_indexes").find_one({"_id": f"research:posttest-submission:{learner.id}"})
    assert receipt["status"] == "completed"
    print("PASS: posttest preserved a concurrent withdrawal and recovered cache publication without rewriting completion")

    learner = SimpleNamespace(id="posttest-event-smoke", is_admin=False)
    await set_json(redis, f"user:{learner.id}", {"id": learner.id, "research_consent": consent, "posttest_due_at": due})
    persist = events.persist_stream_event

    async def fail_open_storage(owner, event, *args, **kwargs):
        if event == "posttest.open":
            raise OSError("injected opening event storage failure")
        return await persist(owner, event, *args, **kwargs)

    with patch.object(events, "persist_stream_event", side_effect=fail_open_storage):
        first = await submit_posttest_answer(redis, learner, "事件中断时保存的答卷")
    assert (await get_posttest_status(redis, learner)).completed
    await run_daily_derive(redis, learner.id)
    repeat = await submit_posttest_answer(redis, learner, "事件中断时保存的答卷")
    assert repeat["id"] == first["id"]
    stream = await redis.xrange(f"research:event:{learner.id}")
    entry_ids = [entry_id for entry_id, fields in stream if fields["event"] == "posttest.open"]
    stored = await mongo_store.list_collection_docs("research_events", {"user_id": learner.id, "event": "posttest.open"})
    assert len(entry_ids) == 1 and [doc["stream_entry_id"] for doc in stored] == entry_ids
    assert stored[0]["ts"] == first["completed_at"] and stored[0]["props"]["due_at"] == due
    offered = await get_pending_survey_items(redis, learner.id)
    assert "J2" in [item["id"] for item in offered["items"]]
    print("PASS: posttest answers remained complete and daily derive repaired the original opening event and survey")


async def check_followup_event_recovery(redis, root, job_env):
    from fastapi import HTTPException
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.schemas import ResearchFollowupUpdate
    from app.models.session_records import SESSION_RESEARCH_DELIVERIES
    from app.research import events
    from app.research.auto_fields import get_auto_fields
    from app.services.research_followup import apply_research_followup

    user = SimpleNamespace(id="followup-retry-smoke", is_admin=False)
    await set_json(redis, f"user:{user.id}", {"id": user.id, "research_consent": {"accepted": True}})
    session_id = "followup-recovery-smoke"
    await set_json(redis, f"session:{session_id}", {"id": session_id, "user_id": user.id, "status": "completed"})
    payload = ResearchFollowupUpdate(viewed_feedback=True, revised=True, submission_id="after-store")
    persist = events.persist_stream_event

    async def interrupt_after_storage(owner, event, *args, **kwargs):
        await persist(owner, event, *args, **kwargs)
        if event == "answer.revise":
            raise OSError("confirmation interrupted")

    with patch.object(events, "persist_stream_event", side_effect=interrupt_after_storage):
        try:
            await apply_research_followup(redis, session_id, user, payload)
            raise AssertionError("Expected pending follow-up after storage interruption")
        except HTTPException as exc:
            assert exc.status_code == 503

    scheduler = root / "scripts" / "run_daily_derive.py"
    scheduler.parent.mkdir(exist_ok=True)
    shutil.copyfile(Path(__file__).with_name(scheduler.name), scheduler)
    job = await asyncio.to_thread(
        subprocess.run, [python, str(scheduler), "--json"], cwd=root / "backend", env=job_env,
        capture_output=True, text=True, timeout=30, check=True,
    )
    report = json.loads(job.stdout)
    assert report["source"] == "redis_live" and report["processed_users"] > 0, report
    durable = await mongo_store.find_by_cache_key(f"session:{session_id}")
    assert all("events" not in delivery for delivery in durable[SESSION_RESEARCH_DELIVERIES].values()), durable
    recovered = await apply_research_followup(redis, session_id, user, payload)
    assert recovered["metadata"]["research_path"]["revised"] is True
    stream = await redis.xrange(f"research:event:{user.id}")
    assert sum(row["event"] == "answer.revise" for _, row in stream) == 1
    persisted = await mongo_store.collection("research_events").count_documents({
        "user_id": user.id, "event": "answer.revise",
    })
    assert persisted == (await get_auto_fields(redis, user.id))["revision_count"] == 1
    print("PASS: daily derive recovered an abandoned follow-up without repeating the stream or derived count")


async def check_practice_event_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.session_records import SESSION_RESEARCH_DELIVERIES
    from app.research import events
    from app.services.case_service import handle_case_step_complete
    from app.services.research_survey_service import run_daily_derive
    from app.services.interview_answers import post_negotiation_turn, submit_reverse_qa

    user = SimpleNamespace(id="practice-events-smoke", is_admin=False)
    session_id = "practice-round-events-smoke"
    key = f"session:{session_id}"
    await set_json(redis, f"user:{user.id}", {
        "id": user.id, "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
    })
    await set_json(redis, key, {
        "id": session_id, "user_id": user.id, "status": "in_progress",
        "rounds": [
            {"type": "case", "questions": [{"case_id": "case_market_size"}]},
            {"type": "negotiation", "reverse_qa": True,
             "negotiation": {"initial_offer": 20000, "state": "presented"}},
        ],
    })
    with patch.object(events, "persist_stream_event", side_effect=OSError("practice event storage unavailable")):
        assert (await handle_case_step_complete(
            redis, session_id, user, round_index=0, step_id="data", answer="按市场规模估算。",
        ))["step_id"] == "data"
        assert (await post_negotiation_turn(
            redis, session_id, user, round_index=1, message="我可以接受",
        ))["done"]
        assert (await submit_reverse_qa(redis, session_id, user, round_index=1, questions=[]))["sample_only"]

    await run_daily_derive(redis, user.id)
    stream = await redis.xrange(f"research:event:{user.id}")
    names = [row["event"] for _, row in stream]
    assert sorted(names) == sorted(["case.step_completed", "negotiation.turn", "negotiation.turns", "reverse_qa.count"])
    assert names.index("negotiation.turn") < names.index("negotiation.turns")
    stored = await mongo_store.list_collection_docs("research_events", {"user_id": user.id})
    assert {row["stream_entry_id"] for row in stored} == {event_id for event_id, _ in stream}
    saved = await mongo_store.find_by_cache_key(key)
    assert saved["status"] == "in_progress" and not saved[SESSION_RESEARCH_DELIVERIES]
    print("PASS: round evidence recovered every event from an in-progress practice without duplicates")


async def check_coding_event_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.schemas import CodingAttemptRecord, CodingExplainUpdate
    from app.models.session_records import SESSION_RESEARCH_ACTORS, SESSION_RESEARCH_DELIVERIES
    from app.research import event_delivery, events
    from app.services.coding_session import patch_explain_transcript, record_coding_attempt
    from app.services.research_survey_service import run_daily_derive

    owner = SimpleNamespace(id="coding-event-owner", is_admin=False)
    admin = SimpleNamespace(id="coding-event-delegate", is_admin=True)
    session_id = "coding-events-smoke"
    for user in (owner, admin):
        await set_json(redis, f"user:{user.id}", {
            "id": user.id, "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
        })
    await set_json(redis, f"session:{session_id}", {
        "id": session_id, "user_id": owner.id, "type": "coding", "status": "in_progress",
        "date": "2026-01-01", "time": "10:00", "created_at": "2026-01-01T10:00:00Z",
        "updated_at": "2026-01-01T10:00:00Z", "rounds": [{"questions": [{"id": "question"}]}],
    })
    with (
        patch.object(events, "persist_stream_event", side_effect=OSError("coding event storage unavailable")),
        patch.object(event_delivery, "persist_stream_event", side_effect=OSError("coding event storage unavailable")),
    ):
        for user, kind in ((owner, "run"), (admin, "submit")):
            assert (await record_coding_attempt(session_id, CodingAttemptRecord(
                question_id="question", language="javascript", source="function solve() { return 2; }",
                kind=kind, tests_passed=2, tests_total=2,
            ), user, redis))["ok"]
        explanation = await patch_explain_transcript(
            session_id, CodingExplainUpdate(transcript="linear complexity"), admin, redis,
        )
        assert explanation.explain_transcript == "linear complexity"
        assert SESSION_RESEARCH_ACTORS not in explanation.model_dump()

    research_events = mongo_store.collection("research_events")
    assert await research_events.count_documents({"props.session_id": session_id}) == 0
    await run_daily_derive(redis, admin.id)
    stored = await research_events.find_many({"props.session_id": session_id})
    assert sorted((row["user_id"], row["event"]) for row in stored) == [
        (admin.id, "coding.explain_words"), (admin.id, "coding.submit"),
    ]
    await run_daily_derive(redis, owner.id)
    await run_daily_derive(redis, admin.id)
    assert await research_events.count_documents({"props.session_id": session_id}) == 3
    saved = await mongo_store.find_by_cache_key(f"session:{session_id}")
    assert not saved[SESSION_RESEARCH_ACTORS] and not saved[SESSION_RESEARCH_DELIVERIES]
    print("PASS: coding activity recovered exactly once for each initiating account through scoped daily derive")


async def check_scoring_event_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.session_records import SESSION_FIRST_VALID_ANSWER
    from app.research import events
    from app.services.research_survey_service import run_daily_derive
    from app.services.interview_answers import score_interview_answer

    user = SimpleNamespace(id="scoring-event-owner", is_admin=False)
    session_id = "scoring-events-smoke"
    key = f"session:{session_id}"
    await set_json(redis, f"user:{user.id}", {
        "id": user.id, "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
    })
    await set_json(redis, key, {
        "id": session_id, "user_id": user.id, "status": "in_progress", "created_at": "2026-01-02T00:00:00+00:00",
        "metadata": {"research_eligible": True},
        "rounds": [{"type": "structured", "questions": [{"id": "question", "type": "structured",
                                                         "title": "请说明如何安排相互冲突的任务。"}]}],
    })
    with patch.object(events, "persist_stream_event", side_effect=OSError("score event storage unavailable")):
        result = await score_interview_answer(
            redis, session_id, user, round_index=0, question_index=0,
            answer_text="我会先与负责人核对截止时间和影响，再明确优先级及反馈节点。",
        )
        assert result["structured_score"]["panel"]
    first = (await mongo_store.find_by_cache_key(key))[SESSION_FIRST_VALID_ANSWER]
    assert first["question_index"] == 0 and first["source"] == "score_answer_validity_check"

    await run_daily_derive(redis, user.id)
    await run_daily_derive(redis, user.id)
    await score_interview_answer(redis, session_id, user, round_index=0, question_index=0, answer_text="简短")
    stream = await redis.xrange(f"research:event:{user.id}")
    assert [row["event"] for _, row in stream] == ["structured.category_score", "question.invalid", "structured.category_score"]
    stored = await mongo_store.collection("research_events").find_many({"user_id": user.id})
    assert {row["stream_entry_id"] for row in stored} == {event_id for event_id, _ in stream}
    assert (await mongo_store.find_by_cache_key(key))[SESSION_FIRST_VALID_ANSWER] == first
    print("PASS: committed scoring recovered its events and preserved the first valid answer through later attempts")


async def check_feedback_survey_confirmation(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research.pipeline import emit_server_event
    from app.services.research_survey_service import ingest_events

    user = SimpleNamespace(id="feedback-confirmation-smoke")
    await set_json(redis, f"user:{user.id}", {"id": user.id, "research_consent": {"accepted": True}})
    item = {"event": "feedback.view", "props": {"_client_event_id": "followup-ack-smoke"}}
    receipts = mongo_store.collection("system_indexes")
    update_one = receipts.update_one

    async def interrupt_confirmation(query, update, **kwargs):
        if update.get("$set", {}).get("status") == "accepted":
            raise OSError("confirmation interrupted")
        return await update_one(query, update, **kwargs)

    with patch.object(receipts, "update_one", side_effect=interrupt_confirmation):
        _, _, outcomes = await ingest_events(redis, user, [item])
    assert outcomes[0]["status"] == "retry"
    await emit_server_event(redis, user.id, "feedback.view")
    _, ids, outcomes = await ingest_events(redis, user, [item])
    assert outcomes == [{"status": "accepted", "event_id": ids[0]}]
    state = await mongo_store.find_by_cache_key(f"survey:state:{user.id}")
    assert state["trigger_counts"]["feedback_view_count"] == 2
    stream = [event["event"] for _, event in await redis.xrange(f"research:event:{user.id}")]
    assert stream.count("feedback.view") == 2 and stream.count("survey.enqueued") == 1
    print("PASS: feedback receipt resumed after confirmation loss without repeating the survey count")


async def check_probe_counter_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research.auto_fields import get_auto_fields
    from app.services.research_survey_service import ingest_events

    user = SimpleNamespace(id="probe-counter-smoke")
    await set_json(redis, f"user:{user.id}", {"id": user.id, "research_consent": {"accepted": True}})
    first = {"event": "revision.probe_answered", "props": {"_client_event_id": "first-probe-smoke"}}
    second = {"event": "interview.followup.answer", "props": {"_client_event_id": "second-probe-smoke"}}
    counters = mongo_store.collection("surveys")
    write_counter = counters.update_one
    receipts = mongo_store.collection("system_indexes")
    write_receipt = receipts.update_one

    async def lose_increment(query, update, **kwargs):
        if "fields.variant_followups_done" in update.get("$set", {}):
            raise OSError("counter write interrupted")
        return await write_counter(query, update, **kwargs)

    async def lose_checkpoint(query, update, **kwargs):
        if query.get("phase") == "dispatching" and update.get("$set") == {"phase": "derived"}:
            raise OSError("derivation checkpoint interrupted")
        return await write_receipt(query, update, **kwargs)

    with patch.object(counters, "update_one", side_effect=lose_increment):
        _, _, outcomes = await ingest_events(redis, user, [first])
    assert outcomes[0]["status"] == "retry"
    assert "variant_followups_done" not in await get_auto_fields(redis, user.id)
    with patch.object(receipts, "update_one", side_effect=lose_checkpoint):
        _, _, outcomes = await ingest_events(redis, user, [first])
    assert outcomes[0]["status"] == "retry"
    assert (await get_auto_fields(redis, user.id))["variant_followups_done"] == 1

    _, _, outcomes = await ingest_events(redis, user, [second])
    assert outcomes[0]["status"] == "accepted"
    queued = await asyncio.gather(*(ingest_events(redis, user, [first]) for _ in range(2)))
    assert sum(result[2][0]["status"] == "accepted" for result in queued) == 1
    _, _, outcomes = await ingest_events(redis, user, [first])
    assert outcomes[0]["status"] == "duplicate"
    auto = await get_auto_fields(redis, user.id)
    assert (auto["variant_followups_done"], auto["F2d"]) == (2, 2)
    stream = await redis.xrange(f"research:event:{user.id}")
    assert [row["event"] for _, row in stream] == [first["event"], second["event"]]
    assert await mongo_store.collection("research_events").count_documents({"user_id": user.id}) == 2
    print("PASS: probe counter resumed before and after MongoDB commits without duplicating either event")


async def check_qualified_activation_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research.auto_fields import get_auto_fields, get_auto_metadata, pending_qualified_activations
    from app.research.events import read_event_stream
    from app.research.keys import auto_hash_key
    from app.research.pipeline import emit_server_event
    from app.services.research_survey_service import run_daily_derive
    from app.services.task_stats_service import get_task_stats

    invitee, inviter = "activation-smoke-invitee", "activation-smoke-inviter"
    consent = {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"}
    await set_json(redis, f"user:{invitee}", {"id": invitee, "research_consent": consent, "referred_by": inviter})
    await set_json(redis, f"user:{inviter}", {"id": inviter, "research_consent": consent, "referral_incentive": "cash"})
    await emit_server_event(redis, invitee, "task_page.viewed", {"slug": "activation-smoke-task"})
    await emit_server_event(redis, invitee, "interview.answer.submit", {"text_length": 42})
    await emit_server_event(redis, invitee, "answer.revise")

    records = mongo_store.collection("surveys")
    write = records.update_one

    async def fail_before_inviter_counter(query, update, **kwargs):
        if "fields.referral_qualified_invitees" in update.get("$set", {}):
            raise OSError("inviter counter unavailable")
        return await write(query, update, **kwargs)

    with patch.object(records, "update_one", side_effect=fail_before_inviter_counter):
        await asyncio.gather(*(emit_server_event(redis, invitee, "feedback.view") for _ in range(2)))
    assert (await get_auto_fields(redis, invitee))["qualified_activation"] == 1
    assert await redis.hget(auto_hash_key(invitee), "qualified_activation") == "1"
    assert (await get_task_stats(redis, "activation-smoke-task"))["qualified_activation"] == 1
    assert "referral_qualified_invitees" not in await get_auto_fields(redis, inviter)

    evaluate = redis.eval

    async def lose_reward_confirmation(script, *args):
        result = await evaluate(script, *args)
        if "RPUSH" in script:
            raise OSError("connection lost after recording reward")
        return result

    with patch.object(redis, "eval", side_effect=lose_reward_confirmation):
        await run_daily_derive(redis, inviter)
    assert len([row async for row in pending_qualified_activations(inviter)]) == 1
    await asyncio.gather(run_daily_derive(redis, invitee), run_daily_derive(redis, inviter))
    assert [row async for row in pending_qualified_activations(invitee)] == []
    assert (await get_task_stats(redis, "activation-smoke-task"))["qualified_activation"] == 1
    assert (await get_auto_fields(redis, inviter))["referral_qualified_invitees"] == 1
    [raw] = await redis.lrange(f"research:reward:{inviter}", 0, -1)
    reward = json.loads(raw)
    assert reward["incentive_type"] == "cash" and reward["props"] == {"invitee_id": invitee}
    [event] = await read_event_stream(redis, inviter)
    assert event["event"] == "referral.qualified_activation"
    assert event["props"]["source_event_id"] == (await get_auto_metadata(redis, invitee))["qualified_activation"]["source_event_id"]
    print("PASS: one qualified activation survived concurrent views, counter interruption and a lost reward reply")


async def check_revision_event_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.session_records import SESSION_RESEARCH_DELIVERIES
    from app.research import events
    from app.research.auto_fields import get_auto_fields, set_auto_field
    from app.services.research_survey_service import run_daily_derive
    from app.services.revision_service import apply_revision_decision

    user = SimpleNamespace(id="revision-event-smoke", is_admin=False)
    session_id = "revision-event-smoke"
    cycle = "2026-01-01T00:00:00+00:00"
    await set_json(redis, f"user:{user.id}", {
        "id": user.id, "research_consent": {"accepted": True, "accepted_at": cycle},
    })
    await set_json(redis, f"session:{session_id}", {
        "id": session_id, "user_id": user.id, "status": "in_progress", "created_at": cycle,
        "rounds": [{"type": "standard", "questions": [{
            "id": "q1", "type": "general", "revision": {"status": "feedback_ready"},
        }]}],
    })
    await set_auto_field(redis, user.id, "F2a", 1)
    with patch.object(events, "persist_stream_event", side_effect=OSError("event storage interrupted")):
        response = await apply_revision_decision(
            redis, session_id, "q1", user, round_index=0, question_index=0, decision="revise",
            revised_text="通过转化率对比和用户访谈验证改进。", probe_answer="对照各渠道的数据。", feedback_viewed=True,
        )
    assert response["revision"]["status"] == "revised"
    [(original_event_id, _)] = await redis.xrange(f"research:event:{user.id}")

    receipts = mongo_store.collection("system_indexes")
    write_receipt = receipts.update_one

    async def lose_revision_checkpoint(query, update, **kwargs):
        if query["_id"].endswith(":revision.submitted") and update.get("$set") == {"phase": "derived"}:
            raise OSError("confirmation lost after committing revision fields")
        return await write_receipt(query, update, **kwargs)

    with patch.object(receipts, "update_one", side_effect=lose_revision_checkpoint):
        await run_daily_derive(redis, user.id)
    assert (await get_auto_fields(redis, user.id))["revision_count"] == 2
    await asyncio.gather(run_daily_derive(redis, user.id), run_daily_derive(redis, user.id))
    await run_daily_derive(redis, user.id)

    stream = await redis.xrange(f"research:event:{user.id}")
    assert stream[0][0] == original_event_id
    assert [row["event"] for _, row in stream] == [
        "revision.decision", "revision.submitted", "answer.revise", "revision.probe_answered",
        "interview.followup.answer", "revision.feedback_shown", "feedback.view", "survey.enqueued",
    ]
    stored = await mongo_store.collection("research_events").find_many({"user_id": user.id})
    assert {row["stream_entry_id"] for row in stored} == {event_id for event_id, _ in stream}
    auto = await get_auto_fields(redis, user.id)
    assert (auto["revision_count"], auto["variant_followups_done"], auto["qualified_activation"]) == (3, 2, 1)
    state = await mongo_store.find_by_cache_key(f"survey:state:{user.id}")
    assert state["trigger_counts"]["feedback_view_count"] == 1
    saved = await mongo_store.find_by_cache_key(f"session:{session_id}")
    assert len(saved["rounds"][0]["questions"][0]["attempts"]) == 1 and saved[SESSION_RESEARCH_DELIVERIES] == {}
    print("PASS: a committed revision recovered its ordered events, auto counters and survey without repeating effects")


async def check_story_event_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.research import event_delivery, events
    from app.services.research_survey_service import run_daily_derive
    from app.services.story_service import create_story, delete_story, update_story

    owner = "story-recovery-smoke"
    stream_key = f"research:event:{owner}"
    with (
        patch.object(events, "persist_stream_event", side_effect=OSError("event storage interrupted")),
        patch.object(event_delivery, "persist_stream_event", side_effect=OSError("event storage interrupted")),
    ):
        story = await create_story(redis, owner, title="故事", situation="背景", task="目标", action="动作",
                                   result="结果", themes=["leadership"])
        await update_story(redis, owner, story["id"], themes=["teamwork"])
        await delete_story(redis, owner, story["id"])
    [original] = await redis.xrange(stream_key)
    await run_daily_derive(redis, "unrelated-story-recovery-account")
    assert await redis.xrange(stream_key) == [original]
    await asyncio.gather(run_daily_derive(redis, owner), run_daily_derive(redis, owner))
    await run_daily_derive(redis, owner)
    stream = await redis.xrange(stream_key)
    assert stream[0] == original
    assert [row["event"] for _, row in stream] == [
        "story.created", "story.theme_coverage", "story.theme_coverage", "story.theme_coverage",
    ]
    snapshots = [json.loads(row["props"]) for _, row in stream[1:]]
    assert [(row["story_count"], row["coverage"]["leadership"], row["coverage"]["teamwork"])
            for row in snapshots] == [(1, 1, 0), (1, 0, 1), (0, 0, 0)]
    saved = await mongo_store.collection("research_events").find_many({"user_id": owner})
    assert {row["stream_entry_id"] for row in saved} == {stream_id for stream_id, _ in stream}
    assert await mongo_store.find_by_cache_key(f"story:{story['id']}") == {"deleted": True}
    print("PASS: committed story events recovered across deletion with the original stream ID and coverage snapshots")


async def check_expired_event_append(redis):
    from app.core.migration import migrate_redis_to_mongo
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research.auto_fields import get_auto_fields
    from app.services.research_survey_service import ingest_events

    receipts = mongo_store.collection("system_indexes")
    update_one = receipts.update_one

    async def lose_checkpoint(query, update, **kwargs):
        if update.get("$set", {}).get("phase") == "stream_appended":
            raise OSError("injected interruption after stream append")
        return await update_one(query, update, **kwargs)

    for migrated in (False, True):
        user = SimpleNamespace(id=f"expired-append-smoke-{int(migrated)}")
        await set_json(redis, f"user:{user.id}", {"id": user.id, "research_consent": {"accepted": True}})
        stream_key = f"research:event:{user.id}"
        item = {"event": "nav.change", "props": {"reselect": True, "_client_event_id": "before-checkpoint"}}
        with patch.object(receipts, "update_one", side_effect=lose_checkpoint):
            _, _, outcomes = await ingest_events(redis, user, [item])
        assert outcomes[0]["status"] == "retry"
        [(event_id, payload)] = await redis.xrange(stream_key)
        receipt_key = payload["append_receipt"]
        await receipts.update_one(
            {"_id": receipt_key.removesuffix(":stream")},
            {"$set": {"started_at": "2000-01-01T00:00:00+00:00"}},
            upsert=False,
        )
        await redis.delete(receipt_key)
        if migrated:
            assert (await migrate_redis_to_mongo(redis, mongo_store))["errors"] == 0
            await redis.delete(stream_key)
        _, ids, outcomes = await ingest_events(redis, user, [item])
        assert ids == [event_id] and outcomes == [{"status": "accepted", "event_id": event_id}]
        _, _, duplicate = await ingest_events(redis, user, [item])
        assert duplicate == [{"status": "duplicate", "event_id": event_id}]
        assert len(await redis.xrange(stream_key)) == (0 if migrated else 1)
        events = mongo_store.collection("research_events")
        assert await events.count_documents({"user_id": user.id, "_append_receipt": receipt_key}) == 1
        assert (await get_auto_fields(redis, user.id))["entry_reselect_count"] == 1
    print("PASS: expired append receipts reused exact evidence from Redis and from MongoDB after migration")


async def check_session_history_recovery(redis):
    from app.core.index_store import index_add_user_session
    from app.core.mongo_client import mongo_store
    from app.services.dashboard_service import get_recent_sessions
    from app.services.org_mentor_shares import get_mentor_visible_sessions

    owner = "session-history-smoke"
    stamp = "2026-11-01T12:00:00Z"
    session = {
        "user_id": owner, "status": "completed", "type": "interview", "date": "2026-11-01", "time": "12:00",
        "created_at": stamp, "updated_at": stamp,
    }
    indexed, unindexed = "history-indexed", "history-unindexed"
    for sid in (indexed, unindexed):
        await mongo_store.upsert_by_cache_key(f"session:{sid}", {**session, "id": sid})
    await index_add_user_session(redis, owner, indexed, 1)
    await mongo_store.upsert_by_cache_key(f"lgd_report:{owner}", {**session, "id": "history-report"})
    await redis.zadd(f"user:{owner}:sessions", {"history-missing": 3_000_000_000})
    recent = await get_recent_sessions(redis, owner, limit=1)
    assert [row.id for row in recent] == [unindexed]
    mentor = await get_mentor_visible_sessions(redis, owner, {"share_with_mentor": True, "share_scope": "all"})
    assert [row["id"] for row in mentor] == [unindexed, indexed]
    print("PASS: partial session indexes recovered the owner's durable history before dashboard and mentor pagination")


async def check_mixed_account_key_migration(redis):
    from app.core.index_store import get_all_user_ids, get_referral_invitee_ids
    from app.core.migration import migrate_redis_to_mongo
    from app.core.mongo_client import mongo_store

    user_id = "migration-layout-smoke"
    account = f"user:{user_id}"
    upload = f"{account}:question_upload:historical-upload"
    consent = f"{account}:org_consent"
    sessions = f"{account}:sessions"
    assessments = f"{account}:assessments"
    experiences = f"{account}:experiences"
    revision_stats = f"{account}:revision_stats"
    schedule = f"{account}:schedule"
    await redis.set(account, json.dumps({"id": user_id, "referred_by": "migration-inviter"}))
    await redis.set(upload, json.dumps({"id": "historical-upload"}))
    await redis.set(consent, json.dumps({"org_id": "historical-org"}))
    await redis.zadd(sessions, {"historical-session": 1})
    await redis.zadd(assessments, {"assessment-1": 2})
    await redis.sadd(experiences, "experience-1")
    await redis.hset(revision_stats, "revised_total", "3")
    await redis.zadd(schedule, {"schedule-1": 4})

    first = await migrate_redis_to_mongo(redis, mongo_store)
    second = await migrate_redis_to_mongo(redis, mongo_store)
    assert first["errors"] == second["errors"] == 0
    assert (await mongo_store.find_by_cache_key(account))["id"] == user_id
    assert (await mongo_store.find_by_cache_key(upload))["id"] == "historical-upload"
    assert (await mongo_store.find_by_cache_key(consent))["org_id"] == "historical-org"
    assert (await mongo_store.find_by_cache_key(sessions))["scores"] == {"historical-session": 1}
    assert await redis.zrange(assessments, 0, -1) == ["assessment-1"]
    assert await redis.smembers(experiences) == {"experience-1"}
    assert await redis.hget(revision_stats, "revised_total") == "3"
    assert await redis.zrange(schedule, 0, -1) == ["schedule-1"]
    directory = await get_all_user_ids(redis)
    assert user_id in directory and "historical-upload" not in directory
    assert await get_referral_invitee_ids(redis, "migration-inviter") == {user_id}
    print("PASS: mixed-key migration preserved upload receipts and recovered only account IDs for directory and referrals")


async def check_consent_event_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.schemas import ResearchConsentUpdate
    from app.research import events
    from app.research.survey_engine import get_pending_survey_items
    from app.services.research_service import set_research_consent
    from app.services.research_survey_service import run_daily_derive

    user = SimpleNamespace(id="consent-delivery-smoke")
    await set_json(redis, f"user:{user.id}", {"id": user.id, "invite_code": "ALREADY", "experiment_assignment": {"arm": "00"}})
    persist = events.persist_stream_event

    async def fail_grant_storage(user_id, name, *args, **kwargs):
        if name == "research.consent.granted":
            raise OSError("injected outage publishing committed consent")
        return await persist(user_id, name, *args, **kwargs)

    with patch.object(events, "persist_stream_event", side_effect=fail_grant_storage):
        accepted = await set_research_consent(redis, user, ResearchConsentUpdate(accepted=True))
    assert accepted.accepted
    assert (await get_pending_survey_items(redis, user.id))["items"] == []
    await run_daily_derive(redis, user.id)
    repeated = await set_research_consent(redis, user, ResearchConsentUpdate(accepted=True))
    assert repeated == accepted
    offered = await get_pending_survey_items(redis, user.id)
    assert [item["id"] for item in offered["items"]] == ["A1", "A2", "A3"]
    stream = await redis.xrange(f"research:event:{user.id}")
    grant_ids = [entry_id for entry_id, fields in stream if fields["event"] == "research.consent.granted"]
    grants = await mongo_store.list_collection_docs(
        "research_events", {"user_id": user.id, "event": "research.consent.granted"},
    )
    assert len(grant_ids) == len(grants) == 1 and grants[0]["stream_entry_id"] == grant_ids[0]
    assert grants[0]["ts"] == repeated.accepted_at
    print("PASS: daily derive recovered committed consent and queued the initial survey without repeating the grant")


async def check_survey_cycle_withdrawal(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.models.schemas import ResearchConsentUpdate
    from app.research.keys import survey_state_key
    from app.research.survey_engine import enqueue_trigger, get_pending_survey_items, get_survey_state, handle_survey_trigger_event
    from app.services import research_service
    from app.services.research_survey_service import run_daily_derive

    user = SimpleNamespace(id="survey-cycle-smoke")
    await set_json(redis, f"user:{user.id}", {
        "id": user.id, "invite_code": "ALREADY", "experiment_assignment": {"arm": "00"},
        "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
    })
    await enqueue_trigger(redis, user.id, "feedback_view_first")
    assert (await get_pending_survey_items(redis, user.id))["items"]
    cleanup = research_service.clear_survey_on_withdraw
    started, release = asyncio.Event(), asyncio.Event()
    writing, resume = asyncio.Event(), asyncio.Event()
    surveys = mongo_store.collection("surveys")
    update = surveys.update_one
    old_state = f"survey:state:{user.id}"

    async def delayed_cleanup(*args):
        started.set()
        await release.wait()
        await cleanup(*args)

    async def delayed_state_write(query, *args, **kwargs):
        if query.get("_id") == old_state:
            writing.set()
            await resume.wait()
        return await update(query, *args, **kwargs)

    with patch.object(surveys, "update_one", side_effect=delayed_state_write):
        late_state = asyncio.create_task(handle_survey_trigger_event(redis, user.id, "agent.message.user"))
        try:
            await asyncio.wait_for(writing.wait(), 5)
            with patch.object(research_service, "clear_survey_on_withdraw", side_effect=delayed_cleanup):
                withdrawal = asyncio.create_task(
                    research_service.set_research_consent(redis, user, ResearchConsentUpdate(accepted=False)),
                )
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    accepted = await research_service.set_research_consent(redis, user, ResearchConsentUpdate(accepted=True))
                    await handle_survey_trigger_event(redis, user.id, "agent.message.user")
                    for _ in range(2):
                        offered = await get_pending_survey_items(redis, user.id)
                        assert [item["id"] for item in offered["items"]] == ["A1", "A2", "A3"]
                        assert offered["answer_context"]["consent_accepted_at"] == accepted.accepted_at
                finally:
                    release.set()
                    await withdrawal
        finally:
            resume.set()
            await late_state
    assert await mongo_store.find_by_cache_key(old_state) is None
    assert await mongo_store.find_by_cache_key(f"survey:queue:{user.id}") is None

    # Model a process stopping after it writes and before its scope check.
    old_quota = f"survey:shown:{user.id}"
    await mongo_store.upsert_by_cache_key(old_quota, {"doc_type": "survey_shown", "user_id": user.id, "offer_times": [1]})
    await redis.hset(survey_state_key(user.id), "agent_used", "false")
    await run_daily_derive(redis, user.id)
    assert await mongo_store.find_by_cache_key(old_quota) is None
    assert not await redis.exists(survey_state_key(user.id))
    assert (await get_survey_state(redis, user.id))["agent_used"] is True
    assert (await get_pending_survey_items(redis, user.id))["blocked_reason"] == "rate_limit"
    print("PASS: late writes and maintenance cleared retired survey data while preserving the active cycle")


async def check_survey_answer_cycle(redis):
    from fastapi import HTTPException

    from app.core.mongo_client import mongo_store
    from app.core.redis_client import get_durable_json, set_json
    from app.models.schemas import ResearchConsentUpdate
    from app.research import events
    from app.research.keys import survey_answers_key, survey_hash_key, survey_state_key, survey_storage_id
    from app.research.survey_answers import get_survey_answers
    from app.research.survey_engine import get_survey_state
    from app.services.research_service import set_research_consent
    from app.services.research_survey_service import submit_survey_answers

    user = SimpleNamespace(id="survey-answer-cycle-smoke")
    user_key = f"user:{user.id}"
    await set_json(redis, user_key, {
        "id": user.id, "invite_code": "ALREADY", "experiment_assignment": {"arm": "00"},
        "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
    })
    surveys = mongo_store.collection("surveys")
    original = surveys.update_one
    reached, release = asyncio.Event(), asyncio.Event()
    first_key = survey_answers_key(user.id)

    async def interleave_answers(query, *args, **kwargs):
        if query.get("_id") == first_key:
            reached.set()
            await release.wait()
        if query.get("responses.A1") == "processing" and not release.is_set():
            raise OSError("injected interruption before the new cycle's receipt confirmation")
        return await original(query, *args, **kwargs)

    old = [{"item_id": "A1", "value": "首次求职"}]
    current = [{"item_id": "A1", "value": "在职考虑换工作"}]
    with patch.object(surveys, "update_one", side_effect=interleave_answers):
        delayed = asyncio.create_task(submit_survey_answers(redis, user, old, submission_id="old-cycle"))
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            await set_research_consent(redis, user, ResearchConsentUpdate(accepted=False))
            await set_research_consent(redis, user, ResearchConsentUpdate(accepted=True))
            try:
                await submit_survey_answers(redis, user, current, submission_id="new-cycle")
            except OSError:
                pass
            else:
                raise AssertionError("Expected scoped receipt confirmation failure")
        finally:
            release.set()
            old_result = await delayed
        assert old_result[0]["value"] == old[0]["value"]
    storage_id = survey_storage_id(user.id, await get_durable_json(redis, user_key))
    await redis.delete(survey_hash_key(user.id), survey_hash_key(storage_id))
    recovered = await submit_survey_answers(redis, user, current, submission_id="new-cycle")
    assert (await get_survey_answers(redis, user.id)) == {"A1": {k: v for k, v in recovered[0].items() if k != "item_id"}}
    assert recovered[0]["value"] == current[0]["value"]
    archived = await mongo_store.find_by_cache_key(first_key)
    assert archived["answers"]["A1"]["value"] == old[0]["value"]
    print("PASS: isolated survey answers and recovered a new-cycle receipt after a delayed old-cycle write")

    async def lose_skip_confirmation(query, *args, **kwargs):
        if query.get("responses.A7a") == "processing":
            raise OSError("injected interruption before skip confirmation")
        return await original(query, *args, **kwargs)

    skip = [{"item_id": "A7a", "skipped": True}]
    with patch.object(surveys, "update_one", side_effect=lose_skip_confirmation):
        try:
            await submit_survey_answers(redis, user, skip, submission_id="same-cycle-skip")
        except OSError:
            pass
        else:
            raise AssertionError("Expected skip confirmation failure")
    skipped = (await get_survey_answers(redis, user.id))["A7a"]
    saved = await submit_survey_answers(redis, user, [{"item_id": "A7a", "value": 5}])
    assert (await submit_survey_answers(redis, user, skip, submission_id="same-cycle-skip")) == [
        {"item_id": "A7a", **skipped},
    ]
    assert (await get_survey_answers(redis, user.id))["A7a"]["value"] == saved[0]["value"] == 5
    stream = await redis.xrange(f"research:event:{user.id}")
    assert sum(event["event"] == "survey.skip" for _, event in stream) == 1
    print("PASS: same-cycle replacement kept the previous receipt recoverable after its confirmation failed")

    reached.clear()
    release.clear()
    scoped_answers_id = survey_answers_key(storage_id)

    async def hold_first_skip_count(query, *args, **kwargs):
        if query.get("_id") == scoped_answers_id and not reached.is_set():
            reached.set()
            await release.wait()
        return await original(query, *args, **kwargs)

    simultaneous_skip = [{"item_id": "A7b", "skipped": True}]
    with patch.object(surveys, "update_one", side_effect=hold_first_skip_count):
        late_skip = asyncio.create_task(
            submit_survey_answers(redis, user, simultaneous_skip, submission_id="late-simultaneous-skip"),
        )
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            early = await submit_survey_answers(redis, user, simultaneous_skip, submission_id="early-simultaneous-skip")
        finally:
            release.set()
            late = await late_skip
    assert [early[0]["status"], late[0]["status"]] == ["no_response", "declined"]
    await redis.delete(survey_state_key(storage_id), survey_hash_key(storage_id))
    state = await get_survey_state(redis, user.id)
    assert state["skip_counts"] == {"A7a": 1, "A7b": 2} and state["declined_items"] == ["A7b"]
    assert (await get_survey_answers(redis, user.id))["A7b"]["status"] == "declined"
    print("PASS: concurrent same-cycle skips crossed the decline threshold and survived cache loss")

    interrupted = [{"item_id": "A7c", "skipped": True}]
    with patch.object(events, "persist_stream_event", side_effect=OSError("injected survey event storage outage")):
        try:
            await submit_survey_answers(redis, user, interrupted, submission_id="recover-event-storage")
        except HTTPException as error:
            assert error.status_code == 503
        else:
            raise AssertionError("Expected survey event storage failure")
    recovered = await submit_survey_answers(redis, user, interrupted, submission_id="recover-event-storage")
    assert recovered[0]["status"] == "no_response"
    assert (await get_survey_state(redis, user.id))["skip_counts"]["A7c"] == 1
    stream = await redis.xrange(f"research:event:{user.id}")
    entry_ids = [
        entry_id for entry_id, fields in stream
        if fields["event"] == "survey.skip" and json.loads(fields["props"])["item_id"] == "A7c"
    ]
    saved = await mongo_store.list_collection_docs(
        "research_events", {"user_id": user.id, "event": "survey.skip", "props.item_id": "A7c"},
    )
    assert len(entry_ids) == 1 and [doc["stream_entry_id"] for doc in saved] == entry_ids
    print("PASS: a survey retry recovered event storage without repeating the stream entry or skip count")


async def check_referral_and_membership(port, admin_token, invite_codes):
    from pymongo import MongoClient
    from app.core.mongo_client import key_to_collection_and_id

    auth = "/api/v1/auth"
    org = "/api/v1/org"
    credentials = {"email": "org-referral-smoke@example.test", "password": "Testing123!"}
    user = request(port, f"{auth}/register", {**credentials, "name": "Org and referral smoke"})
    token = request(port, f"{auth}/login", credentials)["access_token"]
    institution = request(port, f"{org}/admin/orgs", {
        "name": "Smoke institution", "pilot_period": "test period", "service_description": "test service",
    }, admin_token)
    assert institution["id"] in {row["id"] for row in request(port, f"{org}/admin/orgs", token=admin_token)}
    preview = request(port, f"{org}/join/{institution['invite_code'].lower()}/preview")
    assert preview["org_id"] == institution["id"]
    claims = "/api/v1/research/referral/claim"
    join_path = f"{org}/join/{institution['invite_code']}"
    join_payload = {"org_consent_accepted": True, "cohort": "Concurrent smoke", "share_with_mentor": True}
    first, second, member, duplicate = await asyncio.gather(
        *(asyncio.to_thread(request, port, claims, {"invite_code": code}, token) for code in invite_codes),
        asyncio.to_thread(request, port, join_path, join_payload, token),
        asyncio.to_thread(request, port, join_path, join_payload, token),
        return_exceptions=True,
    )
    assert first == second == {"message": "Referral recorded"}, (first, second)
    if isinstance(member, HTTPError):
        member, duplicate = duplicate, member
    assert isinstance(duplicate, HTTPError) and duplicate.code == 400, duplicate
    assert member["org_id"] == institution["id"] and member["role"] == "member", member
    workshop = request(port, f"{org}/admin/orgs/{institution['id']}/workshops", {
        "title": "Review", "mode": "revision",
    }, admin_token)
    completion_path = f"{org}/workshops/{workshop['id']}/complete"
    completed = await asyncio.gather(*(asyncio.to_thread(request, port, completion_path, {}, token) for _ in range(2)))
    assert completed == [{"workshop_id": workshop["id"], "completed": True}] * 2, completed
    practice = request(port, "/api/v1/interview/sessions", {
        "rounds": [{"name": "Interview", "question_count": 1}],
    }, token)
    session_id = practice["id"]
    shared = await asyncio.gather(*(
        asyncio.to_thread(request, port, f"{org}/sessions/share", {"session_id": session_id}, token) for _ in range(2)
    ))
    assert shared == [{"session_id": session_id, "shared": True}] * 2, shared
    after = request(port, f"{org}/me", token=token)
    assert after["workshops"][0]["id"] == workshop["id"] and after["workshops"][0]["completed"]
    assert after["shared_session_ids"] == [session_id]
    request(port, f"{org}/admin/orgs/{institution['id']}/mentors", {"user_id": user["id"]}, admin_token)
    profile = request(port, f"{auth}/me", token=token)
    membership = request(port, f"{org}/me", token=token)
    assert membership["role"] == "mentor" and membership["consent"]["cohort"] == join_payload["cohort"], membership
    assert [row["session_id"] for row in request(port, f"{org}/mentor/sessions", token=token)] == [session_id]

    with MongoClient(mongo_uri) as mongo:
        db = mongo[mongo_db_name]
        collection, _ = key_to_collection_and_id(f"research:invite_event:{profile['referred_by']}:{user['id']}")
        bindings = list(db[collection].find({"invitee_id": user["id"], "invite_code": {"$exists": True}}))
        assert len(bindings) == 1 and bindings[0]["inviter_id"] == profile["referred_by"], bindings
        account = db.users.find_one({"_id": f"user:{user['id']}"})
        assert account["org_role"] == "mentor" and account["org_id"] == institution["id"]
        assert account["org_mentor_org_ids"] == [institution["id"]]
        assert account["referred_by"] == profile["referred_by"]
        assert {key: value for key, value in bindings[0].items() if not key.startswith("_")} == account["referral_binding"]
        assert db.research_events.count_documents({
            "user_id": user["id"], "event": "workshop.completed", "props.workshop_id": workshop["id"],
        }) == 1
        assert db.research_events.count_documents({
            "user_id": user["id"], "event": "org.mentor_share", "props.org_id": institution["id"],
            "props.session_id": session_id,
        }) == 1
    print("PASS: concurrent HTTP referral, organisation join, workshop completion and mentor share each persisted once")


async def check_referral_binding_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research import events
    from app.research.derive import get_research_referral_edges
    from app.services import referral_service
    from app.services.research_survey_service import run_daily_derive

    inviter_id, invitee_id = "referral-recovery-owner", "referral-recovery-participant"
    consent = {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"}
    inviter = {"id": inviter_id, "invite_code": "RECOVERY", "research_consent": {**consent, "had_declined": True}}
    await set_json(redis, f"user:{inviter_id}", inviter)
    await set_json(redis, f"user:{invitee_id}", {"id": invitee_id, "research_consent": consent})
    with patch.object(referral_service, "set_json", side_effect=OSError("binding projection unavailable")):
        try:
            await referral_service.bind_referral(redis, invitee_id, "RECOVERY")
        except OSError:
            pass
        else:
            raise AssertionError("Expected binding projection failure")
    account = await mongo_store.find_by_cache_key(f"user:{invitee_id}")
    binding = account["referral_binding"]
    edges = await get_research_referral_edges(redis, inviter_id, inviter)
    assert [edge["bound_at"] for edge in edges] == [binding["created_at"]]

    with patch.object(events, "persist_stream_event", side_effect=OSError("research event storage unavailable")):
        await referral_service.bind_referral(redis, invitee_id, "INELIGIBLE-RETRY-CODE")
    await run_daily_derive(redis, inviter_id)

    projection = await mongo_store.find_by_cache_key(f"research:invite_event:{inviter_id}:{invitee_id}")
    assert projection == binding
    stream = await redis.xrange(f"research:event:{inviter_id}")
    ids = [entry_id for entry_id, fields in stream if fields["event"] == "referral.bound"]
    stored = await mongo_store.list_collection_docs("research_events", {"user_id": inviter_id, "event": "referral.bound"})
    assert len(ids) == 1 and [event["stream_entry_id"] for event in stored] == ids
    assert stored[0]["ts"] == binding["created_at"]
    assert (await mongo_store.find_by_cache_key(f"user:{invitee_id}"))["referral_binding_pending"] is None
    print("PASS: referral evidence survived projection failure and daily derive recovered the original event once")


async def check_org_consent_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.services.org_memberships import update_org_consent
    from app.services.org_mentor_shares import share_session_with_mentor
    from app.services.org_service import list_mentor_shared_sessions

    org_id, member_id, mentor_id = "consent-org-smoke", "consent-member-smoke", "consent-mentor-smoke"
    key = f"user:{member_id}:org_consent"
    await set_json(redis, key, {
        "org_id": org_id, "cohort": "original", "share_with_mentor": True, "share_scope": "session",
    })
    await set_json(redis, "session:consent-org-smoke", {
        "id": "consent-org-smoke", "user_id": member_id, "status": "completed",
    })
    await redis.sadd(f"org:{org_id}:members", member_id)
    await redis.sadd(f"org:{org_id}:mentors", mentor_id)
    await share_session_with_mentor(redis, member_id, "consent-org-smoke")
    mentor = SimpleNamespace(id=mentor_id, org_id=org_id)
    assert [row["session_id"] for row in await list_mentor_shared_sessions(redis, mentor)] == ["consent-org-smoke"]
    prior_org_id = "consent-prior-org-smoke"
    await redis.sadd(f"org:{prior_org_id}:members", member_id)
    await redis.sadd(f"org:{prior_org_id}:mentors", mentor_id)
    assert await list_mentor_shared_sessions(redis, SimpleNamespace(id=mentor_id, org_id=prior_org_id)) == []
    users = mongo_store.collection("users")
    update = users.update_one
    reached, release = asyncio.Event(), asyncio.Event()

    async def pause_cohort(query, mutation, **kwargs):
        if query.get("_id") == key and mutation["$set"].get("cohort") == "renamed" and not reached.is_set():
            reached.set()
            await release.wait()
        return await update(query, mutation, **kwargs)

    with patch.object(users, "update_one", side_effect=pause_cohort):
        rename = asyncio.create_task(update_org_consent(redis, member_id, cohort="renamed"))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            await update_org_consent(redis, member_id, share_with_mentor=False)
        finally:
            release.set()
            await rename
    consent = await mongo_store.find_by_cache_key(key)
    assert consent["cohort"] == "renamed" and consent["share_with_mentor"] is False

    await update_org_consent(redis, member_id, share_with_mentor=True)
    with patch("app.core.document_updates.refresh_json_cache", side_effect=OSError("consent cache unavailable")):
        try:
            await update_org_consent(redis, member_id, share_with_mentor=False)
        except OSError:
            pass
        else:
            raise AssertionError("Expected cache publication failure")
    assert json.loads(await redis.get(key))["share_with_mentor"] is True
    assert await list_mentor_shared_sessions(redis, mentor) == []
    print("PASS: mentor reads honored the institution and used durable consent after a concurrent revocation")


async def check_org_join_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research import events
    from app.services import org_service
    from app.services.org_directory import create_org
    from app.services.org_memberships import user_org_role
    from app.services.research_survey_service import run_daily_derive

    org = await create_org(redis, name="Join recovery", pilot_period="", service_description="")
    user = SimpleNamespace(id="org-join-recovery-smoke")
    await set_json(redis, f"user:{user.id}", {"id": user.id, "research_consent": {"accepted": False}})

    async def join(cohort):
        return await org_service.join_org(
            redis, user, org["invite_code"], cohort=cohort, org_consent_accepted=True,
            share_with_mentor=False, share_scope="session",
        )

    with patch("app.services.org_memberships.update_document", side_effect=OSError("join storage unavailable")):
        try:
            await join("original")
        except OSError:
            pass
        else:
            raise AssertionError("Expected join storage failure")
    assert await user_org_role(redis, user.id, org["id"]) is None

    with patch.object(events, "persist_stream_event", side_effect=OSError("join event storage unavailable")):
        resumed = await join("retry")
    assert resumed["consent"]["cohort"] == "original"
    assert await user_org_role(redis, user.id, org["id"]) == "member"
    assert not await redis.exists(f"org:{org['id']}:members")
    assert next(row for row in await org_service.list_orgs_admin(redis) if row["id"] == org["id"])["member_count"] == 1
    await run_daily_derive(redis, user.id)
    stream = await redis.xrange(f"research:event:{user.id}")
    saved = await mongo_store.list_collection_docs("research_events", {
        "user_id": user.id, "event": events.ORG_JOINED_EVENT,
    })
    assert len(stream) == 1 and [doc["stream_entry_id"] for doc in saved] == [stream[0][0]]
    assert saved[0]["ts"] == resumed["consent"]["accepted_at"]
    print("PASS: an interrupted organisation join kept its original consent and recovered one event without a Redis roster")


async def check_org_directory_recovery(redis):
    from app.core.redis_client import set_json
    from app.services import org_directory, org_service

    exists = redis.exists
    checked = 0
    both_checked = asyncio.Event()

    async def check_at_the_same_time(key):
        nonlocal checked
        result = await exists(key)
        if key == "org:invite_code:DUALCODE":
            checked += 1
            if checked == 2:
                both_checked.set()
            await asyncio.wait_for(both_checked.wait(), timeout=5)
        return result

    async def create(name):
        return await org_directory.create_org(redis, name=name, pilot_period="", service_description="")

    with (
        patch.object(org_directory, "_invite_code", side_effect=["DUALCODE", "DUALCODE", "OTHERORG"]),
        patch.object(redis, "exists", side_effect=check_at_the_same_time),
    ):
        first, second = await asyncio.gather(create("First"), create("Second"))
    assert {first["invite_code"], second["invite_code"]} == {"DUALCODE", "OTHERORG"}
    await set_json(redis, "org:legacy-org-directory-smoke", {
        "id": "legacy-org-directory-smoke", "name": "Historical", "invite_code": "LEGACYORG",
    })
    await redis.delete("orgs:all", "org:invite_code:DUALCODE", "org:invite_code:OTHERORG", "org:legacy-org-directory-smoke")
    visible = {row["id"] for row in await org_service.list_orgs_admin(redis)}
    assert {first["id"], second["id"], "legacy-org-directory-smoke"} <= visible
    for org in (first, second):
        assert (await org_service.preview_join(redis, org["invite_code"]))["org_id"] == org["id"]
    assert (await org_service.preview_join(redis, "LEGACYORG"))["org_id"] == "legacy-org-directory-smoke"
    print("PASS: directory recovered new and historical institutions and allocated concurrent invite codes uniquely")


async def check_legacy_org_membership_recovery(redis):
    from app.core.migration import migrate_redis_to_mongo
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research.events import ORG_JOINED_EVENT
    from app.services.org_directory import create_org
    from app.services.org_memberships import get_org_member_ids, user_org_role
    from app.services.org_workshops import add_workshop, complete_workshop
    from app.services.research_survey_service import run_daily_derive

    org = await create_org(redis, name="Historical members", pilot_period="", service_description="")
    org_id = org["id"]
    event_member, profile_member = "legacy-membership-event", "legacy-membership-profile"
    joined_at = "2026-01-01T00:00:00+00:00"
    await set_json(redis, f"user:{event_member}", {"id": event_member})
    await set_json(redis, f"user:{profile_member}", {
        "id": profile_member, "org_id": "next-institution", "org_role": "mentor", "org_joined_at": joined_at,
    })
    await set_json(redis, f"user:{profile_member}:org_consent", {
        "org_id": org_id, "accepted_at": joined_at, "share_with_mentor": False,
    })
    stream = f"research:event:{event_member}"
    await redis.xadd(stream, {
        "event": ORG_JOINED_EVENT, "ts": joined_at, "props": json.dumps({"org_id": org_id}),
    })
    await migrate_redis_to_mongo(redis, mongo_store)
    await redis.delete(stream, f"org:{org_id}:members")

    await run_daily_derive(redis, event_member)
    assert await get_org_member_ids(redis, org_id) == {event_member}
    await run_daily_derive(redis)
    assert await get_org_member_ids(redis, org_id) == {event_member, profile_member}
    assert await user_org_role(redis, event_member, org_id) == "member"
    assert (await mongo_store.find_by_cache_key(f"user:{profile_member}"))["org_id"] == "next-institution"
    workshop = await add_workshop(redis, org_id, title="Legacy eligibility", description="", mode="pair")
    assert (await complete_workshop(redis, event_member, workshop["id"]))["completed"]
    assert await mongo_store.collection("research_events").count_documents({"user_id": event_member, "event": ORG_JOINED_EVENT}) == 1
    print("PASS: historical member evidence restored the same roster and workshop permissions after Redis loss")


async def check_org_mentor_grant_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.services.org_memberships import add_org_mentor, user_org_role
    from app.services.org_directory import create_org
    from app.services.org_service import list_mentor_shared_sessions

    org = await create_org(redis, name="Mentor recovery", pilot_period="", service_description="")
    mentor = SimpleNamespace(id="mentor-grant-recovery-smoke")
    key = f"user:{mentor.id}"
    await set_json(redis, key, {"id": mentor.id})
    with patch.object(mongo_store.collection("users"), "update_one", side_effect=OSError("account storage unavailable")):
        try:
            await add_org_mentor(redis, org["id"], mentor.id)
        except OSError:
            pass
        else:
            raise AssertionError("Expected account storage failure")
    assert await user_org_role(redis, mentor.id, org["id"]) is None

    with patch("app.core.document_updates.refresh_json_cache", side_effect=OSError("account cache unavailable")):
        try:
            await add_org_mentor(redis, org["id"], mentor.id)
        except OSError:
            pass
        else:
            raise AssertionError("Expected account cache failure")
    assert "org_id" not in json.loads(await redis.get(key))
    assert not await redis.exists(f"org:{org['id']}:mentors")
    assert await list_mentor_shared_sessions(redis, mentor) == []
    print("PASS: mentor grant and affiliation remained consistent through account storage and cache failures")


async def check_org_workshop_completion_recovery(redis):
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research import events
    from app.services.org_directory import create_org
    from app.services.org_service import get_membership
    from app.services.org_workshops import add_workshop, complete_workshop
    from app.services.research_survey_service import run_daily_derive

    org = await create_org(redis, name="Workshop recovery", pilot_period="", service_description="")
    user_id = "workshop-recovery-smoke"
    await set_json(redis, f"user:{user_id}", {"id": user_id, "org_id": org["id"], "org_role": "member"})
    await redis.sadd(f"org:{org['id']}:members", user_id)
    workshop = await add_workshop(redis, org["id"], title="Recovery", description="", mode="revision")
    workshop_id = workshop["id"]
    with patch.object(events, "persist_stream_event", side_effect=OSError("workshop event storage unavailable")):
        assert (await complete_workshop(redis, user_id, workshop_id))["completed"]
    await redis.delete(f"org:{org['id']}:workshops", f"org:workshop:{workshop_id}", f"org:workshop:{workshop_id}:completed")
    assert (await get_membership(redis, user_id))["workshops"][0]["completed"]

    await run_daily_derive(redis, user_id)
    assert (await complete_workshop(redis, user_id, workshop_id))["completed"]
    entries = await redis.xrange(f"research:event:{user_id}")
    saved = await mongo_store.list_collection_docs("research_events", {
        "user_id": user_id, "event": events.WORKSHOP_COMPLETED_EVENT,
    })
    assert len(entries) == 1 and [row["stream_entry_id"] for row in saved] == [entries[0][0]]
    print("PASS: workshop completion survived Redis index loss and replay recovered its original event")


async def check_org_manual_share_recovery(redis):
    from app.core.migration import migrate_redis_to_mongo
    from app.core.mongo_client import mongo_store
    from app.core.redis_client import set_json
    from app.research import events
    from app.services.org_mentor_shares import share_session_with_mentor
    from app.services.org_service import list_mentor_shared_sessions
    from app.services.research_survey_service import run_daily_derive

    user_id = "org-manual-share-smoke"
    consent_key = f"user:{user_id}:org_consent"
    stream_key = f"research:event:{user_id}"
    prior = SimpleNamespace(id="manual-share-mentor-prior", org_id="manual-share-prior")
    current = SimpleNamespace(id="manual-share-mentor-current", org_id="manual-share-current")
    for mentor in (prior, current):
        await redis.sadd(f"org:{mentor.org_id}:members", user_id)
        await redis.sadd(f"org:{mentor.org_id}:mentors", mentor.id)
    for session_id in ("legacy-manual", "new-manual"):
        await set_json(redis, f"session:{session_id}", {"id": session_id, "user_id": user_id, "status": "completed"})

    consent = {"share_with_mentor": True, "share_scope": "session"}
    await set_json(redis, consent_key, {**consent, "org_id": prior.org_id})
    await redis.xadd(stream_key, {
        "event": events.ORG_MENTOR_SHARE_EVENT, "ts": "2026-01-01T00:00:00+00:00",
        "props": json.dumps({"org_id": prior.org_id, "session_id": "legacy-manual", "share_scope": "session"}),
    })
    await migrate_redis_to_mongo(redis, mongo_store)
    await redis.delete(stream_key)
    assert [row["session_id"] for row in await list_mentor_shared_sessions(redis, prior)] == ["legacy-manual"]

    with patch.object(events, "persist_stream_event", side_effect=OSError("manual share event storage unavailable")):
        assert (await share_session_with_mentor(redis, user_id, "new-manual"))["shared"]
    assert {row["session_id"] for row in await list_mentor_shared_sessions(redis, prior)} == {"new-manual", "legacy-manual"}
    await set_json(redis, consent_key, {**consent, "org_id": current.org_id})
    assert await list_mentor_shared_sessions(redis, current) == []

    await run_daily_derive(redis, user_id)
    entries = await redis.xrange(stream_key)
    saved = await mongo_store.list_collection_docs("research_events", {
        "user_id": user_id, "event": events.ORG_MENTOR_SHARE_EVENT, "props.session_id": "new-manual",
    })
    assert len(entries) == 1 and [row["stream_entry_id"] for row in saved] == [entries[0][0]]
    assert saved[0]["props"]["org_id"] == prior.org_id
    print("PASS: manual shares retained the recipient institution and recovered original event evidence")


async def check_interview_answer_concurrency(port, token):
    root = "/api/v1/interview/sessions"
    started = request(port, root, {"rounds": [{"name": "Interview", "question_count": 2}]}, token)
    session = f"{root}/{started['id']}"
    texts = [
        "我先访谈用户汇总需求，再安排团队验证方案，最后比较效果。",
        "我先按影响和概率排序风险，再为每个风险设定负责人和应急方案。",
    ]
    await asyncio.gather(*(
        asyncio.to_thread(request, port, f"{session}/score-answer", {
            "round_index": 0, "question_index": index, "answer_text": text,
        }, token)
        for index, text in enumerate(texts)
    ))
    completed = request(port, f"{session}/complete", {"duration_minutes": 5}, token)
    round_data = completed["rounds"][0]
    assert [question["answer"] for question in round_data["questions"][:2]] == texts
    assert round_data["completed_count"] == 2
    print("PASS: concurrent interview answers stayed in the completed report")


async def check_interview_revision(port, token):
    root = "/api/v1/interview/sessions"
    started = request(port, root, {"metadata": {"taxonomy_mode": "60_40_blueprint"}}, token)
    session = f"{root}/{started['id']}"
    question_index, item = next(
        (index, row) for index, row in enumerate(started["rounds"][0]["questions"])
        if row["type"] == "general"
    )
    question = f"{session}/questions/{item['id']}"
    position = {"round_index": 0, "question_index": question_index}
    first, second = await asyncio.gather(*(
        asyncio.to_thread(request, port, f"{question}/attempts", {**position, "answer_text": answer}, token)
        for answer in ("我先收集反馈，再确定方案。", "我会把访谈结果分类，然后用小样本测试验证。")
    ))
    assert sum(bool(row["feedback"]) for row in (first, second)) == 1
    revised = request(port, f"{question}/revision-decision", {
        **position, "decision": "revise", "feedback_viewed": True,
        "revised_text": "我先分别访谈三类用户，再用小样本对照验证，并记录转化率与反馈。",
    }, token)
    saved = request(port, session, token=token)["rounds"][0]["questions"][question_index]
    assert [attempt["kind"] for attempt in saved["attempts"]] == ["initial", "resubmit", "revision"]
    assert saved["revision"] == revised["revision"] and revised["revision"]["status"] == "revised"
    print("PASS: concurrent interview attempts and the revision survived in session history")


async def check_interview_followup(port, token):
    root = "/api/v1/interview/sessions"
    started = request(port, root, {
        "metadata": {"taxonomy_mode": "60_40_blueprint", "followup_intensity": 3},
    }, token)
    session = f"{root}/{started['id']}"
    index, item = next(
        (index, row) for index, row in enumerate(started["rounds"][0]["questions"])
        if row["type"] == "general"
    )
    position = {"round_index": 0, "question_index": index}
    request(port, f"{session}/score-answer", {
        **position, "answer_text": "这是一次普通的活动，我一直配合其他同学，按照老师要求完成分配给我的部分。",
    }, token)
    path = f"{session}/questions/{item['id']}/followup"
    first, second = await asyncio.gather(*(
        asyncio.to_thread(request, port, path, position, token) for _ in range(2)
    ))
    assert first["followup"] and first["followup"] == second["followup"], (first, second)
    assert first["followup"]["layer"] == 1
    assert len(first["followups"]) == len(second["followups"]) == 1
    try:
        request(port, path, {**position, "layer": 2, "answer_text": "迟到作答"}, token)
        raise AssertionError("A stale follow-up layer was accepted")
    except HTTPError as exc:
        assert exc.code == 409, exc.code
    request(port, path, {**position, "layer": 1, "answer_text": "简短作答"}, token)
    saved = request(port, session, token=token)["rounds"][0]["questions"][index]["followups"]
    assert saved[0]["answer"] == "简短作答" and saved[0]["answer_valid"] is False
    print("PASS: concurrent follow-up requests shared one prompt and rejected the wrong layer")


async def check_diagnostic_metadata(port, token):
    root = "/api/v1/interview/sessions"
    started = request(port, root, {"metadata": {"taxonomy_mode": "60_40_blueprint"}}, token)
    room = f"{root}/{started['id']}"
    footprint, probes, _ = await asyncio.gather(
        asyncio.to_thread(request, port, f"{room}/lgd-footprint", {
            "lgd_score": 83, "lgd_transcript": [
                {"role": "user", "text": "我建议桥接两方方案，保留共同目标。"},
            ],
        }, token),
        asyncio.to_thread(request, port, f"{room}/post-deep-dive-probes", {}, token),
        asyncio.to_thread(request, port, f"{room}/metadata", {
            "metadata": {"smoke_tag": "kept"},
        }, token, method="PATCH"),
    )
    meta = request(port, room, token=token)["metadata"]
    assert meta["smoke_tag"] == "kept"
    assert meta["lgd_footprint"] == footprint["lgd_footprint"]
    assert meta["context_handoff"] == probes and meta["handoff_probes_triggered"]
    print("PASS: concurrent diagnostic writes preserved all session metadata")


def download_event_rows(port, token):
    req = Request(f"http://127.0.0.1:{port}/api/v1/research/export/events",
                  headers={"Authorization": f"Bearer {token}"})
    with urlopen(req, timeout=10) as response:
        assert response.headers["Cache-Control"] == "no-store"
        return [json.loads(line) for line in response if line.strip()]


def wait_for_api(process, port):
    for _ in range(80):
        try:
            request(port, "/")
            return
        except OSError:
            if process.poll() is not None:
                raise RuntimeError("Isolated API exited during startup")
            time.sleep(0.1)
    raise RuntimeError("Isolated API did not start")


def check_snapshot_restore(root, env, api_port, admin_token, admin_id, browser_id):
    from bson import BSON, decode_all
    from pymongo import MongoClient
    from redis import Redis

    def research_outputs(port):
        panel_url = f"http://127.0.0.1:{port}/api/v1/research/export/panel?anonymize=false"
        req = Request(panel_url, headers={"Authorization": f"Bearer {admin_token}"})
        with urlopen(req, timeout=10) as response:
            panel = {row["user_id"]: row for row in map(json.loads, response)}
        admin = panel[admin_id]
        browser = panel[browser_id]
        events = sorted(download_event_rows(port, admin_token), key=lambda row: (row["user_id"], row["event_id"]))
        return (
            events, browser["auto"]["task_steps_to_start"],
            browser["auto_meta"]["task_steps_to_start"], browser["survey"]["A1"],
            admin["auto"]["day14_followup_completed_at"],
        )

    expected = research_outputs(api_port)
    events, metric, provenance, answer, followup = expected
    assert metric and followup and answer["status"] == "answered", expected
    assert any(row["event_id"] == provenance["source_event_id"] for row in events), provenance
    restored_name = f"{mongo_db_name}_restored"
    backup_dir = root / "snapshot"
    backup_dir.mkdir()
    restored_dir = root / "redis-restored"
    restored_dir.mkdir()
    restored_redis_port, restored_api_port = free_port(), free_port()
    restored_url = f"redis://127.0.0.1:{restored_redis_port}/0"
    restored_env = {**env, "REDIS_URL": restored_url, "MONGODB_DB_NAME": restored_name}
    stream_key = f"research:event:{browser_id}"
    answer_key = f"research:survey:{browser_id}"
    with Redis.from_url(env["REDIS_URL"]) as source_redis:
        stream, answers = source_redis.xrange(stream_key), source_redis.hgetall(answer_key)
        assert stream and answers
        source_redis.save()
    shutil.copyfile(root / "dump.rdb", restored_dir / "dump.rdb")

    with MongoClient(mongo_uri, serverSelectionTimeoutMS=5000) as client:
        source_db, restored_db = client[mongo_db_name], client[restored_name]
        processes = []
        try:
            collections = source_db.list_collection_names()
            for name in collections:
                path = backup_dir / f"{name}.bson"
                path.write_bytes(b"".join(BSON.encode(doc) for doc in source_db[name].find()))
                indexes = list(source_db[name].list_indexes())
                (backup_dir / f"{name}.indexes.bson").write_bytes(b"".join(BSON.encode(index) for index in indexes))
            for name in collections:
                docs = decode_all((backup_dir / f"{name}.bson").read_bytes())
                restored_db.create_collection(name)
                if docs:
                    restored_db[name].insert_many(docs)
                assert list(restored_db[name].find().sort("_id", 1)) == list(source_db[name].find().sort("_id", 1)), name
                for index in decode_all((backup_dir / f"{name}.indexes.bson").read_bytes()):
                    index_name = index.pop("name")
                    keys = list(index.pop("key").items())
                    if index_name != "_id_":
                        index.pop("v", None)
                        restored_db[name].create_index(keys, name=index_name, **index)
                assert restored_db[name].index_information() == source_db[name].index_information(), name
            assert restored_db.research_events.find_one(
                {"user_id": browser_id, "event": "task.steps_to_start"}, hint="research_user_event",
            ) is not None
            assert restored_db.system_indexes.count_documents(
                {"doc_type": "research_event_receipt", "status": "processing"}, hint="research_receipt_progress",
            ) == 0
            processes.append(subprocess.Popen([
                "redis-server", "--port", str(restored_redis_port), "--bind", "127.0.0.1",
                "--dir", str(restored_dir), "--save", "", "--appendonly", "no",
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            processes.append(subprocess.Popen([
                python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(restored_api_port),
            ], cwd=root / "backend", env=restored_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            wait_for_api(processes[-1], restored_api_port)
            with Redis.from_url(restored_url) as restored_redis:
                assert restored_redis.xrange(stream_key) == stream
                assert restored_redis.hgetall(answer_key) == answers
            assert research_outputs(restored_api_port) == expected
        finally:
            for process in reversed(processes):
                process.terminate()
                process.wait(timeout=5)
            client.drop_database(restored_name)


with tempfile.TemporaryDirectory(prefix="edgewise-smoke-") as tmp:
    root = Path(tmp)
    shutil.copytree(source, root / "backend" / "app", ignore=shutil.ignore_patterns("__pycache__"))
    redis_port, api_port = free_port(), free_port()
    redis = subprocess.Popen(["redis-server", "--port", str(redis_port), "--bind", "127.0.0.1", "--dir", str(root), "--save", "", "--appendonly", "no"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = {**os.environ, "REDIS_URL": f"redis://127.0.0.1:{redis_port}/0", "PYTHONDONTWRITEBYTECODE": "1"}
    if mongo_uri:
        env.update({"MONGODB_URI": mongo_uri, "MONGODB_DB_NAME": mongo_db_name, "MONGODB_STRICT_LIVE": "true"})
        os.environ.update({"MONGODB_URI": mongo_uri, "MONGODB_DB_NAME": mongo_db_name, "MONGODB_STRICT_LIVE": "true"})
    admin_login = {"email": "smoke-admin@example.test", "password": uuid4().hex}
    env["SMOKE_ADMIN_LOGIN"] = json.dumps(admin_login)
    api_fixture = """
import json
import os
import sys
import uvicorn
from app import main
from app.core.document_updates import update_cached_document
from app.models.schemas import UserRegister
from app.services import research_service
from app.services.auth_service import register_user
from app.services.seed_service import seed_all

async def seed_smoke_data(redis):
    await seed_all(redis)
    user = await register_user(redis, UserRegister(name="Smoke Admin", **json.loads(os.environ["SMOKE_ADMIN_LOGIN"])))
    await update_cached_document(redis, f"user:{user.id}", lambda record: record.update(is_admin=True))

main.seed_all = seed_smoke_data

# Wait for a real due date in both storage modes.
research_service.POSTTEST_DAYS = 2 / 86400
uvicorn.run("app.main:app", host="127.0.0.1", port=int(sys.argv[1]))
"""
    api = subprocess.Popen(
        [python, "-c", api_fixture, str(api_port)], cwd=root / "backend", env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_api(api, api_port)
        sys.path.insert(0, str(root / "backend"))
        from redis.asyncio import from_url
        from app.services.research_service import _pick_balanced_arm
        from app.core.mongo_client import mongo_store

        async def check_concurrent_assignment():
            client = from_url(f"redis://127.0.0.1:{redis_port}/1", decode_responses=True)
            try:
                base = sum([await mongo_store.collection("users").count_documents({"experiment_assignment.arm": arm}) for arm in ("00", "01", "10", "11")])
                assigned = await asyncio.gather(*[
                    _pick_balanced_arm(client, f"user-{i}", override_arm=None, source="consent_accept")
                    for i in range(100)
                ])
                counts_after = [int(await client.get(f"research:arm_count:{arm}") or 0) for arm in ("00", "01", "10", "11")]
                assert max(counts_after) - min(counts_after) <= 1, counts_after
                repeated = await asyncio.gather(*[
                    _pick_balanced_arm(client, "same-user", override_arm=None, source="consent_accept")
                    for _ in range(20)
                ])
                assert len(set(repeated)) == 1
                counts = [int(await client.get(f"research:arm_count:{arm}") or 0) for arm in ("00", "01", "10", "11")]
                assert sum(counts) == base + 101, counts
            finally:
                await client.aclose()

        asyncio.run(check_concurrent_assignment())

        async def check_assignment_recovery():
            base = await mongo_store.collection("users").count_documents({"experiment_assignment.arm": "00"})
            await mongo_store.collection("users").insert_one({"_id": "restore-1", "experiment_assignment": {"arm": "00"}})
            await mongo_store.collection("users").insert_one({"_id": "restore-2", "experiment_assignment": {"arm": "00"}})
            client = from_url(f"redis://127.0.0.1:{redis_port}/2", decode_responses=True)
            try:
                chosen, _ = await _pick_balanced_arm(client, "new-user", override_arm=None, source="consent_accept")
                assert chosen != "00", chosen
                assert int(await client.get("research:arm_count:00")) == base + 2
                await client.delete("research:arm_count:11")
                try:
                    await _pick_balanced_arm(client, "another-user", override_arm=None, source="consent_accept")
                    raise AssertionError("Incomplete arm counters were accepted")
                except Exception as exc:
                    assert getattr(exc, "status_code", None) == 503, exc
            finally:
                await client.aclose()

        asyncio.run(check_assignment_recovery())
        base = "/api/v1"
        request(api_port, base + "/auth/register", {"email": "research-smoke@example.test", "password": "Testing123!", "name": "Smoke"})
        login = request(api_port, base + "/auth/login", {"email": "research-smoke@example.test", "password": "Testing123!"})
        token = login["access_token"]
        if mongo_uri:
            asyncio.run(check_assessment_concurrency(api_port, token))
            practice_token = asyncio.run(check_coding_concurrency(api_port))
            asyncio.run(check_practice_round_concurrency(api_port, practice_token))
            check_lgd_completion(api_port, practice_token)
            asyncio.run(check_interview_answer_concurrency(api_port, practice_token))
            asyncio.run(check_interview_revision(api_port, practice_token))
            asyncio.run(check_interview_followup(api_port, practice_token))
            asyncio.run(check_diagnostic_metadata(api_port, practice_token))
            asyncio.run(check_practice_completion_with_withdrawal(api_port, practice_token))
            asyncio.run(check_legacy_invite_allocation(api_port, redis_port))
        result = request(api_port, base + "/research/events", {"events": [{"event": "feedback.view"}]}, token)
        assert result["accepted"] == 0 and result["outcomes"][0]["reason"] == "consent_required", result
        try:
            request(api_port, base + "/research/posttest/submit", {"answer": "不应被采集"}, token)
            raise AssertionError("Posttest accepted without consent")
        except HTTPError as exc:
            assert exc.code == 403, exc.code
        consent = request(api_port, base + "/research/consent", {"accepted": True}, token)
        day14_request = {"type": "interview", "metadata": {"source": "day14_voluntary"}}
        try:
            request(api_port, base + "/interview/sessions", day14_request, token)
            raise AssertionError("A day-fourteen follow-up was created before opening")
        except HTTPError as exc:
            assert exc.code == 409, exc.code
        posttest_survey = {"answers": [{"item_id": "J2", "value": 5, "skipped": False}]}
        try:
            request(api_port, base + "/research/survey/answer", posttest_survey, token)
            raise AssertionError("A day-seven survey answer was accepted before the posttest")
        except HTTPError as exc:
            assert exc.code == 409, exc.code
        consent_repeat = request(api_port, base + "/research/consent", {"accepted": True}, token)
        assert consent["accepted_at"] == consent_repeat["accepted_at"], (consent, consent_repeat)
        result = request(api_port, base + "/research/events", {"events": [
            {"event": "feedback.view", "ts": "2026-11-18T00:00:00Z", "props": {"session_id": "smoke"}},
            {"event": "not.allowed"},
            {"event": "x"},
            None,
        ]}, token)
        assert result["accepted"] == 1, result
        assert [item["status"] for item in result["outcomes"]] == ["accepted", "rejected", "rejected", "rejected"], result
        assert result["outcomes"][0]["event_id"] == result["event_ids"][0], result
        assert result["outcomes"][1]["reason"] == "event_not_allowed", result
        assert [item["reason"] for item in result["outcomes"][2:]] == ["invalid_event", "invalid_event"], result
        pending = request(api_port, base + "/research/survey/pending", token=token)
        assert [item["id"] for item in pending["items"]] == ["A1", "A2", "A3"], pending
        try:
            request(api_port, base + "/research/survey/answer", {"answers": [{"item_id": "A7a", "value": 9, "skipped": False}]}, token)
            raise AssertionError("Invalid survey answer was accepted")
        except HTTPError as exc:
            assert exc.code == 422, exc.code
        survey_submission = {
            "submission_id": "smoke-survey-response",
            "answer_context": pending["answer_context"],
            "offer_event_id": pending["offer_event_id"],
            "answers": [{"item_id": "A1", "value": "首次求职", "skipped": False}],
        }
        try:
            request(api_port, base + "/research/survey/answer", {
                **survey_submission, "answers": [{"item_id": "A7a", "value": 5}],
            }, token)
            raise AssertionError("An item outside the offered survey was accepted")
        except HTTPError as exc:
            assert exc.code == 422, exc.code
        result = request(api_port, base + "/research/survey/answer", survey_submission, token)
        assert result["saved"] == 1, result
        assert result["records"][0]["offer_event_id"] == pending["offer_event_id"]
        assert request(api_port, base + "/research/survey/answer", {
            **survey_submission, "submission_id": "changed-request-id",
        }, token) == result
        session = request(api_port, base + "/interview/sessions", {
            "position": "产品经理", "metadata": {"participation_mode": "active"},
        }, token)
        session_id = session["id"]
        assert session.get("rounds") and session["rounds"][0].get("questions"), session
        request(api_port, base + f"/interview/sessions/{session_id}/score-answer", {
            "round_index": 0, "question_index": 0,
            "answer_text": "短",
            "stt_failed": True,
        }, token)
        before_first_valid = datetime.now(timezone.utc)
        request(api_port, base + f"/interview/sessions/{session_id}/score-answer", {
            "round_index": 0, "question_index": 0,
            "answer_text": "在项目中我先分析用户问题，再组织团队制定方案，最终通过测试改进了流程。",
        }, token)
        after_first_valid = datetime.now(timezone.utc)
        request(api_port, base + f"/interview/sessions/{session_id}/score-answer", {
            "round_index": 0, "question_index": 0,
            "answer_text": "第二次作答用于验证不会替换第一次有效作答的服务器接收时间。",
        }, token)
        completed = request(api_port, base + f"/interview/sessions/{session_id}/complete", {"duration_minutes": 5}, token)
        assert completed["status"] == "completed" and completed["completed_at"], completed
        repeated_completion = request(api_port, base + f"/interview/sessions/{session_id}/complete", {"duration_minutes": 5}, token)
        assert repeated_completion["completed_at"] == completed["completed_at"]
        try:
            request(api_port, base + "/research/posttest/status?research_accelerate=true", token=token)
            raise AssertionError("Non-admin user could accelerate the posttest")
        except HTTPError as exc:
            assert exc.code == 403, exc.code

        for _ in range(30):
            status = request(api_port, base + "/research/posttest/status", token=token)
            if status["due"]:
                break
            time.sleep(0.1)
        assert status["due"] is True, status
        posttest_payload = {"answer": "我会先完成影响最大的任务，再验证效果。"}
        posttest = request(api_port, base + "/research/posttest/submit", posttest_payload, token)
        assert posttest["status"] == "completed", posttest
        assert request(api_port, base + "/research/posttest/submit", posttest_payload, token) == posttest
        assert request(api_port, base + "/research/survey/answer", posttest_survey, token)["saved"] == 1
        admin = request(api_port, base + "/auth/login", admin_login)
        admin_token = admin["access_token"]
        admin_id = admin["user"]["id"]
        request(api_port, base + "/research/consent", {"accepted": True}, admin_token)
        if mongo_uri:
            asyncio.run(check_experience_publication(api_port, token, admin_token, env))
            asyncio.run(check_schedule_lifecycle(api_port, token, login["user"]["id"], admin_token, env))
            asyncio.run(check_resume_questions(api_port, token, env))
            asyncio.run(check_job_lifecycle(api_port, token, login["user"]["id"], admin_token, env))
            asyncio.run(check_story_lifecycle(api_port, token, login["user"]["id"], admin_token, env))
            asyncio.run(check_referral_and_membership(
                api_port, admin_token, [admin["user"]["invite_code"], login["user"]["invite_code"]],
            ))
        try:
            request(api_port, base + "/research/survey/answer", survey_submission, admin_token)
            raise AssertionError("An account submitted a different account's survey context")
        except HTTPError as exc:
            assert exc.code == 409, exc.code
        from app.research.admin_stats.privacy import user_hash
        hashed_user = user_hash(login["user"]["id"])
        timeline_path = base + f"/research/admin/users/{hashed_user}/timeline"
        duplicate_completion = request(api_port, base + "/research/events", {"events": [{
            "event": "interview.complete", "props": {"session_id": session_id},
        }]}, token)
        assert duplicate_completion["accepted"] == 1, duplicate_completion

        async def check_practice_count(expected_count, expected_returns):
            client = from_url(f"redis://127.0.0.1:{redis_port}/0", decode_responses=True)
            try:
                auto = await client.hgetall(f"research:auto:{login['user']['id']}")
                assert int(auto["completed_practice_count"]) == expected_count
                assert int(auto["return_sessions_7d"]) == expected_returns
            finally:
                await client.aclose()

        asyncio.run(check_practice_count(1, 0))
        before_second = request(api_port, timeline_path, token=admin_token)
        assert not any(
            event["name"] == "survey.enqueued" and event["props"].get("trigger") == "second_session_complete"
            for event in before_second["timeline"]
        ), before_second
        repeated = {"event": "report.view", "ts": "2026-11-18T00:00:00Z", "props": {"_client_event_id": "smoke-retry", "value": 1}}
        conflicting = {**repeated, "props": {"_client_event_id": "smoke-retry", "value": 2}}
        retry = request(api_port, base + "/research/events", {"events": [repeated, repeated, conflicting]}, token)
        assert [entry["status"] for entry in retry["outcomes"]] == ["accepted", "duplicate", "rejected"], retry
        assert retry["outcomes"][0]["event_id"] == retry["outcomes"][1]["event_id"], retry
        assert retry["outcomes"][2]["reason"] == "client_event_id_conflict", retry
        triage = request(api_port, base + "/copilot/triage", {
            "message": "项目经历里说不清自己做了什么，总说我们团队",
        }, token)
        spoof = request(api_port, base + "/research/events", {"events": [
            {"event": "copilot.triage", "props": {"triage_id": triage["triage_id"]}},
        ]}, token)
        assert spoof["outcomes"][0]["reason"] == "event_not_allowed", spoof
        click_id = str(uuid4())
        cycle = consent["accepted_at"]
        cta = request(api_port, base + "/research/events", {"events": [{
            "event": "task_page.cta_clicked", "ts": datetime.now(timezone.utc).isoformat(),
            "props": {"task_id": "ownership-contribution", "task_entry_click_id": click_id,
                      "_consent_accepted_at": cycle, "message": "synthetic-free-text-must-not-export"},
        }]}, token)
        assert cta["accepted"] == 1, cta
        for task_id, expect_link in (("another-task", False), ("ownership-contribution", True)):
            linked = request(api_port, base + "/interview/sessions", {
                "position": "产品经理", "metadata": {
                    "copilot_triage_id": triage["triage_id"], "task_id": task_id, "task_entry_click_id": click_id,
                    "participation_mode": "active",
                },
            }, token)
            attribution = linked["metadata"].get("copilot_attribution")
            assert bool(attribution) is expect_link, linked
            if expect_link:
                linked_id = linked["id"]
                request(api_port, base + f"/interview/sessions/{linked_id}/score-answer", {
                    "round_index": 0, "question_index": 0,
                    "answer_text": "我负责梳理用户反馈，提出改进方案并与团队通过测试验证结果。",
                }, token)
                request(api_port, base + "/research/events", {"events": [{
                    "event": "task.steps_to_start", "props": {
                        "task_id": task_id, "session_id": linked_id, "task_entry_click_id": click_id,
                        "_consent_accepted_at": cycle, "steps": 3, "elapsed_ms": 1500,
                    },
                }]}, token)
                evidence = request(api_port, base + "/research/events", {"events": [
                    {"event": "interview.answer.submit", "props": {
                        "session_id": linked_id, "text_length": 25, "voice_duration_sec": 15.25,
                    }},
                    {"event": "feedback.view", "props": {"session_id": linked_id, "assigned": False}},
                    {"event": "feedback.reject", "props": {
                        "session_id": linked_id, "reason": "synthetic-revision-reason-must-not-export",
                    }},
                ]}, token)
                assert evidence["accepted"] == 3, evidence
                finished = request(api_port, base + f"/interview/sessions/{linked_id}/complete", {
                    "duration_minutes": 1, "metadata": {"copilot_attribution": {"triage_id": "forged"}},
                }, token)
                assert finished["metadata"]["copilot_attribution"] == attribution, finished
        timeline = request(api_port, timeline_path, token=admin_token)
        asyncio.run(check_practice_count(2, 1))
        assert timeline["user_hash"] == hashed_user, timeline
        assert sum(
            event["name"] == "survey.enqueued" and event["props"].get("trigger") == "second_session_complete"
            for event in timeline["timeline"]
        ) == 1, timeline
        assert any(event["name"] == "feedback.view" for event in timeline["timeline"]), timeline
        triage_event = next(event["props"] for event in timeline["timeline"]
                            if event["name"] == "copilot.triage" and event["props"]["triage_id"] == triage["triage_id"])
        assert triage_event["provider"] == "rules" and triage_event["provider_elapsed_ms"] >= 0, triage_event
        assert timeline["event_quality"]["repeated_id_groups"] == 0, timeline["event_quality"]
        assert timeline["event_quality"]["conflicting_id_groups"] == 0, timeline["event_quality"]
        try:
            request(api_port, base + f"/research/admin/users/{hashed_user}/timeline", token=token)
            raise AssertionError("Non-admin accessed a research timeline")
        except HTTPError as exc:
            assert exc.code == 403, exc.code
        export_request = Request(f"http://127.0.0.1:{api_port}{base}/research/export?anonymize=false", headers={"Authorization": f"Bearer {admin_token}"})
        with urlopen(export_request, timeout=10) as response:
            assert response.headers["Cache-Control"] == "no-store"
            exported = [json.loads(line) for line in response.read().decode().splitlines() if line]
        pseudonymous_exports = {}
        for suffix in ("export", "export?format=csv", "export/panel", "export/panel?format=csv&anonymize=false"):
            download = Request(
                f"http://127.0.0.1:{api_port}{base}/research/{suffix}",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            with urlopen(download, timeout=10) as response:
                assert response.headers["Cache-Control"] == "no-store", suffix
                if "anonymize=false" not in suffix:
                    pseudonymous_exports[suffix] = response.read().decode()
        for suffix in ("export", "export/panel", "export/events"):
            try:
                request(api_port, f"{base}/research/{suffix}", token=token)
                raise AssertionError(f"Non-admin downloaded {suffix}")
            except HTTPError as exc:
                assert exc.code == 403, exc.code
        session_export = next(row for row in exported if (row.get("session") or {}).get("id") == session_id)
        linked_export = next(row for row in exported if row["session"].get("id") == linked_id)
        assert linked_export["research_export"]["copilot_attribution"]["triage_id"] == triage["triage_id"]
        task_entry = linked_export["research_export"]["task_entry"]
        assert task_entry["cta_event_id"] == cta["event_ids"][0], task_entry
        assert task_entry["steps_to_session_start"] == 3, task_entry
        linked_answer = linked_export["research_export"]["first_valid_answer"]
        assert (datetime.fromisoformat(task_entry["cta_client_timestamp"])
                <= datetime.fromisoformat(linked_answer["session_created_at"])
                <= datetime.fromisoformat(linked_answer["answer_received_at"])), linked_export
        first_valid = session_export["research_export"]["first_valid_answer"]
        assert "research_first_valid_answer" not in session_export["session"]
        assert first_valid["source"] == "score_answer_validity_check", first_valid
        assert before_first_valid <= datetime.fromisoformat(first_valid["answer_received_at"]) <= after_first_valid, first_valid
        posttest_export = next(row for row in exported if (row.get("session") or {}).get("id") == posttest["session_id"])
        assert posttest_export["research_export"]["posttest_blind_reviews"] == {"required_reviews": 2, "reviews": []}, posttest_export
        progress_path = base + "/research/admin/blind-review/progress"
        progress = request(api_port, progress_path, token=admin_token)
        assert progress["awaiting_first_review"] == 1 and progress["single_review"] == 0, progress
        pending_path = base + "/research/blind-review/pending"
        pending_reviews = request(api_port, pending_path, token=admin_token)
        review = next(row for row in pending_reviews if row["answer"] == "我会先完成影响最大的任务，再验证效果。")
        request(api_port, base + "/research/blind-review/score", {
            "review_token": review["review_token"],
            "scores": dict.fromkeys(("blind_score_material", "blind_score_structure",
                                     "blind_score_evidence", "blind_score_followup"), 4),
        }, admin_token)
        progress = request(api_port, progress_path, token=admin_token)
        assert progress["awaiting_first_review"] == 0 and progress["single_review"] == 1, progress
        assert all(row["review_token"] != review["review_token"]
                   for row in request(api_port, pending_path, token=admin_token))
        from app.research.admin_stats.optional_deps import admin_stats_deps_available
        stats_path = base + "/research/admin/overview"
        before = None
        if admin_stats_deps_available():
            aggregate_export = Request(
                f"http://127.0.0.1:{api_port}{base}/research/admin/export",
                data=json.dumps({"format": "wide_csv"}).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {admin_token}"},
            )
            with urlopen(aggregate_export, timeout=10) as response:
                assert response.headers["Cache-Control"] == "no-store"
            first = request(api_port, stats_path, token=admin_token)
            before = request(api_port, stats_path, token=admin_token)
            assert before["cache_hit"] is True and first["filtered_n"] == before["filtered_n"], before
            activation = before["kpis"]["qualified_activation_itt"]
            assert activation["rate"] is None and activation["unconfirmed"] >= 1, activation
            experiment = request(api_port, base + "/research/admin/experiment?outcome=qualified_activation", token=admin_token)
            assert experiment["effects"] is None and experiment["bootstrap"] is None, experiment
            assert set(experiment["activation_counts"]) == {"00", "01", "10", "11"}, experiment
        try:
            download_event_rows(api_port, token)
            raise AssertionError("Non-admin downloaded research events")
        except HTTPError as exc:
            assert exc.code == 403, exc.code
        rows = download_event_rows(api_port, admin_token)

        async def check_export_audit():
            from app.research.admin_stats.audit import AUDIT_KEY

            client = from_url(f"redis://127.0.0.1:{redis_port}/0", decode_responses=True)
            try:
                audit = [json.loads(row) for row in await client.lrange(AUDIT_KEY, 0, -1)]
                expected = (
                    ("export_sessions", "jsonl", False), ("export_sessions", "csv", True),
                    ("export_panel", "jsonl", True), ("export_panel", "csv", False),
                    ("export_events", "jsonl", True),
                )
                for action, file_format, anonymize in expected:
                    assert any(
                        row["admin_id"] == admin_id and row["action"] == action
                        and row["params"] == {"format": file_format, "anonymize": anonymize}
                        for row in audit
                    ), action
            finally:
                await client.aclose()

        asyncio.run(check_export_audit())
        exported_cta = next(row for row in rows if row["event_id"] == cta["event_ids"][0])
        assert exported_cta["props"]["task_entry_click_id"] == click_id, exported_cta
        assert exported_cta["user_id"].startswith("anon_"), exported_cta
        pseudo = exported_cta["user_id"]
        safe_session = next(row for row in map(json.loads, pseudonymous_exports["export"].splitlines())
                            if row["session"]["id"] == linked_id)
        safe_csv_session = next(row for row in csv.DictReader(io.StringIO(pseudonymous_exports["export?format=csv"]))
                                if row["session_id"] == linked_id)
        safe_panel = next(row for row in map(json.loads, pseudonymous_exports["export/panel"].splitlines())
                          if row["user_id"] == pseudo)
        assert safe_session["session"]["user_id"] == safe_session["research_export"]["user_id"] == safe_csv_session["user_id"] == pseudo
        assert safe_panel["survey"]["A1"]["status"] == "answered", safe_panel
        assert "synthetic-free-text-must-not-export" not in json.dumps(rows), rows
        by_id = {row["event_id"]: row for row in rows}
        answer, feedback, revision = [by_id[event_id] for event_id in evidence["event_ids"]]
        assert [row["event"] for row in (answer, feedback, revision)] == [
            "interview.answer.submit", "feedback.view", "feedback.reject",
        ]
        assert all(row["props"]["session_id"] == linked_id for row in (answer, feedback, revision))
        assert answer["props"]["voice_duration_sec"] == 15.25
        assert revision["props"]["has_reason"] is True and "reason" not in revision["props"]
        request(api_port, base + "/research/consent", {"accepted": False}, token)
        try:
            request(api_port, timeline_path, token=admin_token)
            raise AssertionError("Withdrawn account remained available in the research timeline")
        except HTTPError as exc:
            assert exc.code == 404, exc.code
        progress = request(api_port, progress_path, token=admin_token)
        assert progress["single_review"] == 0 and progress["pending"] == 0, progress
        assert all(row["user_id"] != exported_cta["user_id"] for row in download_event_rows(api_port, admin_token))
        if before is not None:
            after = request(api_port, stats_path, token=admin_token)
            assert after["filtered_n"] == before["filtered_n"] - 1, (before, after)
        assert request(api_port, base + "/research/posttest/status", token=token)["due"] is False
        try:
            request(api_port, base + "/research/posttest/submit", {"answer": "撤回后不应被采集"}, token)
            raise AssertionError("Posttest accepted after withdrawal")
        except HTTPError as exc:
            assert exc.code == 403, exc.code
        new_consent = request(api_port, base + "/research/consent", {"accepted": True}, token)
        try:
            request(api_port, base + "/research/survey/answer", posttest_survey, token)
            raise AssertionError("A previous cycle's posttest unlocked the current survey")
        except HTTPError as exc:
            assert exc.code == 409, exc.code
        try:
            request(api_port, base + "/research/survey/answer", survey_submission, token)
            raise AssertionError("A survey from a previous consent cycle was accepted")
        except HTTPError as exc:
            assert exc.code == 409, exc.code
        cycle_check = request(api_port, base + "/research/events", {"events": [
            {"event": "report.view", "props": {"_consent_accepted_at": consent["accepted_at"]}},
            {"event": "report.view", "props": {"_consent_accepted_at": new_consent["accepted_at"]}},
        ]}, token)
        assert [entry["status"] for entry in cycle_check["outcomes"]] == ["rejected", "accepted"], cycle_check
        assert cycle_check["outcomes"][0]["reason"] == "consent_cycle_mismatch", cycle_check
        reconsented = request(api_port, timeline_path, token=admin_token)
        assert any(row["id"] == cycle_check["event_ids"][0] for row in reconsented["timeline"])
        assert not any(row["id"] == cta["event_ids"][0] or row["source"] == "survey" for row in reconsented["timeline"])
        if before is not None:
            assert before["kpis"]["posttest_7d_rate"]["numerator"] >= 1
            current = request(api_port, stats_path, token=admin_token)
            assert current["kpis"]["posttest_7d_rate"]["numerator"] == before["kpis"]["posttest_7d_rate"]["numerator"] - 1
        request(api_port, base + "/research/posttest/accelerate", {}, admin_token)
        request(api_port, base + "/research/posttest/submit", {"answer": "我会优先完成最重要的任务。"}, admin_token)
        followup = request(api_port, base + "/interview/sessions", day14_request, admin_token)
        followup_proof = followup["metadata"]["day14_followup"]
        followup_done = request(api_port, base + f"/interview/sessions/{followup['id']}/complete", {
            "duration_minutes": 1, "metadata": {"day14_followup": {"due_at": "forged"}},
        }, admin_token)
        assert followup_done["metadata"]["day14_followup"] == followup_proof
        panel_request = Request(
            f"http://127.0.0.1:{api_port}{base}/research/export/panel?anonymize=false",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        with urlopen(panel_request, timeout=10) as response:
            panel = [json.loads(line) for line in response.read().decode().splitlines() if line]
        followup_row = next(row for row in panel if row["user_id"] == admin_id)
        assert followup_row["auto"]["day14_followup_completed_at"] == followup_done["completed_at"]
        assert "voluntary_activation_14d" not in followup_row["auto"]

        async def check_posttest_event():
            client = from_url(f"redis://127.0.0.1:{redis_port}/0", decode_responses=True)
            try:
                stream = await client.xrange(f"research:event:{admin_id}")
                enqueued = [json.loads(fields["props"]) for _, fields in stream if fields["event"] == "survey.enqueued"]
                assert any(entry["trigger"] == "posttest_day7" for entry in enqueued), enqueued
            finally:
                await client.aclose()

        asyncio.run(check_posttest_event())
        request(api_port, base + "/auth/register", {"email": "browser-smoke@example.test", "password": "Testing123!", "name": "Browser"})
        browser_login = request(api_port, base + "/auth/login", {"email": "browser-smoke@example.test", "password": "Testing123!"})
        browser_token = browser_login["access_token"]
        browser_user = browser_login["user"]
        browser_consent = request(api_port, base + "/research/consent", {"accepted": True}, browser_token)
        browser_user = {**browser_user, "isAdmin": False, "researchConsent": {"accepted": True, "acceptedAt": browser_consent["accepted_at"]}}
        practice_login = {"email": "question-practice@example.test", "password": "Testing123!"}
        request(api_port, base + "/auth/register", {**practice_login, "name": "Practice"})
        practice = request(api_port, base + "/auth/login", practice_login)
        upload_smoke_resume(api_port, practice["access_token"], "Python 浏览器项目")
        personal = request(api_port, base + "/questions?scope=mine&type=resume_specific", token=practice["access_token"])[0]
        hr_session = request(api_port, base + "/interview/sessions", {
            "type": "interview", "rounds": [{"name": "HR 面", "type": "hr", "question_count": 1}],
        }, practice["access_token"])
        structured_session = request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"mode": "structured"},
        }, practice["access_token"])
        other_structured = request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"mode": "structured", "structured": {"kind": "soe"}},
        }, practice["access_token"])
        timed_structured = request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"mode": "structured", "structured": {"kind": "civil", "total_minutes": 1 / 60}},
        }, practice["access_token"])
        legacy_oneway = request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"interview_mode": "one_way", "one_way_formal_started": True,
                "one_way": {"prep_sec": 1, "answer_sec": 1}},
            "rounds": [{"name": "正式面试", "question_count": 2}],
        }, practice["access_token"])
        request(api_port, base + f"/interview/sessions/{legacy_oneway['id']}/score-answer", {
            "round_index": 0, "question_index": 0, "answer_text": "我整理了需求，安排团队复核，并按时完成项目。",
        }, practice["access_token"])
        interrupted_oneway = request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"mode": "one_way", "one_way_formal_started": True},
            "rounds": [{"name": "正式面试", "question_count": 1}],
        }, practice["access_token"])
        for index, _ in enumerate(interrupted_oneway["rounds"][0]["questions"]):
            request(api_port, base + f"/interview/sessions/{interrupted_oneway['id']}/score-answer", {
                "round_index": 0, "question_index": index, "answer_text": "我核对了原始记录，并请同事一起验证处理结果。",
            }, practice["access_token"])
        demos = [request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"participation_mode": "demo", "task_continuity": continuity},
        }, practice["access_token"])["id"] for continuity in ("independent", "linked")]
        legacy_english = request(api_port, base + "/interview/sessions", {
            "type": "interview", "metadata": {"lang": "en-US", "question_ids": ["removed-question"]},
        }, practice["access_token"])
        subprocess.run(
            [python, str(Path(__file__).with_name("browser_smoke.py"))],
            input=json.dumps({
                "api_port": api_port, "token": browser_token, "user": browser_user,
                "practice_account": practice,
                "practice_question": {"id": personal["id"], "title": personal["title"]},
                "interrupted_oneway_id": interrupted_oneway["id"],
                "demo_ids": demos,
                "legacy_english_id": legacy_english["id"],
                "structured_id": structured_session["id"],
                "other_structured_id": other_structured["id"],
                "timed_structured_id": timed_structured["id"],
                "legacy_oneway": {"id": legacy_oneway["id"], "title": legacy_oneway["rounds"][0]["questions"][1]["title"]},
                "hr_session": {"id": hr_session["id"], "title": hr_session["rounds"][0]["questions"][0]["title"]},
            }, ensure_ascii=False),
            text=True, check=True,
        )

        async def check_browser_data():
            client = from_url(f"redis://127.0.0.1:{redis_port}/0", decode_responses=True)
            try:
                user_id = browser_user["id"]
                answer = json.loads(await client.hget(f"research:survey:{user_id}", "A1"))
                assert answer["status"] == "answered", answer
                events = await client.xrange(f"research:event:{user_id}")
                shown = [fields for _, fields in events if fields["event"] == "survey.shown"]
                assert shown and json.loads(shown[0]["props"]).get("_client_event_id"), shown
                assert json.loads(shown[0]["props"]).get("_consent_accepted_at") == browser_consent["accepted_at"], shown
                shown_props = json.loads(shown[0]["props"])
                assert answer["offer_event_id"] == shown_props["offer_event_id"]
                offered = next(fields for entry_id, fields in events if entry_id == shown_props["offer_event_id"])
                assert offered["event"] == "survey.offered"
                assert json.loads(offered["props"])["item_ids"] == shown_props["item_ids"]
                triage = next(json.loads(fields["props"]) for _, fields in events if fields["event"] == "copilot.triage")
                timing = next(json.loads(fields["props"]) for _, fields in events if fields["event"] == "copilot.triage_response")
                assert timing["triage_id"] == triage["triage_id"], (triage, timing)
                assert timing["request_elapsed_ms"] >= 0 and timing["outcome"] == "recommendation", timing
                exposures = [json.loads(fields["props"]) for _, fields in events if fields["event"] == "series.episode_viewed"]
                assert exposures, events
                exposure = exposures[0]
                served = request(api_port, base + f"/series/{exposure['series_id']}", token=browser_token)
                assert exposure["content_version"] == served["content_version"], exposure
                assert exposure["variant"] == served["variant"], exposure
                assert exposure["exposure_basis"] == "viewport_half_visible" and exposure["planned_variant"], exposure
                exported_events = download_event_rows(api_port, admin_token)
                click = next(row for row in exported_events if row["event"] == "series.task_started")
                cta = next(row for row in exported_events if row["event"] == "task_page.cta_clicked"
                           and row["props"].get("series_task_click_id") == click["props"]["series_task_click_id"])
                viewed = next(row for row in exported_events if row["event"] == "series.episode_viewed"
                              and row["props"]["series_page_view_id"] == click["props"]["series_page_view_id"]
                              and row["props"]["episode_id"] == click["props"]["episode_id"])
                assert viewed["props"]["content_version"] == click["props"]["content_version"]
                assert viewed["user_id"] == click["user_id"] == cta["user_id"]
                assert click["props"]["task_slug"] == cta["props"]["task_id"] and cta["props"]["task_entry_click_id"]
            finally:
                await client.aclose()

        asyncio.run(check_browser_data())
        print("PASS: browser display event and survey answer reached the isolated backend")
        if mongo_uri:
            request(api_port, base + "/research/events", {"events": [{
                "event": "task.steps_to_start", "props": {
                    "steps": 3, "_consent_accepted_at": browser_consent["accepted_at"],
                },
            }]}, browser_token)
            check_snapshot_restore(root, env, api_port, admin_token, admin_id, browser_user["id"])
            print("PASS: Redis RDB and MongoDB BSON restore preserved research events, metric provenance and survey answers")
            from app.core.redis_client import set_json
            from app.research.auto_fields import get_auto_fields, get_auto_metadata, set_auto_field
            from app.research.client_events import ingest_client_events
            from app.research.events import append_research_event, read_event_stream
            from app.research.keys import auto_hash_key, auto_meta_key, event_stream_key, survey_hash_key
            from app.research.survey_answers import get_survey_answers
            from app.research.survey_engine import enqueue_trigger, get_pending_survey_items
            from app.research.survey_responses import record_survey_response
            from app.core.migration import migrate_redis_to_mongo
            from app.core.index_store import get_all_user_ids, index_user_registration
            from app.research.blind_review import BLIND_RUBRIC, enqueue_posttest_for_blind_review, get_posttest_review_export, list_blind_review_batch, submit_blind_scores
            from app.services.research_survey_service import export_research_panel, submit_survey_answers

            async def check_real_mongodb():
                client = from_url(f"redis://127.0.0.1:{redis_port}/1", decode_responses=True)
                await mongo_store.init_connection()
                assert mongo_store.mode == "mongodb_motor_live"
                try:
                    uid = "recovery-user"
                    await set_json(client, f"user:{uid}", {"id": uid, "research_consent": {"accepted": True}})
                    quota_user = "quota-smoke"
                    await set_json(client, f"user:{quota_user}", {"id": quota_user, "research_consent": {"accepted": True}})
                    await enqueue_trigger(client, quota_user, "consent_granted")
                    offers = await asyncio.gather(*[get_pending_survey_items(client, quota_user) for _ in range(6)])
                    assert sum(bool(offer.get("offer_event_id")) for offer in offers) == 2, offers
                    assert sum(offer["blocked_reason"] == "rate_limit" for offer in offers) == 4, offers
                    queue_user = "queue-smoke"
                    await set_json(client, f"user:{queue_user}", {"id": queue_user, "research_consent": {"accepted": True}})
                    queue_key = f"survey:queue:{queue_user}"
                    await mongo_store.upsert_by_cache_key(queue_key, {"items": {}})
                    queue_collection = mongo_store.collection("surveys")
                    queue_update = queue_collection.update_one
                    both_queued = asyncio.Event()
                    claims = 0

                    async def overlap_queue_writes(query, update, **kwargs):
                        nonlocal claims
                        if query.get("_id") == queue_key and "queue_version" in query and claims < 2:
                            claims += 1
                            if claims == 2:
                                both_queued.set()
                            await both_queued.wait()
                        return await queue_update(query, update, **kwargs)

                    with patch.object(queue_collection, "update_one", side_effect=overlap_queue_writes):
                        await asyncio.wait_for(asyncio.gather(
                            enqueue_trigger(client, queue_user, "feedback_view_first"),
                            enqueue_trigger(client, queue_user, "report_view_first"),
                        ), timeout=5)
                    await index_user_registration(client, user_id=uid, email="recovery@example.test")
                    await set_auto_field(client, uid, "test_metric", 7, source_event_id="123-1")
                    await client.hset(auto_hash_key(uid), "test_metric", "99")
                    await client.hset(auto_meta_key(uid), "test_metric", '{"source_event_id":"stale"}')
                    await migrate_redis_to_mongo(client, mongo_store)
                    event_id = await append_research_event(client, uid, "report.view", props={"session_id": "s1"})
                    item = {"event": "nav.change", "props": {"reselect": True, "_client_event_id": "before-checkpoint"}}
                    receipts = mongo_store.collection("system_indexes")
                    update_receipt = receipts.update_one

                    async def interrupt_stream_checkpoint(query, update, **kwargs):
                        if (update.get("$set") or {}).get("phase") == "stream_appended":
                            raise OSError("injected interruption before Mongo checkpoint")
                        return await update_receipt(query, update, **kwargs)

                    outcomes = []
                    with patch.object(receipts, "update_one", side_effect=interrupt_stream_checkpoint):
                        await ingest_client_events(client, uid, [item], outcomes=outcomes)
                    assert outcomes[0]["status"] == "retry", outcomes
                    original = (await client.xrevrange(event_stream_key(uid), count=1))[0]
                    retry_ids = await asyncio.gather(*[ingest_client_events(client, uid, [item]) for _ in range(2)])
                    assert any(ids == [original[0]] for ids in retry_ids), retry_ids
                    matching = [entry for entry in await client.xrange(event_stream_key(uid)) if entry[1]["event"] == "nav.change"]
                    assert matching == [original], matching
                    durable = await mongo_store.collection("research_events").find_one({"_id": f"{uid}:{original[0]}"})
                    assert durable["ts"] == original[1]["ts"]
                    auto_collection = mongo_store.collection("surveys")
                    auto_update = auto_collection.update_one
                    both_counted = asyncio.Event()
                    counter_claims = 0

                    async def overlap_counter_writes(query, update, **kwargs):
                        nonlocal counter_claims
                        if "fields.entry_reselect_count" in query and counter_claims < 2:
                            counter_claims += 1
                            if counter_claims == 2:
                                both_counted.set()
                            await both_counted.wait()
                        return await auto_update(query, update, **kwargs)

                    with patch.object(auto_collection, "update_one", side_effect=overlap_counter_writes):
                        concurrent_ids = await asyncio.wait_for(asyncio.gather(*[
                            ingest_client_events(client, uid, [{
                                "event": "nav.change",
                                "props": {"reselect": True, "_client_event_id": f"concurrent-counter-{index}"},
                            }])
                            for index in range(2)
                        ]), timeout=5)
                    counters = await get_auto_fields(client, uid)
                    sources = await get_auto_metadata(client, uid)
                    assert counters["entry_reselect_count"] == counters["C3-auto"] == 3
                    assert sources["entry_reselect_count"] == sources["C3-auto"]
                    assert sources["entry_reselect_count"]["source_event_id"] in [ids[0] for ids in concurrent_ids]
                    after_counter = {
                        "event": "nav.change", "props": {"reselect": True, "_client_event_id": "counter-checkpoint"},
                    }

                    async def interrupt_counter_checkpoint(query, update, **kwargs):
                        if query.get("phase") == "dispatching" and update["$set"].get("phase") == "derived":
                            raise OSError("injected interruption after saving the counter")
                        return await update_receipt(query, update, **kwargs)

                    outcomes = []
                    with patch.object(receipts, "update_one", side_effect=interrupt_counter_checkpoint):
                        await ingest_client_events(client, uid, [after_counter], outcomes=outcomes)
                    assert outcomes[0]["status"] == "retry", outcomes
                    counter_event = (await client.xrevrange(event_stream_key(uid), count=1))[0][0]
                    later = await ingest_client_events(client, uid, [{
                        **after_counter, "props": {**after_counter["props"], "_client_event_id": "later-counter"},
                    }])
                    assert len(later) == 1
                    assert (await get_auto_metadata(client, uid))["entry_reselect_count"]["source_event_id"] == later[0]
                    assert await ingest_client_events(client, uid, [after_counter]) == [counter_event]
                    assert (await get_auto_fields(client, uid))["entry_reselect_count"] == 5
                    assert (await get_auto_metadata(client, uid))["entry_reselect_count"]["source_event_id"] == later[0]
                    await record_survey_response(client, uid, "A1", value="首次求职")
                    await client.delete(survey_hash_key(uid))
                    await client.hset(survey_hash_key(uid), "A1", json.dumps({"status": "answered", "value": "旧缓存"}))
                    survey_receipts = mongo_store.collection("surveys")
                    update_survey = survey_receipts.update_one

                    async def interrupt_survey_confirmation(query, update, **kwargs):
                        if query.get("responses.A7a") == "processing":
                            raise OSError("injected interruption before survey confirmation")
                        return await update_survey(query, update, **kwargs)

                    skip = [{"item_id": "A7a", "skipped": True}]
                    user = SimpleNamespace(id=uid)
                    with patch.object(survey_receipts, "update_one", side_effect=interrupt_survey_confirmation):
                        try:
                            await submit_survey_answers(client, user, skip, submission_id="confirmation-failure")
                        except OSError:
                            pass
                        else:
                            raise AssertionError("Expected survey confirmation failure")
                    retried = await submit_survey_answers(client, user, skip, submission_id="confirmation-failure")
                    assert retried[0]["status"] == "no_response", retried
                    answers = await get_survey_answers(client, uid)
                    assert answers["A1"]["value"] == "首次求职" and answers["A7a"]["status"] == "no_response"
                    stream = await client.xrange(event_stream_key(uid))
                    assert sum(fields["event"] == "survey.skip" for _, fields in stream) == 1
                    await enqueue_posttest_for_blind_review(client, uid, "验证后测回答")
                    await client.flushdb()
                    assert (await get_pending_survey_items(client, quota_user))["blocked_reason"] == "rate_limit"
                    queue = await mongo_store.find_by_cache_key(queue_key)
                    assert set(queue["items"]) == {"F2b", "F3a", "C1", "C4", "F1"}, queue
                    assert (await get_pending_survey_items(client, queue_user))["items"]
                    assert (await get_auto_fields(client, uid))["test_metric"] == 7
                    assert (await get_auto_metadata(client, uid))["test_metric"]["source_event_id"] == "123-1"
                    assert event_id in [event["id"] for event in await read_event_stream(client, uid)]
                    assert (await get_survey_answers(client, uid))["A1"]["value"] == "首次求职"
                    assert uid in await get_all_user_ids(client)
                    panel = [json.loads(line) for line in (await export_research_panel(client, anonymize=False)).splitlines()]
                    row = next(entry for entry in panel if entry["user_id"] == uid)
                    assert row["auto_meta"]["test_metric"]["source_event_id"] == "123-1"
                    assert row["survey"]["A1"]["value"] == "首次求职"
                    for sequence in range(1, 13):
                        await mongo_store.insert_document("research_events", {
                            "_id": f"ordering:1000-{sequence}", "user_id": "ordering",
                            "stream_entry_id": f"1000-{sequence}", "event": "report.view", "props": {},
                        })
                    ordered = await read_event_stream(client, "ordering", count=3)
                    assert [entry["id"] for entry in ordered] == ["1000-10", "1000-11", "1000-12"]
                    pending = await list_blind_review_batch(client)
                    token = next(item["review_token"] for item in pending if item["answer"] == "验证后测回答")
                    collection = mongo_store.collection("surveys")
                    original_update = collection.update_one
                    gate, arrived = asyncio.Event(), [0]
                    async def simultaneous_claim(query, update, **kwargs):
                        if query.get("status") == "pending":
                            arrived[0] += 1
                            if arrived[0] == 2:
                                gate.set()
                            await asyncio.wait_for(gate.wait(), 5)
                        return await original_update(query, update, **kwargs)
                    with patch.object(collection, "update_one", side_effect=simultaneous_claim):
                        results = await asyncio.gather(
                            submit_blind_scores(client, token, {"blind_score_material": 4}, reviewer_id="reviewer-1"),
                            submit_blind_scores(client, token, {"blind_score_material": 5}, reviewer_id="reviewer-2"),
                            return_exceptions=True,
                        )
                    assert sum(result is None for result in results) == 1, results
                    assert sum(isinstance(result, ValueError) for result in results) == 1, results
                    await client.flushdb()
                    assert all(item["answer"] != "验证后测回答" for item in await list_blind_review_batch(client))
                    await enqueue_posttest_for_blind_review(client, uid, "独立双评", posttest_session_id="dual-smoke")
                    item = next(row for row in await list_blind_review_batch(client, reviewer_id="reviewer-a")
                                if row["answer"] == "独立双评")
                    gate.clear()
                    arrived[0] = 0
                    with patch.object(collection, "update_one", side_effect=simultaneous_claim):
                        await asyncio.gather(
                            submit_blind_scores(client, item["review_token"], dict.fromkeys(BLIND_RUBRIC, 3), reviewer_id="reviewer-a"),
                            submit_blind_scores(client, item["review_token"], dict.fromkeys(BLIND_RUBRIC, 4), reviewer_id="reviewer-b"),
                        )
                    dual = await get_posttest_review_export("dual-smoke")
                    assert sorted(entry["scores"][BLIND_RUBRIC[0]] for entry in dual["reviews"]) == [3, 4], dual
                    assert all("reviewer_id" not in entry for entry in dual["reviews"]), dual
                    arm_counts = [await mongo_store.collection("users").count_documents({"experiment_assignment.arm": arm}) for arm in ("00", "01", "10", "11")]
                    await _pick_balanced_arm(client, "cold-new-user", override_arm=None, source="consent_accept")
                    recovered_counts = [int(await client.get(f"research:arm_count:{arm}")) for arm in ("00", "01", "10", "11")]
                    assert sum(recovered_counts) == sum(arm_counts) + 1, (arm_counts, recovered_counts)
                    pipe = client.pipeline(transaction=False)
                    for index in range(1005):
                        pipe.xadd("research:event:legacy-user", {"event": "report.view", "ts": "2026-01-01", "props": "{}"})
                    await pipe.execute()
                    result = await migrate_redis_to_mongo(client, mongo_store)
                    assert result["errors"] == 0, result
                    assert result["migrated_events"] == 1005, result
                    with tempfile.TemporaryDirectory() as fallback:
                        target = mongo_store.collection("users")
                        await target.insert_one({"_id": "user:conflict", "name": "live"})
                        file = Path(fallback) / "users.json"
                        file.write_text(json.dumps({"user:conflict": {"_id": "user:conflict", "name": "offline"}, "user:new": {"_id": "user:new", "name": "new"}}))
                        with patch("app.core.mongo_client.FALLBACK_DIR", Path(fallback)):
                            assert await mongo_store.reconcile_fallback_to_live() == 1
                            assert "user:conflict" in json.loads(file.read_text())
                        assert (await target.find_one({"_id": "user:conflict"}))["name"] == "live"
                        assert (await target.find_one({"_id": "user:new"}))["name"] == "new"
                    await check_posttest_completion_recovery(client)
                    await check_referral_binding_recovery(client)
                    await check_org_consent_recovery(client)
                    await check_org_join_recovery(client)
                    await check_org_directory_recovery(client)
                    await check_legacy_org_membership_recovery(client)
                    await check_org_mentor_grant_recovery(client)
                    await check_org_workshop_completion_recovery(client)
                    await check_org_manual_share_recovery(client)
                    await check_followup_event_recovery(
                        client, root, {**env, "REDIS_URL": f"redis://127.0.0.1:{redis_port}/1"},
                    )
                    await check_practice_event_recovery(client)
                    await check_coding_event_recovery(client)
                    await check_scoring_event_recovery(client)
                    await check_feedback_survey_confirmation(client)
                    await check_probe_counter_recovery(client)
                    await check_qualified_activation_recovery(client)
                    await check_revision_event_recovery(client)
                    await check_story_event_recovery(client)
                    await check_expired_event_append(client)
                    await check_mixed_account_key_migration(client)
                    await check_session_history_recovery(client)
                    await check_consent_event_recovery(client)
                    await check_survey_cycle_withdrawal(client)
                    await check_survey_answer_cycle(client)
                finally:
                    await client.aclose()
                    await mongo_store._motor_client.drop_database(mongo_db_name)
                    await mongo_store.close()

            asyncio.run(check_real_mongodb())
            print("PASS: real MongoDB event and metric recovery, missing-document import and conflict preservation")
        print("PASS: concurrent balanced assignment and isolated HTTP consent, events, survey validation and seven-day posttest trigger")
    finally:
        api.terminate()
        redis.terminate()
        api.wait(timeout=5)
        redis.wait(timeout=5)
        if mongo_uri:
            # Also clean up if HTTP or browser checks fail before check_real_mongodb.
            from pymongo import MongoClient
            client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
            try:
                client.drop_database(mongo_db_name)
            finally:
                client.close()
