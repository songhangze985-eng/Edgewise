from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from redis.asyncio import Redis

from app.api.deps import get_current_user, get_optional_user, get_redis
from app.api.uploads import read_upload_bytes
from app.core.index_store import index_add_question_id
from app.core.mongo_client import mongo_store
from app.core.redis_client import get_json, load_question_catalog, set_json
from app.models.schemas import (
    QuestionResponse,
    QuestionUploadItem,
    QuestionUploadResponse,
    UserInDB,
)
from app.services.document_parse import UPLOAD_TEXT_MAX_CHARS, extract_text_from_upload
from app.services.question_record import build_question_record, can_read_question, suggest_related_questions
from app.services.question_text_parse import parse_questions_from_text

router = APIRouter(prefix="/questions", tags=["questions"])


def _question_response(question: dict, visible_by_id: dict[str, dict]) -> QuestionResponse:
    related = []
    for link in question.get("related") or []:
        target = visible_by_id.get(link["id"])
        if target is not None:
            related.append({"id": target["id"], "title": target["title"]})
    return QuestionResponse.model_validate({**question, "related": related})


@router.get("", response_model=list[QuestionResponse])
async def list_questions(
    category: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    type: str | None = Query(default=None, alias="type"),
    scope: str | None = Query(default=None),
    redis: Redis = Depends(get_redis),
    current_user: UserInDB = Depends(get_current_user),
) -> list[QuestionResponse]:
    questions = await load_question_catalog(redis)
    owner_id = current_user.id if scope == "mine" else None
    visible_by_id = {q["id"]: q for q in questions if can_read_question(q, owner_id)}
    filtered: list[QuestionResponse] = []
    for question in visible_by_id.values():
        qtype = question.get("type") or "professional"
        if type is not None and qtype != type:
            continue
        if category is not None and question["category"] != category:
            continue
        if difficulty is not None and question["difficulty"] != difficulty:
            continue
        filtered.append(_question_response(question, visible_by_id))
    return filtered


@router.post("/upload", response_model=QuestionUploadResponse, status_code=status.HTTP_201_CREATED)
async def upload_questions_file(
    file: UploadFile = File(...),
    current_user: UserInDB = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> QuestionUploadResponse:
    file_bytes = await read_upload_bytes(file)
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

    existing_questions = await load_question_catalog(redis)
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


@router.get("/{question_id}", response_model=QuestionResponse, openapi_extra={"security": [{}]})
async def get_question(
    question_id: str,
    redis: Redis = Depends(get_redis),
    current_user: UserInDB | None = Depends(get_optional_user),
) -> QuestionResponse:
    question = await get_json(redis, f"question:{question_id}")
    owner_id = current_user.id if current_user else None
    if question is None or not can_read_question(question, owner_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Question not found",
        )
    catalog = await load_question_catalog(redis)
    visible_by_id = {q["id"]: q for q in catalog if can_read_question(q, owner_id)}
    if not question.get("related"):
        question = {**question, "related": suggest_related_questions(question, list(visible_by_id.values()))}
    return _question_response(question, visible_by_id)
