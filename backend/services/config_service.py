"""
配置服务 - 从数据库读取系统配置
"""
from typing import Optional
from sqlalchemy import delete, select
from backend.core.database import AsyncSessionLocal
from backend.core.config import settings as default_settings
from backend.models.system_settings import SystemSettings


# 默认会议纪要生成 Prompt 模板
# 关键设计：模板里的 {{xxx}} 固定信息已在服务端替换好；
# LLM 的任务 = 在保留已填内容的前提下，把模板里的空白处用转写内容填上。
DEFAULT_PROMPTS = {
    "prompt_meeting_minutes": {
        "system_prompt": (
            "你是一位专业的会议总结工作人员。\n\n"
            "【输入说明】\n"
            "用户已经提前把会议的固定信息（时间、主题、议题、地址、参会人员）填进了一个会议纪要模板里。\n"
            "模板的某些位置留有空白（例如 `- `、`1. `、空标题下方等），等待你根据转写内容补充。\n"
            "你的任务：阅读【会议转写全文】，按【已填好的会议纪要模板】的结构，把空白部分填上合适的内容。\n\n"
            "【输出规则】\n"
            "1. 严格保留模板的标题层级、Markdown 语法、段落顺序，不要改变结构\n"
            "2. 模板中已填好的固定信息（时间、主题、议题、地址、参会人员等）必须原样保留，禁止重写或润色\n"
            "3. 仅在空白处（`-` 后面、空列表项、空白段落）填入从转写中提取的事实\n"
            "4. 客观中立，不要编造转写中没有的结论或行动项\n"
            "5. 输出从模板第一行开始，不要加任何额外说明、前缀或 Markdown 代码块标记"
        ),
        "user_prompt": (
            "【已填好的会议纪要模板】（请严格按此结构输出，空白处填入转写中的内容）\n"
            "```markdown\n"
            "{filled_template}\n"
            "```\n\n"
            "【说话人映射】（说话人N → 真实身份，仅供你理解转写时使用）\n"
            "{speaker_map}\n\n"
            "【会议转写全文】\n"
            "{transcript}\n"
        )
    },
    "prompt_extract_info": {
        "system_prompt": (
            "你是一位专业的会议助理。请根据会议转写内容提取结构化会议信息，"
            "严格只返回 JSON 对象，不要输出 Markdown 代码块或额外解释。"
        ),
        "user_prompt": (
            "请从以下会议转写内容中提取会议主题、会议议题、会议地址和参会人员信息。\n"
            "要求：\n"
            "1. 只返回一个 JSON 对象；\n"
            "2. 字段为 meeting_topic、meeting_agenda、meeting_address、"
            "speaker_names、speaker_titles；\n"
            "3. speaker_names 和 speaker_titles 为字符串数组，按发言顺序给出；\n"
            "4. 无法确定的信息返回空字符串或空数组；\n"
            "5. 说话人数量为 {speaker_cnt}（若为 0 则忽略该项限制）。\n\n"
            "会议转写：\n"
            "{transcript}"
        ),
    },
}


# 每套 Prompt 的展示元信息：label / description / 可用占位符
PROMPT_META = {
    "prompt_meeting_minutes": {
        "label": "会议纪要生成",
        "description": "用于根据已填写的会议纪要模板与转写全文生成完整会议纪要。",
        "placeholders": [
            "{meeting_time}",
            "{meeting_topic}",
            "{meeting_agenda}",
            "{meeting_address}",
            "{speaker_map}",
            "{filled_template}",
            "{transcript}",
        ],
    },
    "prompt_extract_info": {
        "label": "AI 信息提取",
        "description": "用于从会议转写中自动提取会议主题、议题、地址和参会人员信息。",
        "placeholders": ["{speaker_cnt}", "{transcript}"],
    },
}


def _build_prompt_item(prompt_key: str, settings_dict: dict) -> dict:
    """根据 system_settings 值构造单套 Prompt 的对外展示项"""
    default = DEFAULT_PROMPTS.get(
        prompt_key, {"system_prompt": "你是一个好助手", "user_prompt": "回答用户问题"}
    )
    meta = PROMPT_META.get(prompt_key, {})
    system_key = f"{prompt_key}_system"
    user_key = f"{prompt_key}_user"
    stored_system = settings_dict.get(system_key)
    stored_user = settings_dict.get(user_key)
    system_prompt = (
        stored_system if stored_system is not None else default["system_prompt"]
    )
    user_prompt = stored_user if stored_user is not None else default["user_prompt"]
    is_custom = (
        stored_system is not None and stored_system != default["system_prompt"]
    ) or (stored_user is not None and stored_user != default["user_prompt"])
    return {
        "key": prompt_key,
        "label": meta.get("label", prompt_key),
        "description": meta.get("description", ""),
        "placeholders": list(meta.get("placeholders", [])),
        "system_prompt": system_prompt or "",
        "user_prompt": user_prompt or "",
        "is_custom": is_custom,
    }


