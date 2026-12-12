"""Shared validation for preset and custom research meeting subjects."""
def meeting_title(data):
    preset=str(data.get('title') or '其他').strip()
    title=str(data.get('custom_title') or '').strip() if preset=='其他' else preset
    title=title or '其他'
    if len(title)>100 or any(ord(c)<32 for c in title):
        raise ValueError('主题须为 1–100 个字符，不能包含换行或控制字符')
    return title
