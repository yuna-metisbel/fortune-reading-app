import asyncio
import json as _json
import re
from datetime import date, time, datetime
from pathlib import Path
from typing import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.requests import Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import async_session, get_db
from app.deps import get_browser_user
from app.models import JST, Profile, Reading, User
from app.services.claude_client import generate_message, stream_message
from app.services.character_types import TYPES
from app.services.type_rule import VERSION, report, instructions, fixed_content
from app.services.image_generator import generate_reading_image
from app.services.prompts import (
    SYSTEM_PROMPT_COMPATIBILITY,
    SYSTEM_PROMPT_PERSONAL,
    SYSTEM_PROMPT_CHARACTER,
    build_compatibility_user_prompt,
    build_personal_user_prompt,
    get_zodiac_sign,
)
from app.services.numerology import calculate_life_path
from app.services.rokusei import calculate_cycle_position, calculate_rokusei
from app.services.shichusuimei import calculate_year_pillar

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _parse_cognitive_profile(content: str, is_compat: bool = False) -> list[dict]:
    """Parse cognitive profile scores from reading content.

    Personal format: - 分析力：**82** ── 説明
    Compat table:    | 分析力 | 55 | 82 |
    """
    if not content:
        return []

    names = ["分析力", "直感力", "共感力", "決断速度", "柔軟性"]
    result = []

    if is_compat:
        for name in names:
            m = re.search(rf'\|\s*{name}\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|', content)
            if m:
                result.append({"name": name, "value1": int(m.group(1)), "value2": int(m.group(2))})
    else:
        for name in names:
            m = re.search(rf'{name}[：:]\s*\**(\d+)\**', content)
            if m:
                result.append({"name": name, "value": int(m.group(1))})

    return result


async def _generate_type_badge(reading_id: int):
    """Generate a 〇〇タイプ badge from reading content."""
    try:
        async with async_session() as db:
            reading = await db.get(Reading, reading_id)
            if not reading or not reading.content or reading.type_badge:
                return
            prompt = f"""以下の占い結果から、この人を一言で表す「〇〇タイプ」を生成してください。

ルール:
- 「〇〇タイプ」の形式で、〇〇は4-8文字
- ポジティブで、本人が自己紹介に使いたくなるもの
- 例: 「静かな革命家タイプ」「直感の魔術師タイプ」「愛の建築家タイプ」「言葉の錬金術師タイプ」
- JSON形式で返す: {{"type_badge": "〇〇タイプ"}}
- JSON以外のテキストは一切含めない

占い結果:
{reading.content[:1500]}"""

            raw = await generate_message(
                "あなたは占い結果からパーソナリティタイプを抽出する専門家です。JSONのみ出力してください。",
                prompt,
            )
            match = re.search(r'\{.*?\}', raw, re.DOTALL)
            if match:
                data = _json.loads(match.group())
                reading.type_badge = data.get("type_badge", "")
            else:
                data = _json.loads(raw)
                reading.type_badge = data.get("type_badge", "")
            await db.commit()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Pydantic request models
# ---------------------------------------------------------------------------

class PersonalReadingRequest(BaseModel):
    nickname: str
    birth_date: str
    birth_time: str | None = None
    birth_place: str | None = None
    gender: str | None = None
    blood_type: str | None = None
    theme: str | None = None


