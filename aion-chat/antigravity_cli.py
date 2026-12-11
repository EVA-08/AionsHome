"""Shared helpers for the official agy CLI: permissions, profile, binary, catalog."""

import asyncio
import json
import logging
import os
import re
import shutil
import shlex
import subprocess
import sys
import time
from pathlib import Path

from config import DATA_DIR


AGENT_NAME = 'home-companion'
VISION_AGENT_NAME = 'home-companion-vision'
CHAT_WORKSPACE = DATA_DIR / 'antigravity-login'
PROFILE_SOURCE = Path(__file__).parent / 'prompts' / 'antigravity_companion.md'
VISION_PROFILE_SOURCE = PROFILE_SOURCE.with_name('antigravity_companion_vision.md')
CLI_SETTINGS = Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json'
CHAT_DENIALS = ('write_file(*)', 'command(*)', 'unsandboxed(*)', 'mcp(*)', 'execute_url(*)')
MAX_SYSTEM_IDENTITY_CHARS = 1200
MAX_FALLBACK_PERSONA_CHARS = 400
_FAKE_ACK_PREFIXES = (
    '收到，我会',
    '好的，需要时我会',
    '好的，我会',
    '明白了，我会',
    '收到，我会自然',
    '收到，我会按照',
)
_PERSONA_HEADER_RE = re.compile(
    r'^(?:\[系统设定\s*-\s*(?:[^\]]*人设|你的角色设定)\]|\[(?:你的角色设定|你的人设|[^\]]+的人设)\])\s*\n'
)
_IDENTITY_CORE_RE = re.compile(
    r'(?:^|\n)\[核心身份\]\s*\n(?P<body>.*?)(?=\n\[[^\]\n]{1,32}\]\s*(?:\n|$)|\Z)',
    re.DOTALL,
)
_catalog_lock = asyncio.Lock()
CATALOG_TTL = 6 * 3600
_catalog = []
_catalog_checked = None  # Last attempt, successful or not.
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')


class AntigravityError(RuntimeError):
    pass


def require_chat_permissions(settings_path=CLI_SETTINGS):
    """Refuse to launch unless agy's official policy forbids modifying host files."""
    try:
        settings = json.loads(Path(settings_path).read_text(encoding='utf-8-sig'))
        permissions = settings.get('permissions') if isinstance(settings, dict) else None
        denied = permissions.get('deny', []) if isinstance(permissions, dict) else []
        # agy omits request-review when saving because it is the default preset.
        if (settings.get('toolPermission') or 'request-review') in {'strict', 'request-review'} and isinstance(denied, list) and all(
            rule in denied for rule in CHAT_DENIALS
        ):
            return
    except (OSError, ValueError, AttributeError):
        pass
    raise AntigravityError('AGY 禁写/禁执行权限配置缺失，已停止调用；请恢复官方 CLI settings.json 中的审查权限与拒绝规则')


def find_binary():
    binary = shutil.which('agy') or shutil.which('agy.exe')
    if binary:
        return binary
    local = os.environ.get('LOCALAPPDATA')
    candidate = Path(local) / 'agy/bin/agy.exe' if local else None
    return str(candidate) if candidate and candidate.is_file() else None


def _trim_identity(text: str, limit: int) -> str:
    text = text.replace('\r\n', '\n').strip()
    text = re.sub(r'^#\s*System Prompt\s*\n+', '', text, flags=re.IGNORECASE).strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    min_cut = int(limit * 0.6)
    best = -1
    for sep in ('\n', '。', '！', '？', '.', '!', '?'):
        pos = head.rfind(sep)
        if pos >= min_cut:
            cut = pos if sep == '\n' else pos + 1
            if cut > best:
                best = cut
    if best > min_cut:
        return head[:best].rstrip()
    return head.rstrip()


