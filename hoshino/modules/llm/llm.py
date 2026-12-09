import re
from typing import List, Optional, Tuple

from aiocqhttp.message import Message, escape
from google import genai
from google.genai import types
from nonebot import NLPSession, permission as perm

from hoshino import Service, aiorequests, config, priv
from hoshino.util import DailyNumberLimiter

sv_help = '''
调用 Gemini 回答问题（仅限超管按群开关）
[@bot 问题] 或 [回复某条消息并 @bot] 或 [直接回复 bot 的消息]
'''.strip()

sv = Service(
    'llm',
    manage_priv=priv.SUPERUSER,
    enable_on_default=False,
    help_=sv_help,
    bundle='llm',
)

MODEL = 'gemini-flash-latest'
MAX_DAILY = 10
MAX_OUTPUT_TOKENS = 4096
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 10 * 1024 * 1024

SYSTEM_INSTRUCTION = (
    '你是 QQ 群里的问答助手，请直接、简洁、准确地回答问题，适合 QQ 纯文本阅读。'
    '严禁输出任何网址、URL、域名或 Markdown 超链接；如需提及信息来源，只写网站或机构名称。'
)

llm_limiter = DailyNumberLimiter(MAX_DAILY)
_client: Optional[genai.Client] = None


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        api_key = (
            getattr(getattr(config, 'llm', None), 'API_KEY', None)
            or getattr(getattr(getattr(config, 'priconne', None), 'llm', None), 'API_KEY', None)
        )
        if not api_key:
            raise RuntimeError('未配置 Gemini API_KEY')
        _client = genai.Client(api_key=api_key)
    return _client


def _strip_urls(text: str) -> str:
    text = re.sub(r'\[([^\]]+)\]\(https?://[^)]+\)', r'\1', text)
    text = re.sub(r'https?://\S+|www\.\S+', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def _extract_text_and_image_urls(msg: Message) -> Tuple[str, List[str]]:
    text = msg.extract_plain_text().strip()
    urls: List[str] = []
    for seg in msg:
        if seg.type != 'image':
            continue
        url = seg.data.get('url')
        if not url and str(seg.data.get('file', '')).startswith('http'):
            url = seg.data['file']
        if url:
            urls.append(url)
    return text, urls


async def _download_images(urls: List[str]) -> List[types.Part]:
    parts: List[types.Part] = []
    for url in urls[:MAX_IMAGES]:
        try:
            resp = await aiorequests.get(url, timeout=10)
            if not resp.ok:
                continue
            data = await resp.content
            if not data or len(data) > MAX_IMAGE_BYTES:
                continue
            ctype = resp.headers.get('Content-Type', '').split(';')[0].strip().lower()
            mime_type = ctype if ctype.startswith('image/') else 'image/jpeg'
            parts.append(types.Part.from_bytes(data=data, mime_type=mime_type))
        except Exception as e:
            sv.logger.warning(f'Download image failed: {e}')
    return parts


@sv.on_natural_language(
    only_to_me=False,
    only_short_message=False,
    allow_empty_message=True,
    permission=perm.GROUP,
)
async def llm(session: NLPSession):
    bot = session.bot
    ev = session.event
    self_id = str(ev.self_id)

    at_bot = bool(re.search(rf'\[CQ:at,[^\]]*qq={self_id}\b', ev.raw_message or '')) or any(
        seg.type == 'at' and str(seg.data.get('qq')) == self_id
        for seg in ev.message
    )
    reply_id = next((seg.data.get('id') for seg in ev.message if seg.type == 'reply'), None)

    if not at_bot and not reply_id:
        return

    replied_msg: Optional[Message] = None
    replied_bot = False
    if reply_id:
        try:
            replied = await bot.get_msg(self_id=ev.self_id, message_id=int(reply_id))
            replied_bot = str((replied.get('sender') or {}).get('user_id', '')) == self_id
            if replied.get('message') is not None:
                replied_msg = Message(replied['message'])
        except Exception as e:
            sv.logger.warning(f'Failed to fetch replied message {reply_id}: {e}')

    if not (at_bot or replied_bot):
        return

    user_text, user_img_urls = _extract_text_and_image_urls(ev.message)
    replied_text, replied_img_urls = (
        _extract_text_and_image_urls(replied_msg) if replied_msg is not None else ('', [])
    )

    if not any([user_text, user_img_urls, replied_text, replied_img_urls]):
        return

    user_id = ev.user_id
    is_su = user_id in config.SUPERUSERS
    if not is_su and not llm_limiter.check(user_id):
        await bot.send(ev, f'已达到每日提问次数上限（{MAX_DAILY}）！', at_sender=True)
        return

    contents: List = []
    if replied_text or replied_img_urls:
        contents.append(f'[引用消息]\n{replied_text}' if replied_text else '[引用消息包含以下图片]')
        contents.extend(await _download_images(replied_img_urls))

    remaining_slots = max(0, MAX_IMAGES - len([p for p in contents if isinstance(p, types.Part)]))
    default_prompt = (
        '请结合引用内容进行说明或解答。'
        if (replied_text or replied_img_urls)
        else '请描述或解答图片中的内容。'
    )
    contents.append(user_text or default_prompt)
    if user_img_urls and remaining_slots > 0:
        contents.extend(await _download_images(user_img_urls[:remaining_slots]))

    try:
        response = await _get_client().aio.models.generate_content(
            model=MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                tools=[types.Tool(google_search=types.GoogleSearch())],
                max_output_tokens=MAX_OUTPUT_TOKENS,
            ),
        )
        reply_text = _strip_urls(response.text or '')
    except Exception as e:
        sv.logger.exception(e)
        await bot.send(ev, '请求大模型失败，请稍后再试。', at_sender=True)
        return

    if not reply_text:
        await bot.send(ev, '没有获取到有效回复。', at_sender=True)
        return

    if not is_su:
        llm_limiter.increase(user_id)
    await bot.send(ev, escape(reply_text))
