"""仅为普通英文语音回复补充称呼。"""
import re


def spoken_reply(text: str) -> str:
    """仅为英文末句补 sir，中文及已有称呼按原文朗读。"""
    text = text.strip()
    if not text or text.endswith(('?', '？', '…', '...', '”', '」', '』', '"', '’', ':', '：')):
        return text
    if text.startswith(('{','[','<','/', '#')) or re.search(r'https?://|\x60',text):
        return text
    if re.search(r'\bsir[.!。！]*$',text,re.I):
        return text
    stem = text.rstrip('.。!！').rstrip()
    last = re.split(r'[.!?。！？\n]',stem)[-1].strip()
    if not last or re.search(r'(?:吗|呢|么)$',last):
        return text
    if re.search(r'[\u3400-\u9fff]',last):
        return text
    if re.search(r'[A-Za-z]',last):
        return stem.rstrip(',')+', sir.'
    return text
