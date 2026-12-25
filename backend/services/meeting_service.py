"""
会议纪要生成服务

设计原则：
- 模板里的 {{xxx}} 占位符在服务端先替换为真实数据
- LLM 拿到的是已填好的模板 + 转写全文
- LLM 的任务是：保留模板中已填的内容，把空白部分根据转写补充完整
"""
import re
from typing import Optional

from loguru import logger
from sqlalchemy import delete, func, select

from backend.core.config import settings
from backend.models.meeting import MeetingMinutesHistory
from backend.services.llm_service import llm_service
from backend.services.config_service import config_service, DEFAULT_PROMPTS


# 支持的占位符 → 与前端 fields 默认值一致
PLACEHOLDER_KEYS = ["会议时间", "会议主题", "会议议题", "会议地址", "参会人员"]
PLACEHOLDER_RE = re.compile(r"\{\{(" + "|".join(PLACEHOLDER_KEYS) + r")\}\}")

# 仅匹配合法的单花括号变量名（不匹配 JSON 花括号、双花括号）
PROMPT_VAR_RE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")


def render_prompt_template(template: str, variables: dict[str, str]) -> str:
    """安全渲染 Prompt 模板：只替换白名单变量，避免 str.format() 因 JSON 花括号崩溃"""
    if not template:
        return ""

    def _replace(match: re.Match) -> str:
        key = match.group(1)
        if key in variables:
            value = variables[key]
            return "" if value is None else str(value)
        return match.group(0)

    return PROMPT_VAR_RE.sub(_replace, template)


def fill_template_placeholders(template: str, values: dict) -> str:
    """把模板里的 {{key}} 占位符替换为实际值，缺失值用「未填写」"""
    def _replace(m):
        key = m.group(1)
        v = values.get(key, "")
        return v.strip() if v and v.strip() else "未填写"
    return PLACEHOLDER_RE.sub(_replace, template)


async def build_minutes_prompt(
    meeting_time: str,
    meeting_topic: str,
    meeting_agenda: str,
    meeting_address: str,
    speaker_map: str,
    filled_template: str,
    transcript: str,
) -> tuple[str, str]:
    """构造 LLM 调用 prompt（已填好的模板 + 转写全文）

    Returns: (system_message, user_prompt)
    """
    tmpl = await config_service.get_prompt("prompt_meeting_minutes")
    system_message = tmpl["system_prompt"]

    # 已填好的模板作为 user prompt 的核心
    user_prompt = render_prompt_template(
        tmpl["user_prompt"],
        {
            "meeting_time": meeting_time or "未填写",
            "meeting_topic": meeting_topic or "未填写",
            "meeting_agenda": meeting_agenda or "无",
            "meeting_address": meeting_address or "未填写",
            "speaker_map": speaker_map or "无",
            "filled_template": filled_template,
            "transcript": transcript or "无",
        },
    )
    return system_message, user_prompt


async def generate_minutes(
    meeting_time: str,
    meeting_topic: str,
    meeting_agenda: str,
    meeting_address: str,
    participants: str,
    speaker_map: str,
    template: str,
    transcript: str,
    max_tokens: Optional[int] = None,
) -> str:
    """调用 LLM 生成会议纪要（异步）

    关键步骤：
    1. 先把模板里的 {{xxx}} 占位符替换为会议基本信息
    2. 把已填好的模板 + 转写全文作为 prompt 发给 LLM
    3. LLM 只负责把模板中空白处填上转写中提取的内容

    Args:
        meeting_time: 会议时间（用户填写）
        meeting_topic: 会议主题
        meeting_agenda: 会议议题
        meeting_address: 会议地址
        participants: 参会人员展示串（用于填充 {{参会人员}}），如 "张三(CEO)、李四(CTO)"
        speaker_map: 说话人映射（给模型参考），如 "说话人0 -> 张三(CEO)\n说话人1 -> 李四(CTO)"
        template: 模板原文（含 {{xxx}} 占位符）
        transcript: 转写全文
        max_tokens: 最大 token 数；None 表示走系统设置里的 LLM_MAX_TOKENS
    """
    # 1. 服务端预先填好占位符
    filled_template = fill_template_placeholders(
        template,
        {
            "会议时间": meeting_time,
            "会议主题": meeting_topic,
            "会议议题": meeting_agenda,
            "会议地址": meeting_address,
            "参会人员": participants,
        },
    )

    logger.info(
        f"开始生成会议纪要: topic={meeting_topic}, "
        f"模板长度={len(filled_template)}, 转写长度={len(transcript)}"
    )

    # 2. 调用 LLM（是否开启 thinking 由系统设置 LLM_ENABLE_THINKING 决定）
    system_message, user_prompt = await build_minutes_prompt(
        meeting_time=meeting_time,
        meeting_topic=meeting_topic,
        meeting_agenda=meeting_agenda,
        meeting_address=meeting_address,
        speaker_map=speaker_map,
        filled_template=filled_template,
        transcript=transcript,
    )

    content = await llm_service.call(
        prompt=user_prompt,
        system_message=system_message,
        max_tokens=max_tokens,
    )

    logger.info(f"会议纪要生成完成: length={len(content)}")
    return content