class CompatibilityReadingRequest(BaseModel):
    person1_nickname: str
    person1_birth_date: str
    person1_birth_time: str | None = None
    person1_birth_place: str | None = None
    person1_gender: str | None = None
    person1_blood_type: str | None = None
    person2_nickname: str
    person2_birth_date: str
    person2_birth_time: str | None = None
    person2_birth_place: str | None = None
    person2_gender: str | None = None
    person2_blood_type: str | None = None
    relationship_type: str
    met_date: str | None = None
    theme: str


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def _compute_fortune_data(birth_date_str: str) -> tuple[dict | None, dict | None, dict | None]:
    """生年月日文字列から六星占術・四柱推命・数秘術の計算結果を返す。"""
    try:
        bd = date.fromisoformat(_zen_to_han(birth_date_str))
        rokusei_result = calculate_rokusei(bd.year, bd.month, bd.day)
        current_year = date.today().year
        cycle = calculate_cycle_position(bd.year, bd.month, bd.day, current_year)
        rokusei_result["cycle_position"] = cycle["cycle_position"]
        rokusei_result["is_daisakkai"] = cycle["is_daisakkai"]
        rokusei_result["cycle_year"] = cycle["cycle_year"]
        rokusei_result["star_full"] += f"／{current_year}年の運勢位置：{cycle['cycle_position']}"
        if cycle["is_daisakkai"]:
            rokusei_result["star_full"] += "【大殺界】"
        shichusuimei_result = calculate_year_pillar(bd.year)
        numerology_result = calculate_life_path(bd.year, bd.month, bd.day)
        return rokusei_result, shichusuimei_result, numerology_result
    except (ValueError, TypeError):
        return None, None, None


def _zen_to_han(s: str) -> str:
    return s.translate(str.maketrans('０１２３４５６７８９', '0123456789'))


async def _get_or_create_profile(
    db: AsyncSession,
    user_id: int,
    nickname: str,
    birth_date_str: str,
    birth_time_str: str | None,
    birth_place: str | None,
    gender: str | None,
    blood_type: str | None,
) -> Profile:
    try:
        birth_date = date.fromisoformat(_zen_to_han(birth_date_str))
        birth_time = time.fromisoformat(_zen_to_han(birth_time_str)) if birth_time_str else None
        if birth_date.year < 1800 or birth_date > datetime.now(JST).date():
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=422, detail="生年月日と出生時刻を確認してください")

    profile = Profile(
        user_id=user_id,
        nickname=nickname,
        birth_date=birth_date,
        birth_time=birth_time,
        birth_place=birth_place,
        gender=gender,
        blood_type=blood_type,
    )
    db.add(profile)
    await db.flush()
    return profile


# ---------------------------------------------------------------------------
# POST /api/readings/personal/stream
# ---------------------------------------------------------------------------

# Only curated visual descriptions go to the image provider.
_ARCHETYPES = {
    "listener": ("気配り 翻訳 家族 調和 共感 聞き 寄り添 優し 気持ち 支え 心 配慮 癒", "empathetic listener holding a glowing heart-shaped letter"),
    "thinker": ("分析 思考 判断 論理 観察 設計 整理 計画 戦略 洞察 慎重 冷静", "thoughtful strategist drawing a constellation map with a silver compass"),
    "artist": ("表現 想像 創造 創作 直感 感性 アイデア 発想 独創 自由 夢 芸術", "creative dreamer painting a trail of stars with a brush"),
    "explorer": ("行動 開拓 挑戦 決断 冒険 実行 前進 先駆 探求 探究 導く 情熱", "confident pioneer looking into the distance with a telescope"),
}


def _archetype(content: str) -> str:
    name = re.search(r"^\*\*(.+?)\*\*", content, re.M)
    title = name.group(1) if name else ""
    for key, item in TYPES.items():
        if item.name in title:
            return key
    def score(key):
        return sum(8 * (word in title) + (word in content[:600])
                   for word in _ARCHETYPES[key][0].split())
    return max(_ARCHETYPES, key=score)


_portrait_tasks = set()


async def _save_portrait(reading_id: int, content: str):
    from hashlib import sha256
    variant = sha256(content.encode()).digest()
    accent = ("violet", "pearl pink", "periwinkle", "silver blue")[variant[0] % 4]
    motif = ("crescent", "lily", "butterfly", "prism")[variant[1] % 4]
    description = f"{TYPES[_archetype(content)].prop}, {accent} accents, small {motif} ornament"
    url = await generate_reading_image(nickname="", portrait=description)
    if url:
        async with async_session() as session:
            row = await session.get(Reading, reading_id)
            if row:
                row.image_url = url
                await session.commit()