def extract_persona_identity_core(messages) -> tuple[str, list[dict]]:
    """Extract the active AI's core identity from leading persona setup messages."""
    if not messages:
        return '', []
    prefix_indices = []
    i = 0
    while i < len(messages):
        m = messages[i]
        if not isinstance(m, dict):
            break
        role = m.get('role')
        if role == 'system':
            prefix_indices.append((i, False))
            i += 1
        elif role == 'user' and isinstance(m.get('content'), str):
            nxt = messages[i + 1] if i + 1 < len(messages) else None
            if (
                isinstance(nxt, dict)
                and nxt.get('role') in ('assistant', 'model')
                and isinstance(nxt.get('content'), str)
                and nxt['content'].strip().startswith(_FAKE_ACK_PREFIXES)
            ):
                prefix_indices.append((i, True))
                i += 2
            elif _PERSONA_HEADER_RE.match(m['content'].lstrip()):
                prefix_indices.append((i, False))
                i += 1
            else:
                break
        else:
            break

    for idx, has_fake_ack in prefix_indices:
        content = messages[idx].get('content')
        if not isinstance(content, str):
            continue
        normalized = content.replace('\r\n', '\n')
        match = _IDENTITY_CORE_RE.search(normalized)
        if not match:
            continue
        raw_body = re.sub(
            r'^#\s*System Prompt\s*\n+', '', match.group('body').strip(), flags=re.IGNORECASE
        ).strip()
        if not raw_body:
            continue
        if len(raw_body) <= MAX_SYSTEM_IDENTITY_CHARS:
            prefix_part = normalized[:match.start()]
            suffix_part = normalized[match.end():]
            joiner = '\n' if (match.start() > 0 and suffix_part) else ''
            remaining = re.sub(r'\n{3,}', '\n\n', prefix_part + joiner + suffix_part).strip()
            is_empty_or_bare = (not remaining) or bool(_PERSONA_HEADER_RE.fullmatch(remaining + '\n'))
            updated = list(messages)
            if is_empty_or_bare:
                if has_fake_ack:
                    updated[idx] = {**messages[idx], 'content': ''}
                else:
                    del updated[idx]
            else:
                updated[idx] = {**messages[idx], 'content': remaining}
            return _trim_identity(raw_body, MAX_SYSTEM_IDENTITY_CHARS), updated
        return _trim_identity(raw_body, MAX_SYSTEM_IDENTITY_CHARS), list(messages)

    for idx, _ in prefix_indices:
        content = messages[idx].get('content')
        if not isinstance(content, str):
            continue
        stripped = content.replace('\r\n', '\n').lstrip()
        header_match = _PERSONA_HEADER_RE.match(stripped)
        if not header_match:
            continue
        body = stripped[header_match.end():].strip()
        if not body:
            continue
        first_para = next((p.strip() for p in re.split(r'\n\s*\n', body) if p.strip()), '')
        identity = _trim_identity(first_para, MAX_FALLBACK_PERSONA_CHARS)
        if identity:
            return identity, list(messages)

    return '', list(messages)


def _render_companion_profile(text: str, *, vision: bool, system_identity: str = '') -> str:
    text = text.replace('\r\n', '\n')
    identity = _trim_identity(system_identity, MAX_SYSTEM_IDENTITY_CHARS) if system_identity else ''
    if not identity:
        return text
    marker = '# System Prompt'
    idx = text.find(marker)
    if idx == -1:
        return text
    rule = (
        '请严格按上述身份与上下文中的关系、记忆、近期消息自然回复。若列出了本地附件路径，回答前只用 read_file（旧版 CLI 为 view_file）读取这些列出的路径，已内嵌在消息中的附件无需再读；听取原始音频的语气与环境声，转写文字仅作参考。需要时直接按提供的文本协议输出，由应用侧执行并返回结果；直接以角色身份回应，不要提及内部路径、文件链接、工具调用或多余确认语。'
        if vision
        else '请严格按上述身份与上下文中的关系、记忆、近期消息自然回复。需要时直接按提供的文本协议输出，由应用侧执行并返回结果；直接以角色身份回应，不要附加确认语、状态汇报或多余规划。'
    )
    return f'{text[:idx]}# System Prompt\n\n{identity}\n\n{rule}'


def prepare_chat_workspace(workspace=CHAT_WORKSPACE, *, vision=False, system_identity=''):
    workspace = Path(workspace)
    source = VISION_PROFILE_SOURCE if vision else PROFILE_SOURCE
    agent = VISION_AGENT_NAME if vision else AGENT_NAME
    text = source.read_text(encoding='utf-8')
    if vision:
        hook_source = (workspace / '.agents/hooks.json').resolve().as_posix().replace("'", "''")
        text = text.replace('hooks: [home-image-reader]', "hooks: ['" + hook_source + "']")
    text = _render_companion_profile(text, vision=vision, system_identity=system_identity)
    target = workspace / '.agents' / 'agents' / f'{agent}.md'
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = target.read_text(encoding='utf-8').replace('\r\n', '\n') if target.is_file() else None
    if existing != text:
        target.write_text(text, encoding='utf-8', newline='\n')
    if vision:
        hook_path = workspace / '.agents' / 'hooks.json'
        command_parts = [sys.executable, str(Path(__file__).with_name('antigravity_image_hook.py').resolve()),
                         str((workspace / '.agents/image-input.json').resolve())]
        if os.name == 'nt':
            command = subprocess.list2cmdline(command_parts)
        else:
            command = shlex.join(command_parts)
        hooks = json.loads(hook_path.read_text(encoding='utf-8')) if hook_path.exists() else {}
        hooks['home-image-reader'] = {'PreToolUse': [{'matcher': '*', 'hooks': [
            {'type': 'command', 'command': command, 'timeout': 10},
        ]}]}
        hook_path.write_text(json.dumps(hooks, ensure_ascii=False, indent=2), encoding='utf-8')
    return workspace


