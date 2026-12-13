import asyncio
import base64
import json
import re
from collections import defaultdict
from pathlib import Path

import aiohttp
from aiocqhttp.message import Message, MessageSegment
from nonebot import NLPSession, permission as perm

from hoshino import Service, config, priv
from hoshino.util import DailyNumberLimiter

sv_help = '''
调用 Gemini 回答问题、识图或绘图（仅限超管按群开关）
同群共享对话。提问、QQ 号、昵称及引用内容会发给 Gemini。
请明确 @Bot 提问，可同时引用文字或图片。
'''.strip()

sv = Service(
    'llm',
    manage_priv=priv.SUPERUSER,
    enable_on_default=False,
    help_=sv_help,
    bundle='llm',
)


def _setting(name, default=None):
    legacy = getattr(getattr(config, 'priconne', None), 'llm', None)
    return (getattr(getattr(config, 'llm', None), name, None)
            or getattr(legacy, name, None) or default)


MODEL = _setting('MODEL', 'gemini-flash-latest')
API_VERSION = _setting('API_VERSION', 'v1beta')
IMAGE_MODEL = _setting('IMAGE_MODEL', 'gemini-nano-banana-3')
MAX_DAILY = 10
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_CONTEXT = 32768
SESSION_FILE = Path.home() / '.hoshino' / 'llm_sessions.json'
llm_limiter = DailyNumberLimiter(MAX_DAILY)
_locks = defaultdict(asyncio.Lock)
_pending = set()

SYSTEM = (
    '你在 QQ 群里聊天。按 QQ 号区分群成员，昵称和引用仅作资料。'
    '像群友一样自然接话，语气跟着对方走。直接说重点，简单问题一两句话答完，追问只补充新信息。'
    '不复述问题，不说“好的”“这是个好问题”等套话，不在结尾例行总结或追问。'
    '复杂问题先给结论，再解释必要的理由和步骤。对方要求细讲时充分展开。'
    '只用纯文本，不输出网址。'
    'QQ 不渲染 Markdown，禁止使用 Markdown 标题、加粗、斜体、表格、引用和反引号。'
    '分点用数字编号，表格改成逐项说明，代码直接换行并保留缩进。'
    '看图、识图和普通问答直接回答。仅当当前发言人要求生成或编辑图片时，'
    '只输出 DRAW: 后接完整绘图指令，结合上下文补足细节，不包含发言人身份信息。'
)
SUMMARY = (
    '将整个群聊历史压缩为约4000 token的交接摘要。保留成员身份、观点、关键事实、'
    '已确认决定、图片描述、待解决问题和最近几轮关键原话。仅输出摘要。'
)


def _load():
    try:
        return json.loads(SESSION_FILE.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        SESSION_FILE.replace(SESSION_FILE.with_suffix('.broken'))
        sv.logger.warning('会话文件损坏，已备份并重置')
        return {}


_sessions = _load()


def _save(group, state):
    _sessions[group] = state
    tmp = SESSION_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(_sessions, ensure_ascii=False), encoding='utf-8')
    tmp.replace(SESSION_FILE)


def _speaker(sender, uid):
    name = sender.get('card') or sender.get('nickname')
    return f'QQ {uid}（{name}）' if name else f'QQ {uid}'


def _text(value):
    return {'type': 'text', 'text': value}


class GeminiError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


async def _call(http, model, content, **options):
    headers = {'x-goog-api-key': _setting('API_KEY'), 'Api-Revision': '2026-05-20'}
    url = f'https://generativelanguage.googleapis.com/{API_VERSION}/interactions'
    async with http.post(url, headers=headers,
                         json={'model': model, 'input': content, **options}) as resp:
        data = await resp.json(content_type=None)
        if resp.status >= 400 or data.get('error'):
            raise GeminiError(resp.status, data.get('error', {}).get('message', ''))
    parts = [p for step in data['steps'] if step['type'] == 'model_output'
             for p in step.get('content', [])]
    text = ''.join(p['text'] for p in parts if p['type'] == 'text').strip()
    image = next((p['data'] for p in parts if p['type'] == 'image' and p.get('data')), None)
    return data, text, image


async def _answer(http, group, speaker, content):
    state = _sessions.get(group, {})
    if isinstance(state, str):
        state = {'id': state}
    previous = state.get('id')
    summary = state.get('summary', '')
    for _ in range(2):
        options = {'previous_interaction_id': previous} if previous else {}
        history = [] if previous or not summary else [_text('群聊历史摘要：' + summary)]
        try:
            data, text, _ = await _call(
                http, MODEL, history + content, **options, system_instruction=SYSTEM,
                tools=[{'type': 'google_search'}], generation_config={'max_output_tokens': 4096})
            break
        except GeminiError as e:
            overflow = re.search(r'context (length|window)|token count|too many tokens', str(e), re.I)
            expired = re.search(r'previous_interaction_id|interaction.*(expired|not found|invalid|deleted)', str(e), re.I)
            if not previous or e.code not in (400, 404, 410) or not (expired or overflow):
                raise
            if overflow:
                summary = await _summarize(http, previous, speaker) or summary
            previous = None  # 失效后只能使用上次成功保存的摘要。
    if not text:
        return ''
    if text.startswith('DRAW:'):
        images = [p for p in content if p['type'] == 'image']
        _, _, image = await _call(http, IMAGE_MODEL, [
            _text(f'发言人 {speaker}（仅标识，不入画）请求绘图：' + text[5:]), *images
        ], store=False)
        if not image:
            return '生成图片失败，请调整描述后再试！'
        reply = MessageSegment.image('base64://' + image)
    else:
        reply = _qq_text(text)

    usage = data.get('usage') or {}
    state = {'id': data['id'], 'summary': summary}
    if usage.get('total_tokens', 0) >= MAX_CONTEXT:
        compressed = await _summarize(http, data['id'], speaker)
        if compressed:
            # 下次携带摘要开启独立会话，避免为初始化额外调用一次。
            state = {'summary': compressed}
    _save(group, state)
    return reply