@router.get("/api/readings/{reading_id}/portrait")
async def get_portrait(reading_id: int, db: AsyncSession = Depends(get_db),
                       user: User = Depends(get_browser_user)):
    row = await db.get(Reading, reading_id)
    if not row or row.user_id != user.id:
        raise HTTPException(status_code=404)
    url = row.image_url or ""
    return JSONResponse({"url": url if "/portrait-" in url else ""}, headers={"Cache-Control": "no-store"})


async def _reading_chunks(system, prompt, key):
    # Keep the stream, saved title, badge, and portrait in sync even if the model renames it.
    prefix = ""
    pending = bool(key)
    async for chunk in stream_message(system, prompt):
        if pending:
            prefix += chunk
            if not re.search(r"(?m)^## 性格の輪郭[^\n]*\n\s*\*\*[^\n]+?\*\*", prefix):
                continue
            chunk = fixed_content(prefix, key)
            pending = False
        yield chunk
    if pending:
        yield fixed_content(prefix, key)


async def _personal_input(profile, theme):
    d = profile.birth_date
    if not (theme or "").strip():
        data = await asyncio.to_thread(report, d, profile.birth_time, profile.birth_place)
        return data["key"], SYSTEM_PROMPT_CHARACTER, instructions(data)
    rokusei, pillar, number = _compute_fortune_data(d.isoformat())
    return None, SYSTEM_PROMPT_PERSONAL, build_personal_user_prompt(
        nickname=profile.nickname, birth_date=d.isoformat(),
        birth_time=profile.birth_time.isoformat() if profile.birth_time else None,
        birth_place=profile.birth_place, gender=profile.gender,
        blood_type=profile.blood_type, theme=theme, zodiac_sign=get_zodiac_sign(d.isoformat()),
        rokusei_result=rokusei, shichusuimei_result=pillar, numerology_result=number,
    )


@router.post("/api/readings/personal/stream")
async def personal_stream(
    body: PersonalReadingRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_browser_user),
) -> StreamingResponse:
    profile = await _get_or_create_profile(
        db,
        user_id=user.id,
        nickname=body.nickname,
        birth_date_str=body.birth_date,
        birth_time_str=body.birth_time,
        birth_place=body.birth_place,
        gender=body.gender,
        blood_type=body.blood_type,
    )

    key, system_prompt, user_prompt = await _personal_input(profile, body.theme)

    reading = Reading(
        user_id=user.id,
        type="personal",
        profile_id=profile.id,
        theme=body.theme or f"{body.nickname}の性格鑑定",
        content="",
        prompt_used=user_prompt,
    )
    db.add(reading)
    await db.commit()
    await db.refresh(reading)
    reading_id = reading.id

    async def event_stream() -> AsyncIterator[str]:
        chunks: list[str] = []
        try:
            async for chunk in _reading_chunks(system_prompt, user_prompt, key):
                chunks.append(chunk)
                yield f"data: {chunk.replace(chr(10), '⏎')}\n\n"
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error("stream_message error: %s", exc)
            yield f"event: error\ndata: APIエラーが発生しました。しばらくしてから再度お試しください。\n\n"
            return

        content = "".join(chunks)

        async with async_session() as save_db:
            r = await save_db.get(Reading, reading_id)
            r.content = content
            if key:
                r.type_badge = TYPES[key].name
            await save_db.commit()

        task = asyncio.create_task(_save_portrait(reading_id, content))
        _portrait_tasks.add(task)
        task.add_done_callback(_portrait_tasks.discard)

        if not key:
            asyncio.create_task(_generate_type_badge(reading_id))
        yield f"event: done\ndata: {reading_id}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# POST /api/readings/compatibility/stream
# ---------------------------------------------------------------------------