# ---------- AI 智能提取会议信息 ----------

EXTRACT_INFO_SYSTEM_PROMPT = (
    "你是一位专业的会议助理。请根据会议转写内容提取结构化会议信息，"
    "严格只返回 JSON 对象，不要输出 Markdown 代码块或额外解释。"
)


def _truncate_transcript(transcript: str, max_len: int = 8000) -> str:
    """超长转写头尾截断：前 6000 + 后 2000，避免超出模型上下文"""
    if len(transcript) <= max_len:
        return transcript
    return transcript[:6000] + transcript[-2000:]


def _normalize_speaker_list(value, count: int) -> list[str]:
    """把 LLM 返回的说话人列表规整为长度等于 speaker_cnt 的字符串列表"""
    if isinstance(value, list):
        items = [
            "" if v is None else str(v).strip()
            for v in value
        ]
    elif isinstance(value, str) and value.strip():
        items = [value.strip()]
    else:
        items = []
    items = items[:count]
    if len(items) < count:
        items.extend([""] * (count - len(items)))
    return items


async def extract_meeting_info(transcript: str, speaker_cnt: int = 0) -> dict:
    """从会议转写中提取预填字段（不落库）"""
    text = _truncate_transcript(transcript or "")
    count = max(0, int(speaker_cnt or 0))
    tmpl = await config_service.get_prompt("prompt_extract_info")
    system_message = (
        tmpl.get("system_prompt")
        if tmpl.get("system_prompt") is not None
        else EXTRACT_INFO_SYSTEM_PROMPT
    )
    prompt = render_prompt_template(
        tmpl.get("user_prompt", ""),
        {"speaker_cnt": str(count), "transcript": text},
    )
    data = await llm_service.call_json(
        prompt=prompt,
        system_message=system_message,
        max_tokens=2000,
        temperature=0.1,
    )
    if not isinstance(data, dict):
        data = {}

    def _as_text(key: str) -> str:
        v = data.get(key)
        return "" if v is None else str(v).strip()

    return {
        "meeting_topic": _as_text("meeting_topic"),
        "meeting_agenda": _as_text("meeting_agenda"),
        "meeting_address": _as_text("meeting_address"),
        "speaker_names": _normalize_speaker_list(data.get("speaker_names"), count),
        "speaker_titles": _normalize_speaker_list(data.get("speaker_titles"), count),
    }


# ---------- 纪要历史版本 ----------

MINUTES_HISTORY_LIMIT = 10


async def snapshot_meeting_minutes(
    db,
    meeting,
    source: str,
    created_by: Optional[str] = None,
    new_content: Optional[str] = None,
):
    """把会议当前纪要快照写入历史表（覆盖前调用）

    规则：
    - 当前纪要为空时不快照
    - 传入 new_content 且与当前内容相同则不重复快照
    - version_no 按会议递增；同一会议仅保留最近 10 个版本
    """
    old_content = meeting.meeting_minutes
    if not old_content:
        return None
    if new_content is not None and old_content == new_content:
        return None

    max_version = (
        await db.execute(
            select(func.max(MeetingMinutesHistory.version_no)).where(
                MeetingMinutesHistory.meeting_id == meeting.id
            )
        )
    ).scalar() or 0
    history = MeetingMinutesHistory(
        meeting_id=meeting.id,
        version_no=int(max_version) + 1,
        template_key=meeting.template_key,
        source=source,
        content=old_content,
        created_by=created_by,
    )
    db.add(history)
    await db.flush()

    stale_ids = (
        await db.execute(
            select(MeetingMinutesHistory.id)
            .where(MeetingMinutesHistory.meeting_id == meeting.id)
            .order_by(
                MeetingMinutesHistory.version_no.desc(),
                MeetingMinutesHistory.id.desc(),
            )
            .offset(MINUTES_HISTORY_LIMIT)
        )
    ).scalars().all()
    if stale_ids:
        await db.execute(
            delete(MeetingMinutesHistory).where(
                MeetingMinutesHistory.id.in_(list(stale_ids))
            )
        )
    return history