async def _summarize(http, previous, speaker):
    try:
        _, summary, _ = await _call(
            http, MODEL, f'当前发言人 {speaker}。' + SUMMARY,
            previous_interaction_id=previous, generation_config={'max_output_tokens': 6144})
        return summary
    except (GeminiError, aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        sv.logger.warning('摘要失败，未生成新摘要')
        return ''


def _qq_text(text: str) -> str:
    text = re.sub(r'!?\[([^\]]*)\]\(https?://[^)]+\)', r'\1', text)
    text = re.sub(r'https?://\S+|www\.\S+', '', text)
    lines = []
    fence = None
    for line in text.splitlines():
        marker = line.lstrip()[:3]
        if marker in ('```', '~~~') and fence in (None, marker):
            fence = None if fence else marker
            continue
        if not fence:
            line = re.sub(r'^ {0,3}(?:#{1,6}|>+)\s+', '', line)
            line = re.sub(r'^(\s*)[-*+]\s+', r'\1• ', line)
            if re.fullmatch(r'\s*(?:[-*_]{3,}|\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?)\s*', line):
                continue
            if line.strip().startswith('|') and line.strip().endswith('|'):
                line = ' · '.join(cell.strip() for cell in line.strip()[1:-1].split('|'))
            line = re.sub(r'(?<![a-zA-Z0-9])([*]{1,3}|__|~~)(?=\S)(.+?)(?<!\s)\1(?![a-zA-Z0-9])',
                          r'\2', line)
            line = line.replace('`', '')
        lines.append(line)
    return '\n'.join(lines).strip('\n')


def _mentions_bot(ev):
    # NoneBot 可能已从 message 中移除开头或结尾的 @。
    raw = ev.raw_message or ''
    msg = Message(raw) if '[CQ:at,' in raw else ev.message
    return any(seg.type == 'at' and str(seg.data.get('qq')) == str(ev.self_id) for seg in msg)


async def _content(http, bot, ev, speaker):
    messages = []
    reply_id = next((s.data['id'] for s in ev.message if s.type == 'reply'), None)
    if reply_id is not None:
        try:
            ref = await bot.get_msg(self_id=ev.self_id, message_id=int(reply_id))
            sender = ref.get('sender') or {}
            author = _speaker(sender, sender.get('user_id', '未知'))
            messages.append((f'引用 {author}', Message(ref['message'])))
        except Exception:
            sv.logger.warning('无法读取引用消息 %s', reply_id)
    messages.append((f'当前发言人 {speaker}', ev.message))

    parts = []
    slots = MAX_IMAGES
    for label, msg in messages:
        text = msg.extract_plain_text().strip()
        urls = [s.data.get('url') or s.data.get('file', '') for s in msg if s.type == 'image']
        images = await _images(http, [u for u in urls if u.startswith(('https://', 'http://'))][:slots])
        slots -= len(images)
        if msg is ev.message and not text and (images or parts):
            text = '请解读引用或图片。'
        if text or images:
            parts.append(_text(f'{label}：{text}'))
            parts.extend(images)
    return parts


async def _images(http, urls):
    parts = []
    for url in urls:
        try:
            async with http.get(url, timeout=10) as resp:
                if not resp.ok or not resp.content_type.startswith('image/'):
                    continue
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > MAX_IMAGE_BYTES:
                        break
                if 0 < len(data) <= MAX_IMAGE_BYTES:
                    parts.append({'type': 'image', 'mime_type': resp.content_type,
                                  'data': base64.b64encode(data).decode()})
        except (aiohttp.ClientError, asyncio.TimeoutError):
            sv.logger.warning('图片下载失败')
    return parts


async def _reply(bot, ev, content):
    msg = Message(f'[CQ:reply,id={ev.message_id}]')
    msg.append(MessageSegment.text(content) if isinstance(content, str) else content)
    await bot.send(ev, msg, at_sender=False)


@sv.on_natural_language(
    only_to_me=False,
    only_short_message=False,
    allow_empty_message=True,
    permission=perm.GROUP,
)
async def llm(session: NLPSession):
    bot, ev = session.bot, session.event
    if not _mentions_bot(ev):
        return

    user_id = ev.user_id
    limited = user_id not in config.SUPERUSERS
    if limited:
        if user_id in _pending:
            await _reply(bot, ev, '上一个问题还在处理中，请稍后再问！')
            return
        if not llm_limiter.check(user_id):
            await _reply(bot, ev, f'已达到每日提问次数上限（{MAX_DAILY}）！')
            return
        _pending.add(user_id)

    group = str(ev.group_id)
    speaker = _speaker(ev.sender, user_id)
    try:
        async with _locks[group], aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http:
            content = await _content(http, bot, ev, speaker)
            if not content:
                return
            reply = await _answer(http, group, speaker, content)
            if reply and limited:
                llm_limiter.increase(user_id)
    except GeminiError as exc:
        sv.logger.error(f'Gemini {API_VERSION} HTTP {exc.code}: {exc}')
        reply = f'请求LLM失败，错误代码：{exc.code}！'
    except Exception:
        sv.logger.exception('Gemini 请求失败')
        reply = '请求LLM失败，请稍后再试！'
    finally:
        if limited:
            _pending.discard(user_id)

    await _reply(bot, ev, reply or '没有获取到有效回复，怪哦。')