@router.post("/api/readings/compatibility/stream")
async def compatibility_stream(
    body: CompatibilityReadingRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_browser_user),
) -> StreamingResponse:

    profile1 = await _get_or_create_profile(
        db,
        user_id=user.id,
        nickname=body.person1_nickname,
        birth_date_str=body.person1_birth_date,
        birth_time_str=body.person1_birth_time,
        birth_place=body.person1_birth_place,
        gender=body.person1_gender,
        blood_type=body.person1_blood_type,
    )
    profile2 = await _get_or_create_profile(
        db,
        user_id=user.id,
        nickname=body.person2_nickname,
        birth_date_str=body.person2_birth_date,
        birth_time_str=body.person2_birth_time,
        birth_place=body.person2_birth_place,
        gender=body.person2_gender,
        blood_type=body.person2_blood_type,
    )

    met_date: date | None = None
    if body.met_date:
        try:
            met_date = date.fromisoformat(body.met_date)
        except ValueError:
            met_date = None

    p1_rokusei, p1_shichusuimei, p1_numerology = _compute_fortune_data(body.person1_birth_date)
    p2_rokusei, p2_shichusuimei, p2_numerology = _compute_fortune_data(body.person2_birth_date)
    p1_zodiac = get_zodiac_sign(body.person1_birth_date)
    p2_zodiac = get_zodiac_sign(body.person2_birth_date)

    user_prompt = build_compatibility_user_prompt(
        person1_nickname=body.person1_nickname,
        person1_birth_date=body.person1_birth_date,
        person1_birth_time=body.person1_birth_time,
        person1_birth_place=body.person1_birth_place,
        person1_gender=body.person1_gender,
        person1_blood_type=body.person1_blood_type,
        person2_nickname=body.person2_nickname,
        person2_birth_date=body.person2_birth_date,
        person2_birth_time=body.person2_birth_time,
        person2_birth_place=body.person2_birth_place,
        person2_gender=body.person2_gender,
        person2_blood_type=body.person2_blood_type,
        relationship_type=body.relationship_type,
        met_date=body.met_date,
        theme=body.theme,
        person1_rokusei=p1_rokusei,
        person1_shichusuimei=p1_shichusuimei,
        person1_numerology=p1_numerology,
        person2_rokusei=p2_rokusei,
        person2_shichusuimei=p2_shichusuimei,
        person2_numerology=p2_numerology,
        person1_zodiac=p1_zodiac,
        person2_zodiac=p2_zodiac,
    )

    reading = Reading(
        user_id=user.id,
        type="compatibility",
        profile_id=profile1.id,
        profile_id_2=profile2.id,
        relationship_type=body.relationship_type,
        met_date=met_date,
        theme=body.theme,
        content="",
        prompt_used=user_prompt,
    )
    db.add(reading)
    await db.commit()
    await db.refresh(reading)
    reading_id = reading.id

    async def _generate_bg_image(rid: int, nick: str):
        try:
            url = await generate_reading_image(nickname=nick)
            if url:
                async with async_session() as save_db:
                    r = await save_db.get(Reading, rid)
                    if r:
                        r.image_url = url
                        await save_db.commit()
        except Exception:
            pass

    bg_task = asyncio.create_task(_generate_bg_image(reading_id, body.person1_nickname))

    async def event_stream() -> AsyncIterator[str]:
        chunks: list[str] = []
        try:
            async for chunk in stream_message(SYSTEM_PROMPT_COMPATIBILITY, user_prompt):
                chunks.append(chunk)
                yield f"data: {chunk.replace(chr(10), '⏎')}\n\n"
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error("stream_message error: %s", exc)
            yield f"event: error\ndata: APIエラーが発生しました。しばらくしてから再度お試しください。\n\n"
            return

        content = "".join(chunks)

        async with async_session() as save_db:
            r = await save_db.get(Reading, reading_id)
            r.content = content
            await save_db.commit()

        try:
            await asyncio.wait_for(asyncio.shield(bg_task), timeout=5.0)
        except (asyncio.TimeoutError, Exception):
            pass

        asyncio.create_task(_generate_type_badge(reading_id))
        yield f"event: done\ndata: {reading_id}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# POST /api/readings/generate/{reading_id} — 決済完了後のリーディング生成
