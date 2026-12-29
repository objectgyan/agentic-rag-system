"""The shared "ask the helper model for a JSON verdict" call used by the LLM adapters."""

import json
import re
from typing import Any, Dict

from app.llm import get_fast_llm

_FENCE = re.compile(r"\A```(?:json)?\s*(.*?)\s*```\Z", re.DOTALL)


async def ask_json(system: str, user: str, max_tokens: int) -> Dict[str, Any]:
    """The reply must be one JSON object (a code fence around it is tolerated); anything else raises."""
    resp = await get_fast_llm().complete(
        [{"role": "user", "content": user}], system=system, temperature=0.0, max_tokens=max_tokens, effort="low"
    )
    text = resp.text.strip()
    fenced = _FENCE.match(text)
    data = json.loads(fenced.group(1) if fenced else text)
    if not isinstance(data, dict):
        raise ValueError("verdict is not a JSON object")
    return data


def verdicts(data: Dict[str, Any], key: str, count: int) -> list:
    """``{"verdicts": [{"id": 0, key: bool}, ...]}`` with exactly one boolean per id, or raise."""
    found: Dict[int, bool] = {}
    for item in data["verdicts"]:
        i, value = item["id"], item[key]
        if type(i) is not int or type(value) is not bool or i in found:
            raise ValueError("malformed verdict")
        found[i] = value
    if set(found) != set(range(count)):
        raise ValueError("verdicts do not cover every item")
    return [found[i] for i in range(count)]
