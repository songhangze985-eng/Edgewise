from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from redis.asyncio import Redis

from app.api.deps import get_current_admin, get_current_user, get_redis
from app.core.index_store import get_all_question_ids, index_add_question_id
from app.core.mongo_client import mongo_store
from app.core.redis_client import (
    QUESTIONS_LIST_CACHE_KEY,
    _CACHE_TELEMETRY,
    _safe_redis_set,
    get_json,
    set_json,
)
from app.models.schemas import (
    QuestionCreate,
    QuestionRelatedItem,
    QuestionResponse,
    QuestionStar,
    QuestionUploadItem,
    QuestionUploadResponse,
    UserInDB,
)
from app.services.document_parse import UPLOAD_TEXT_MAX_CHARS, extract_text_from_upload
from app.services.question_record import build_question_record
from app.services.question_text_parse import parse_questions_from_text

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
CHUNK_SIZE = 64 * 1024


async def _read_upload_file_bounded(file: UploadFile, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    chunks: list[bytes] = []
    total_size = 0
    while True:
        chunk = await file.read(CHUNK_SIZE)
        if not chunk:
            break
        total_size += len(chunk)
        if total_size > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"文件大小超过限制（最大 {max_bytes // (1024 * 1024)}MB）",
            )
        chunks.append(chunk)
    return b"".join(chunks)

router = APIRouter(prefix="/questions", tags=["questions"])


async def _load_all_questions(redis: Redis) -> list[dict]:
    cached_raw = await redis.get(QUESTIONS_LIST_CACHE_KEY)
    if cached_raw:
        try:
            parsed = json.loads(cached_raw)
            if isinstance(parsed, list) and parsed:
                _CACHE_TELEMETRY["hits"] += 1
                return parsed
        except Exception:
            pass

    _CACHE_TELEMETRY["misses"] += 1
    question_ids = await get_all_question_ids(redis)
    questions: list[dict] = []
    for question_id in question_ids:
        question = await get_json(redis, f"question:{question_id}")
        if question:
            questions.append(question)

    questions.sort(key=lambda item: item["id"])
    if questions:
        await _safe_redis_set(
            redis,
            QUESTIONS_LIST_CACHE_KEY,
            json.dumps(questions, ensure_ascii=False),
            ex=3600,
        )
    return questions


@router.get("", response_model=list[QuestionResponse])
async def list_questions(
    category: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    type: str | None = Query(default=None, alias="type"),
    scope: str | None = Query(default=None),
    redis: Redis = Depends(get_redis),
    current_user: UserInDB = Depends(get_current_user),
) -> list[QuestionResponse]:
    questions = await _load_all_questions(redis)
    filtered: list[dict] = []
    for question in questions:
        qtype = question.get("type") or "professional"
        if qtype == "resume_specific":
            if scope == "mine":
                if question.get("user_id") != current_user.id:
                    continue
            else:
                continue
        if type is not None and qtype != type:
            continue
        if category is not None and question["category"] != category:
            continue
        if difficulty is not None and question["difficulty"] != difficulty:
            continue
        filtered.append(question)
    return [QuestionResponse.model_validate(question) for question in filtered]


@router.post("/upload", response_model=QuestionUploadResponse, status_code=status.HTTP_201_CREATED)
async def upload_questions_file(
    file: UploadFile = File(...),
    current_user: UserInDB = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> QuestionUploadResponse:
    file_bytes = await _read_upload_file_bounded(file, MAX_UPLOAD_BYTES)
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty",
        )

    file_name = file.filename or "questions.bin"
    content_type = file.content_type or "application/octet-stream"
    preview_text, _ = extract_text_from_upload(
        file_name,
        content_type,
        file_bytes,
        max_chars=UPLOAD_TEXT_MAX_CHARS,
    )
    if not preview_text or not preview_text.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="无法从该文件提取可读文本",
        )

    parsed_payloads = parse_questions_from_text(preview_text)
    if not parsed_payloads:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="未能从文本中识别题目，请使用编号列表、Q 开头行或空行分隔题目",
        )

    existing_questions = await _load_all_questions(redis)
    imported: list[QuestionUploadItem] = []

    for payload in parsed_payloads:
        question_id = uuid4().hex[:8].upper()
        while await redis.sismember("questions:all", question_id):
            question_id = uuid4().hex[:8].upper()

        question_record = build_question_record(
            {**payload, "id": question_id, "tags": payload.get("tags", ["用户上传"])},
            existing_questions=existing_questions,
        )
        await set_json(redis, f"question:{question_id}", question_record)
        await index_add_question_id(redis, question_id)
        existing_questions.append(question_record)
        imported.append(QuestionUploadItem(id=question_id, title=question_record["title"]))

    upload_meta = {
        "id": uuid4().hex,
        "file_name": file_name,
        "content_type": content_type,
        "imported": len(imported),
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }
    await redis.sadd(f"user:{current_user.id}:question_uploads", upload_meta["id"])
    await set_json(redis, f"user:{current_user.id}:question_upload:{upload_meta['id']}", upload_meta)

    return QuestionUploadResponse(
        imported=len(imported),
        questions=imported,
        preview_text_len=len(preview_text),
    )


@router.get("/{question_id}", response_model=QuestionResponse)
async def get_question(
    question_id: str,
    redis: Redis = Depends(get_redis),
) -> QuestionResponse:
    question = await get_json(redis, f"question:{question_id}")
    if question is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Question not found",
        )
    if not question.get("related"):
        all_questions = await _load_all_questions(redis)
        question["related"] = [
            QuestionRelatedItem.model_validate(item).model_dump()
            for item in build_question_record(question, existing_questions=all_questions)["related"]
        ]
    if question.get("star"):
        question["star"] = QuestionStar.model_validate(question["star"]).model_dump()
    return QuestionResponse.model_validate(question)