# ---------------------------------------------------------------------------

@router.post("/api/readings/generate/{reading_id}")
async def generate_paid_reading(
    reading_id: int,
    body: dict,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_browser_user),
) -> StreamingResponse:
    reading = await db.get(Reading, reading_id)
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")
    if reading.payment_status != "paid":
        raise HTTPException(status_code=403, detail="Payment required")

    key = None
    if reading.type == "personal" and not body.get("birth_date"):
        raise HTTPException(status_code=422, detail="生年月日を入力してください")
    if reading.type == "personal":
        profile = await _get_or_create_profile(
            db, user_id=user.id,
            nickname=body.get("nickname", ""),
            birth_date_str=body.get("birth_date", "2000-01-01"),
            birth_time_str=body.get("birth_time"),
            birth_place=body.get("birth_place"),
            gender=body.get("gender"),
            blood_type=body.get("blood_type"),
        )
        reading.profile_id = profile.id

        key, system_prompt, user_prompt = await _personal_input(profile, body.get("theme"))
    else:
        profile1 = await _get_or_create_profile(
            db, user_id=user.id,
            nickname=body.get("person1_nickname", ""),
            birth_date_str=body.get("person1_birth_date", "2000-01-01"),
            birth_time_str=body.get("person1_birth_time"),
            birth_place=body.get("person1_birth_place"),
            gender=body.get("person1_gender"),
            blood_type=body.get("person1_blood_type"),
        )
        profile2 = await _get_or_create_profile(
            db, user_id=user.id,
            nickname=body.get("person2_nickname", ""),
            birth_date_str=body.get("person2_birth_date", "2000-01-01"),
            birth_time_str=body.get("person2_birth_time"),
            birth_place=body.get("person2_birth_place"),
            gender=body.get("person2_gender"),
            blood_type=body.get("person2_blood_type"),
        )
        reading.profile_id = profile1.id
        reading.profile_id_2 = profile2.id
        if body.get("met_date"):
            try:
                reading.met_date = date.fromisoformat(body["met_date"])
            except ValueError:
                pass
        await db.commit()

        p1_rok, p1_shi, p1_num = _compute_fortune_data(body.get("person1_birth_date", "2000-01-01"))
        p2_rok, p2_shi, p2_num = _compute_fortune_data(body.get("person2_birth_date", "2000-01-01"))
        user_prompt = build_compatibility_user_prompt(
            person1_nickname=body.get("person1_nickname", ""),
            person1_birth_date=body.get("person1_birth_date", ""),
            person1_birth_time=body.get("person1_birth_time"),
            person1_birth_place=body.get("person1_birth_place"),
            person1_gender=body.get("person1_gender"),
            person1_blood_type=body.get("person1_blood_type"),
            person2_nickname=body.get("person2_nickname", ""),
            person2_birth_date=body.get("person2_birth_date", ""),
            person2_birth_time=body.get("person2_birth_time"),
            person2_birth_place=body.get("person2_birth_place"),
            person2_gender=body.get("person2_gender"),
            person2_blood_type=body.get("person2_blood_type"),
            relationship_type=body.get("relationship_type", ""),
            met_date=body.get("met_date"),
            theme=body.get("theme", ""),
            person1_rokusei=p1_rok, person1_shichusuimei=p1_shi, person1_numerology=p1_num,
            person2_rokusei=p2_rok, person2_shichusuimei=p2_shi, person2_numerology=p2_num,
        )
        system_prompt = SYSTEM_PROMPT_COMPATIBILITY

    reading.prompt_used = user_prompt
    await db.commit()

    async def event_stream() -> AsyncIterator[str]:
        chunks: list[str] = []
        try:
            async for chunk in _reading_chunks(system_prompt, user_prompt, key):
                chunks.append(chunk)
                yield f"data: {chunk.replace(chr(10), '⏎')}\n\n"
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error("stream_message error: %s", exc)
            yield f"event: error\ndata: APIエラーが発生しました。しばらくしてから再度お試しください。\n\n"
            return
        content = "".join(chunks)
        async with async_session() as save_db:
            r = await save_db.get(Reading, reading_id)
            r.content = content
            if key:
                r.type_badge = TYPES[key].name
            await save_db.commit()
        yield f"event: done\ndata: {reading_id}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# GET /reading/{reading_id}
