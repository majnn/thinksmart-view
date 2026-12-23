"""Model-specific fields at the Chat Completions boundary (raw JSON and OpenAI SDK)."""
from __future__ import annotations

import re

# Match a model ID or a version of it, without catching e.g. o10 or gpt-60.
_REASONING_MODEL = re.compile(r'^(gpt-[56]|o[134])(?=$|[-.])')


def model_id(model: str) -> str:
    """Ignore gateway routing prefixes for detection only."""
    return str(model or '').strip().rsplit('/', 1)[-1].lower()


def uses_completion_limit(model: str) -> bool:
    return bool(_REASONING_MODEL.match(model_id(model)))


def prepare_chat(body: dict) -> dict:
    """Keep stored settings and non-OpenAI backends intact. Never mutate caller data."""
    name = model_id(body.get('model'))
    family = _REASONING_MODEL.match(name)
    if not family:
        return body

    # The SDK merges extra_body last. Resolve both spellings before that merge,
    # preserving the user's explicit override without sending two competing limits.
    out = body.copy()
    extra = dict(out.pop('extra_body', None) or {})
    limit = None
    for source in (out, extra):
        limit = source.pop('max_tokens', limit)
        limit = source.pop('max_completion_tokens', limit)
    if limit not in (None, ''):
        out['max_completion_tokens'] = limit

    if family.group(1) == 'gpt-6':
        tools = extra.get('tools', out.get('tools'))
        if tools and (name == 'gpt-6-luna' or name.startswith('gpt-6-luna-')):
            # Luna Chat Completions requires none for function calling, even on a
            # turn where the configured default for ordinary text is low/medium.
            extra.pop('reasoning_effort', None)
            out['reasoning_effort'] = 'none'
        if extra.get('reasoning_effort', out.get('reasoning_effort')) != 'none':
            for field in ('temperature', 'top_p', 'logprobs', 'top_logprobs'):
                out.pop(field, None)
                extra.pop(field, None)
    if extra:
        out['extra_body'] = extra
    return out
