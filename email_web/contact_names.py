"""Local phonetic suggestions, never an automatic identity decision."""
from functools import lru_cache
import re

_HAN_NAME = re.compile(r'^[\u3400-\u4dbf\u4e00-\u9fff]{2,12}$')


@lru_cache(maxsize=2048)
def syllables(name):
    if not isinstance(name, str) or not _HAN_NAME.fullmatch(name): return ()
    from pypinyin import Style, pinyin
    # Per-character readings include surname polyphones. No Cartesian product.
    return tuple(frozenset(values) for values in pinyin(list(name), style=Style.NORMAL, heteronym=True))


def same_pronunciation(first, second):
    a, b = syllables(first), syllables(second)
    return bool(a and len(a) == len(b) and all(x & y for x, y in zip(a, b)))


def chosen_candidate(text, candidates):
    """Recognize a short, trusted follow-up; ambiguous names stay ambiguous."""
    value = text.strip().rstrip('。！!').strip()
    if value.endswith(('吗','么','？','?')) or re.search(r'是不是|是否|哪位|哪个',value):return None
    if len(candidates) == 1 and value in {'是的','是','对','对的','没错','就是他','就是她','就是这个人'}:
        return candidates[0]['id']
    match = re.fullmatch(r'(?:就)?(?:选|选择)?第?([1-9一二三四五六七八九十])(?:个|位)?', value)
    if match:
        raw=match[1];number=int(raw) if raw.isdigit() else '一二三四五六七八九十'.index(raw)+1
        return candidates[number-1]['id'] if number <= len(candidates) else None
    chosen = set()
    for clause in re.split(r'[，,。；;！？!?]', value):
        # In a correction such as “不是陈奥月，是陈奥越”, only the positive
        # clause is eligible. Never treat “不要邀请陈奥越” as approval.
        if re.search(r'不是|不要|不选|别|排除|不邀请|不包括', clause): continue
        for candidate in candidates:
            name, email = candidate['name'], candidate.get('email')
            if name and name in clause: chosen.add(candidate['id'])
            if email and email.casefold() in clause.casefold():
                # An email can distinguish contacts sharing exactly one name.
                matches=[c['id'] for c in candidates if c.get('email') and c['email'].casefold() in clause.casefold()]
                if len(matches)==1:return matches[0]
    return next(iter(chosen)) if len(chosen)==1 else None