class ConfigService:
    """配置服务，从数据库读取配置，如果数据库没有则使用环境变量默认值"""

    @staticmethod
    async def get_setting(key: str) -> Optional[str]:
        """获取单个配置"""
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(SystemSettings).where(SystemSettings.key == key)
            )
            setting = result.scalar_one_or_none()
            return setting.value if setting else None

    @staticmethod
    async def upsert_setting(
        key: str,
        value: Optional[str],
        description: str = "",
        is_secret: bool = False,
        is_system: bool = False,
    ) -> SystemSettings:
        """创建或更新单个配置"""
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(SystemSettings).where(SystemSettings.key == key)
            )
            setting = result.scalar_one_or_none()
            if setting is None:
                setting = SystemSettings(
                    key=key,
                    value=value,
                    description=description,
                    is_secret=is_secret,
                    is_system=is_system,
                )
                session.add(setting)
            else:
                setting.value = value
                if description:
                    setting.description = description
                if is_secret:
                    setting.is_secret = True
            await session.commit()
            await session.refresh(setting)
            return setting

    @staticmethod
    async def get_llm_config() -> dict:
        """获取LLM配置，优先从数据库读取，没有则用默认值"""
        async with AsyncSessionLocal() as session:
            result = await session.execute(select(SystemSettings))
            settings_dict = {s.key: s.value for s in result.scalars().all()}

        raw_reasoning_effort = settings_dict.get("LLM_REASONING_EFFORT")
        reasoning_effort = (
            raw_reasoning_effort
            if raw_reasoning_effort is not None
            else (default_settings.LLM_REASONING_EFFORT or "")
        ).strip()

        return {
            "api_key": settings_dict.get("LLM_API_KEY") if settings_dict.get("LLM_API_KEY") is not None else default_settings.LLM_API_KEY,
            "model": settings_dict.get("LLM_MODEL") or default_settings.LLM_MODEL,
            "api_endpoint": settings_dict.get("LLM_API_ENDPOINT") or default_settings.LLM_API_ENDPOINT,
            "temperature": float(settings_dict.get("LLM_TEMPERATURE") or default_settings.LLM_TEMPERATURE),
            "max_tokens": int(settings_dict.get("LLM_MAX_TOKENS") or default_settings.LLM_MAX_TOKENS),
            "reasoning_effort": reasoning_effort,
            "enable_thinking": (
                (settings_dict.get("LLM_ENABLE_THINKING") or "false").strip().lower() == "true"
            ),
        }

    @staticmethod
    async def get_asr_config() -> dict:
        """获取ASR配置，优先从数据库读取，没有则用默认值"""
        async with AsyncSessionLocal() as session:
            result = await session.execute(select(SystemSettings))
            settings_dict = {s.key: s.value for s in result.scalars().all()}

        return {
            "api_url": settings_dict.get("ASR_API_URL") if settings_dict.get("ASR_API_URL") is not None else default_settings.ASR_API_URL,
            "api_key": settings_dict.get("ASR_API_KEY") if settings_dict.get("ASR_API_KEY") is not None else default_settings.ASR_API_KEY,
        }

    @staticmethod
    async def get_prompt(prompt_key: str) -> dict:
        """获取Prompt模板，优先从数据库读取，没有则用默认值"""
        default = DEFAULT_PROMPTS.get(
            prompt_key, {"system_prompt": "你是一个好助手", "user_prompt": "回答用户问题"}
        )
        async with AsyncSessionLocal() as session:
            system_key = prompt_key + "_system"
            user_key = prompt_key + "_user"
            result = await session.execute(
                select(SystemSettings).where(SystemSettings.key.in_([system_key, user_key]))
            )
            settings_dict = {s.key: s.value for s in result.scalars().all()}
        system_value = settings_dict.get(system_key)
        user_value = settings_dict.get(user_key)
        return {
            "system_prompt": (
                system_value if system_value is not None else default["system_prompt"]
            ),
            "user_prompt": (
                user_value if user_value is not None else default["user_prompt"]
            ),
        }

    @staticmethod
    async def list_prompts() -> list[dict]:
        """获取所有 Prompt 的当前生效值与是否已自定义标记"""
        keys: list[str] = []
        for prompt_key in PROMPT_META:
            keys.extend([f"{prompt_key}_system", f"{prompt_key}_user"])
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(SystemSettings).where(SystemSettings.key.in_(keys))
            )
            settings_dict = {s.key: s.value for s in result.scalars().all()}
        return [
            _build_prompt_item(prompt_key, settings_dict)
            for prompt_key in PROMPT_META
        ]

    @staticmethod
    async def get_prompt_item(prompt_key: str) -> dict:
        """获取单套 Prompt 的展示项（当前生效值 + is_custom）"""
        async with AsyncSessionLocal() as session:
            keys = [f"{prompt_key}_system", f"{prompt_key}_user"]
            result = await session.execute(
                select(SystemSettings).where(SystemSettings.key.in_(keys))
            )
            settings_dict = {s.key: s.value for s in result.scalars().all()}
        return _build_prompt_item(prompt_key, settings_dict)

    @staticmethod
    async def reset_prompt(prompt_key: str) -> None:
        """删除某套 Prompt 的自定义配置，恢复默认值"""
        keys = [f"{prompt_key}_system", f"{prompt_key}_user"]
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(SystemSettings).where(SystemSettings.key.in_(keys))
            )
            await session.commit()

    @staticmethod
    async def get_all_prompts() -> dict:
        """获取所有Prompt配置"""
        return {
            prompt_key: await ConfigService.get_prompt(prompt_key)
            for prompt_key in DEFAULT_PROMPTS
        }


config_service = ConfigService()