async def test_llm_connection(
    api_endpoint: str,
    api_key: str,
    model: str,
    temperature: float = 0.1,
    max_tokens: int = 10000,
    reasoning_effort: str = "",
    enable_thinking: bool = False,
) -> dict:
    """测试 LLM 连接是否可用"""
    import httpx
    import time

    # SSRF 防护：测试接口会由服务端发起请求，必须校验目标 URL
    try:
        from backend.core.url_safety import (
            UnsafeURLError,
            assert_safe_http_url_async,
        )
        await assert_safe_http_url_async(
            api_endpoint, allow_private=settings.ALLOW_INTERNAL_SERVICE_URLS
        )
    except UnsafeURLError as e:
        return {"success": False, "message": f"LLM API URL 不合法: {e}"}

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    reasoning_effort = (reasoning_effort or "").strip()
    # 推理/思考模型会先消耗 token 思考，64 可能全部耗尽导致无回复
    effective_max_tokens = (
        max(max_tokens, 1024) if (reasoning_effort or enable_thinking) else max_tokens
    )

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "你好，请回复'连接成功'四个字。"}],
        "temperature": temperature,
        "max_tokens": effective_max_tokens,
        "stream": False,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    else:
        payload["chat_template_kwargs"] = {
            "enable_thinking": bool(enable_thinking),
            "thinking": bool(enable_thinking),
        }

    start = time.time()
    # 连接测试走同步 HTTP，超时封顶 60s（不能超过 nginx proxy_read_timeout）
    probe_timeout = min(int(settings.LLM_TIMEOUT), 60)
    try:
        async with httpx.AsyncClient(timeout=probe_timeout) as client:
            response = await client.post(api_endpoint, headers=headers, json=payload)
            elapsed_ms = int((time.time() - start) * 1000)
            response.raise_for_status()
            result = response.json()

            if result.get("choices"):
                message = result["choices"][0].get("message", {}) or {}
                content = message.get("content") or ""
                if content:
                    reply_preview = content[:200]
                else:
                    reasoning_content = message.get("reasoning_content") or ""
                    reply_preview = (
                        f"[reasoning_content] {reasoning_content[:200]}"
                        if reasoning_content
                        else ""
                    )
                return {
                    "success": True,
                    "message": "LLM 连接测试成功",
                    "elapsed_ms": elapsed_ms,
                    "reply_preview": reply_preview,
                }
            return {
                "success": False,
                "message": f"LLM 返回无 choices 字段: {result}",
                "elapsed_ms": elapsed_ms,
            }
    except httpx.TimeoutException:
        return {"success": False, "message": f"请求超时（{probe_timeout}s）"}
    except httpx.HTTPStatusError as e:
        return {
            "success": False,
            "message": f"HTTP {e.response.status_code}: {e.response.text[:200]}",
        }
    except Exception as e:
        return {"success": False, "message": f"连接失败: {str(e)}"}


async def test_asr_connection(api_url: str, api_key: str = "") -> dict:
    """测试 ASR 服务连通性（默认调用 /health）"""
    import httpx
    import time

    if not api_url:
        return {"success": False, "message": "ASR API URL 未配置"}

    # SSRF 防护：与 settings 接口保持同一策略（调用方也可能漏校验，这里兜底）
    try:
        from backend.core.config import settings
        from backend.core.url_safety import UnsafeURLError, assert_safe_http_url_async
        await assert_safe_http_url_async(
            api_url, allow_private=settings.ALLOW_INTERNAL_SERVICE_URLS
        )
    except UnsafeURLError as e:
        return {"success": False, "message": f"ASR API URL 不合法: {e}"}

    health_url = api_url.rstrip("/") + "/health"

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    start = time.time()
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(health_url, headers=headers)
            elapsed_ms = int((time.time() - start) * 1000)
            response.raise_for_status()
            data = response.json()
            return {
                "success": True,
                "message": "ASR 服务连通",
                "elapsed_ms": elapsed_ms,
                "health": data,
            }
    except httpx.TimeoutException:
        return {"success": False, "message": "请求超时（15s）"}
    except Exception as e:
        return {"success": False, "message": f"连接失败: {str(e)}"}