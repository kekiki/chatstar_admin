"""Pipe-delimited copy in Flutter's ChatstarLanguageType order."""

from fastapi import HTTPException

# Keep this positional format in sync with Flutter and the API.
LANGUAGE_CODES = ('en', 'id', 'ar', 'th', 'vi', 'hi', 'fil', 'es', 'pt', 'tr', 'zh')
LANGUAGE_ORDER = '英语 en｜印尼语 id｜阿拉伯语 ar｜泰语 th｜越南语 vi｜印地语 hi｜菲律宾语 fil｜西班牙语 es｜葡萄牙语 pt｜土耳其语 tr｜简体中文 zh'
BANNER_TITLE_LIMIT = 120
GIFT_NAME_LIMIT = 100


def normalize_localized_text(value: object, label: str, per_language_limit: int) -> str:
    if not isinstance(value, str):
        raise HTTPException(422, f'{label}不能为空')
    parts = [part.strip() for part in value.split('|', len(LANGUAGE_CODES))]
    if len(parts) not in (1, len(LANGUAGE_CODES)):
        raise HTTPException(422, f'{label}请输入单语言文本，或用 | 按顺序分隔 {len(LANGUAGE_CODES)} 种语言')
    if not any(parts):
        raise HTTPException(422, f'{label}不能为空')
    if any(len(part) > per_language_limit for part in parts):
        raise HTTPException(422, f'{label}每种语言最多 {per_language_limit} 个字符')
    return '|'.join(parts)