# ---------------------------------------------------------------------------

@router.get("/reading/{reading_id}")
async def reading_result(
    request: Request,
    reading_id: int,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Reading).where(Reading.id == reading_id).options(
            selectinload(Reading.profile),
            selectinload(Reading.profile_2),
        )
    )
    reading = result.scalar_one_or_none()
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")

    cognitive_profile = _parse_cognitive_profile(reading.content or "", reading.type == "compatibility")

    # Parse markdown into sections
    sections = []
    if reading.content:
        parts = re.split(r'^## ', reading.content, flags=re.MULTILINE)
        for part in parts[1:]:
            lines = part.strip().split('\n', 1)
            title = lines[0].strip()
            body = lines[1].strip() if len(lines) > 1 else ""
            body_lines = body.split('\n')
            key_points = []
            kp_line_indices = set()
            catchcopy_found = False
            bullet_count = 0
            for i, line in enumerate(body_lines):
                stripped = line.strip()
                if stripped.startswith('- ') or stripped.startswith('* '):
                    bullet_count += 1
                    if bullet_count <= 5:
                        point = stripped[2:].strip('「」')
                        key_points.append(point)
                        kp_line_indices.add(i)
                elif stripped.startswith('**') and stripped.endswith('**'):
                    if not catchcopy_found:
                        key_points.insert(0, stripped.strip('*').strip('「」'))
                        kp_line_indices.add(i)
                        catchcopy_found = True

            clean_title = re.sub(r'^[①②③④⑤⑥⑦⑧⑨⑩]\s*', '', title)
            clean_title = clean_title.replace('・発信', '').replace('・発信力', '')
            if '最後のメッセージ' in clean_title:
                clean_title = '魂のメッセージ'

            summary_paragraphs = []
            for i, bl in enumerate(body_lines):
                bl_s = bl.strip()
                if not bl_s:
                    if summary_paragraphs and summary_paragraphs[-1] != '':
                        summary_paragraphs.append('')
                    continue
                if i in kp_line_indices:
                    continue
                if re.match(r'^.{1,20}へ$', bl_s):
                    continue
                if bl_s.startswith('---'):
                    continue
                if bl_s.startswith('|'):
                    continue
                summary_paragraphs.append(bl_s)
            while summary_paragraphs and summary_paragraphs[-1] == '':
                summary_paragraphs.pop()

            sections.append({
                "title": clean_title,
                "body": body,
                "detail_body": '\n'.join(summary_paragraphs),
                "key_points": key_points[:5],
            })

    # Section theme config: slug, color, icon SVG
    section_themes = [
        {"slug": "summary",  "color": "#c4b5fd", "bg": "rgba(196,181,253,.12)"},
        {"slug": "personality", "color": "#d4a0ff", "bg": "rgba(212,160,255,.12)"},
        {"slug": "strength", "color": "#a5b4fc", "bg": "rgba(165,180,252,.12)"},
        {"slug": "caution",  "color": "#f9a8d4", "bg": "rgba(249,168,212,.12)"},
        {"slug": "career",   "color": "#34d399", "bg": "rgba(52,211,153,.12)"},
        {"slug": "love",     "color": "#f5c6ff", "bg": "rgba(245,198,255,.12)"},
        {"slug": "yearly",   "color": "#60a5fa", "bg": "rgba(96,165,250,.12)"},
        {"slug": "monthly",  "color": "#c4b5fd", "bg": "rgba(196,181,253,.12)"},
        {"slug": "action",   "color": "#fbbf24", "bg": "rgba(251,191,36,.12)"},
        {"slug": "message",  "color": "#e9d5ff", "bg": "rgba(233,213,255,.15)"},
    ]

    for i, section in enumerate(sections):
        theme = section_themes[i] if i < len(section_themes) else section_themes[0]
        section["theme"] = theme
        # Clean key_points: remove 「」, strip numbers like "5つ" "3つ"
        cleaned = []
        for kp in section.get("key_points", []):
            kp = kp.strip('「」')
            kp = re.sub(r'\s*\d+つ$', '', kp)
            cleaned.append(kp)
        section["key_points"] = cleaned

    # Parse monthly data from 月別 section
    monthly_data = []
    monthly_section_idx = None
    for i, section in enumerate(sections):
        if "月別" in section["title"] or "タイムライン" in section["title"]:
            monthly_section_idx = i
            for line in section["body"].split('\n'):
                m = re.match(r'\|\s*(\d{1,2})月\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|', line)
                if m:
                    monthly_data.append({
                        "num": m.group(1),
                        "keyword": m.group(2).strip().replace('**', ''),
                        "action": m.group(3).strip().replace('**', ''),
                        "note": m.group(4).strip().replace('**', ''),
                    })
            break

    # Remove monthly section from accordion if we have grid data
    if monthly_data and monthly_section_idx is not None:
        sections.pop(monthly_section_idx)

    # Remove yearly theme section if it references wrong year (e.g. 2025)
    sections = [s for s in sections if not ("今年" in s["title"] and "2025" in s["title"])]

    is_compat = reading.type == "compatibility"

    if is_compat:
        compat_themes = [
            {"slug": "overview",  "color": "#d4a0ff", "bg": "rgba(212,160,255,.12)"},
            {"slug": "essence",   "color": "#c4b5fd", "bg": "rgba(196,181,253,.12)"},
            {"slug": "chemistry", "color": "#f5c6ff", "bg": "rgba(245,198,255,.12)"},
            {"slug": "challenge", "color": "#f9a8d4", "bg": "rgba(249,168,212,.12)"},
            {"slug": "love",      "color": "#e9d5ff", "bg": "rgba(233,213,255,.15)"},
            {"slug": "timeline",  "color": "#60a5fa", "bg": "rgba(96,165,250,.12)"},
            {"slug": "action",    "color": "#fbbf24", "bg": "rgba(251,191,36,.12)"},
            {"slug": "message",   "color": "#34d399", "bg": "rgba(52,211,153,.12)"},
        ]
        if monthly_data:
            compat_themes = [t for t in compat_themes if t["slug"] != "timeline"]
        for i, section in enumerate(sections):
            theme = compat_themes[i] if i < len(compat_themes) else compat_themes[0]
            section["theme"] = theme

    natal = None
    if not is_compat and reading.profile and (reading.prompt_used or "").startswith(VERSION + "\n"):
        natal = await asyncio.to_thread(report, reading.profile.birth_date,
                                        reading.profile.birth_time, reading.profile.birth_place)
    return templates.TemplateResponse(
        "reading_result.html", {
            "natal": natal,
            "request": request,
            "reading": reading,
            "sections": sections,
            "is_character": not is_compat and bool(sections) and "性格の輪郭" in sections[0]["title"],
            "archetype": _archetype(reading.content or ""),
            "monthly_data": monthly_data,
            "is_compat": is_compat,
            "cognitive_profile": cognitive_profile,
        }
    )