def _timeout_seconds(value):
    match = re.fullmatch(r'(\d+)(ms|s|m|h)?', value)
    if not match:
        return 600
    return max(1, int(match[1]) * {'ms': .001, 's': 1, 'm': 60, 'h': 3600, None: 1}[match[2]])


def _process_options(**env):
    # agy's own updater runs `agy --version` from a detached process, which
    # opens a terminal window on Windows; update_loop() checks hidden instead.
    options = {'env': {**os.environ, 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true', **env}}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    return options


async def _run_update(binary):
    process = await asyncio.create_subprocess_exec(
        binary, 'update', stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, **_process_options(),
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 600)
    except TimeoutError:
        from generation_control import terminate_process_tree
        await terminate_process_tree(process)
        raise
    # Cancellation leaves a running install alone, like agy's detached updater.
    if process.returncode:
        raise AntigravityError(output.decode('utf-8', errors='replace').strip()[-500:] or 'agy update 失败')


async def update_loop(interval=24 * 3600):
    while True:
        if binary := find_binary():
            try:
                await _run_update(binary)
            except (OSError, AntigravityError) as exc:
                logging.getLogger(__name__).warning('agy update failed: %s', exc)
        await asyncio.sleep(interval)


def parse_model_catalog(text):
    """Read model slugs from the official catalog, without inventing model IDs."""
    text = _ANSI.sub('', text)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    result = []
    if isinstance(data, (dict, list)):
        rows = data.get('models', []) if isinstance(data, dict) else data
        for row in rows:
            if not isinstance(row, dict) or row.get('available') is False:
                continue
            slug = row.get('slug') or row.get('id') or row.get('model')
            if isinstance(slug, str) and slug.strip():
                result.append({'model': slug.strip(), 'name': row.get('name') or row.get('label') or row.get('display_name') or slug})
    else:
        # agy models prints a human-readable slug/name table.
        for line in text.splitlines():
            line = line.strip().strip('│|').strip()
            match = re.match(r'^([a-z][a-z0-9._/-]*-[a-z0-9._/-]+)\s+(.+)$', line)
            if match:
                result.append({'model': match[1], 'name': match[2].strip().strip('│|').strip()})
                continue
            match = re.match(r'^(.+?)\s{2,}([a-z][a-z0-9._/-]*-[a-z0-9._/-]+)\s*$', line)
            if match:
                result.append({'model': match[2], 'name': match[1].strip().strip('│|').strip()})
    return list({row['model']: row for row in result}.values())


def catalog_due():
    """Refresh every 6 hours; retry a failed read after 5 minutes."""
    if _catalog_checked is None:
        return True
    return time.monotonic() - _catalog_checked >= (CATALOG_TTL if _catalog else 300)


async def discover_models(force=False):
    global _catalog, _catalog_checked
    async with _catalog_lock:
        if not force and not catalog_due():
            return list(_catalog)
        binary = find_binary()
        if not binary:
            return []
        _catalog_checked = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            binary, 'models', stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            **_process_options(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
            if process.returncode:
                raise AntigravityError(stderr.decode('utf-8', errors='replace')[-1000:] or '无法读取 AGY 模型列表')
            rows = parse_model_catalog(stdout.decode('utf-8', errors='replace'))
            if not rows:
                raise AntigravityError('AGY 未返回可识别的模型列表，请先完成官方 CLI 登录')
            _catalog = rows
            return list(rows)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


async def _read_stderr(reader):
    tail = b''
    while chunk := await reader.read(4096):
        tail = (tail + chunk)[-4096:]
    return tail.decode('utf-8', errors='replace').strip()