# ---------------------------------------------------------------------------
# POST /api/readings/{reading_id}/generate-image
# ---------------------------------------------------------------------------

@router.post("/api/readings/{reading_id}/generate-image")
async def generate_image(
    reading_id: int,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Reading).where(Reading.id == reading_id).options(selectinload(Reading.profile))
    )
    reading = result.scalar_one_or_none()
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")

    if reading.image_url:
        return JSONResponse({"image_url": reading.image_url})

    nickname = reading.profile.nickname if reading.profile else "あなた"

    soul_theme = ""
    keywords = []
    if reading.content:
        parts = re.split(r'^## ', reading.content, flags=re.MULTILINE)
        for part in parts[1:]:
            lines = part.strip().split('\n', 1)
            title = lines[0].strip()
            body = lines[1].strip() if len(lines) > 1 else ""
            if not soul_theme:
                for line in body.split('\n'):
                    line = line.strip()
                    if line.startswith('**') and line.endswith('**'):
                        soul_theme = line.strip('*')
                        break
            for line in body.split('\n'):
                line = line.strip()
                if (line.startswith('- ') or line.startswith('* ')) and len(keywords) < 6:
                    kw = line[2:].replace('**', '').strip()
                    if len(kw) <= 12:
                        keywords.append(kw)

    image_url = await generate_reading_image(
        nickname=nickname,
        soul_theme=soul_theme,
        keywords=keywords,
    )

    if image_url:
        reading.image_url = image_url
        await db.commit()

    return JSONResponse({"image_url": image_url})


# ---------------------------------------------------------------------------
# POST /api/readings/{reading_id}/generate-poster
# ---------------------------------------------------------------------------

@router.post("/api/readings/{reading_id}/generate-poster")
async def generate_poster(
    reading_id: int,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Reading).where(Reading.id == reading_id).options(selectinload(Reading.profile))
    )
    reading = result.scalar_one_or_none()
    if reading is None:
        return JSONResponse({"error": "Reading not found"}, status_code=404)

    nickname = reading.profile.nickname if reading.profile else "あなた"

    image_url = await generate_reading_image(nickname=nickname)

    if image_url:
        reading.image_url = image_url
        await db.commit()
        return JSONResponse({"image_url": image_url})
    return JSONResponse({"error": "Generation failed"}, status_code=500)


@router.get("/api/diagnostics/image-config")
async def image_config_check():
    from app.services.image_generator import IMAGES_DIR, _URL_PREFIX
    from app.config import settings as _s
    import os
    return JSONResponse({
        "openai_key_set": bool(_s.openai_api_key),
        "openai_key_prefix": _s.openai_api_key[:8] + "..." if _s.openai_api_key else None,
        "images_dir": str(IMAGES_DIR),
        "images_dir_exists": IMAGES_DIR.exists(),
        "url_prefix": _URL_PREFIX,
        "data_mount_exists": os.path.isdir("/data"),
    })


@router.get("/api/diagnostics/test-dalle")
async def test_dalle():
    import openai
    from app.config import settings as _s
    if not _s.openai_api_key:
        return JSONResponse({"error": "OPENAI_API_KEY not set"})
    try:
        client = openai.AsyncOpenAI(api_key=_s.openai_api_key)
        response = await client.models.list()
        models = [m.id for m in response.data if "dall" in m.id.lower() or "gpt-image" in m.id.lower()]
        return JSONResponse({"status": "ok", "image_models": models})
    except Exception as e:
        return JSONResponse({"error": str(e)})


# ---------------------------------------------------------------------------
# GET /api/readings/{reading_id}/badge
# ---------------------------------------------------------------------------

@router.get("/api/readings/{reading_id}/badge")
async def get_badge(reading_id: int, db: AsyncSession = Depends(get_db)):
    reading = await db.get(Reading, reading_id)
    if reading is None:
        raise HTTPException(status_code=404, detail="Reading not found")
    if not reading.type_badge and reading.content:
        await _generate_type_badge(reading_id)
        await db.refresh(reading)
    return JSONResponse({"type_badge": reading.type_badge or ""})
