import hashlib
import re
from random import Random
from io import BytesIO

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .errors import DomainError
from .fixture import question

MAX_PDF_PAGES = 100
MAX_SOURCE_CHARS = 400_000
NUMBER = r"[0-9零〇一二两三四五六七八九十百]+"
PAGE = re.compile(rf"第?\s*({NUMBER})\s*页")
PAGE_RANGE = re.compile(rf"第?\s*{NUMBER}\s*(?:页\s*)?(?:至|到|[-~～—、,，])\s*第?\s*{NUMBER}\s*页")
CHINESE_DIGITS = "零一二三四五六七八九"
SENTENCE_BREAK = re.compile(r"(?<=[。！？；])|(?<=[.!?;])\s+")
ENGLISH_TERM = re.compile(r"\b[A-Za-z][A-Za-z0-9_+-]{2,23}\b")
DEFINITION = re.compile(r"^([\u4e00-\u9fffA-Za-z0-9_ -]{2,18}?)(?=是|表示|用于|负责|提供|支持)")
CODE_TERM = re.compile(r"\x60([A-Za-z][A-Za-z0-9_().+-]{1,23})\x60")
HAN = re.compile(r"[\u4e00-\u9fff]{2,4}")
STOP_WORDS = {
    "after", "also", "and", "are", "before", "can", "does", "for", "from",
    "has", "have", "into", "only", "the", "their", "then", "these", "this",
    "those", "using", "was", "were", "when", "where", "which", "will", "with",
}


def parse_number(text):
    if text.isascii() and text.isdecimal() and len(text) <= 3:
        return int(text)
    text = text.replace("两", "二").replace("〇", "零")
    if text == "一百":
        return 100
    if len(text) == 1 and text in CHINESE_DIGITS:
        return CHINESE_DIGITS.index(text)
    left, separator, right = text.partition("十")
    if separator and len(left) <= 1 and len(right) <= 1 and (not left or left in CHINESE_DIGITS) and (not right or right in CHINESE_DIGITS):
        return (CHINESE_DIGITS.index(left) if left else 1) * 10 + (CHINESE_DIGITS.index(right) if right else 0)
    return 0


def _text_units(content, markdown):
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DomainError(422, "INVALID_ENCODING", "请将文本保存为 UTF-8 后重新上传") from exc
    if "\0" in text:
        raise DomainError(422, "INVALID_TEXT", "文件含有非文本内容")
    if len(text) > MAX_SOURCE_CHARS:
        raise DomainError(422, "TEXT_TOO_LONG", "资料文本过长，请拆分后上传")
    fence = None
    for line_number, original in enumerate(text.splitlines(), 1):
        line = original.strip()
        if markdown:
            if line.startswith(("\x60\x60\x60", "~~~")):
                marker = line[:3]
                fence = marker if fence is None else (None if fence == marker else fence)
                continue
            if fence or line.startswith(("#", "|", ">", "![", "<")):
                continue
            line = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line)
        yield {"line": line_number}, line


def _pdf_units(content, page_number=None):
    if not content.startswith(b"%PDF-"):
        raise DomainError(422, "INVALID_PDF", "文件内容不是有效 PDF")
    try:
        pdf = PdfReader(BytesIO(content))
        if pdf.is_encrypted:
            raise DomainError(422, "ENCRYPTED_PDF", "请上传未加密的 PDF")
        page_count = len(pdf.pages)
        if page_count > MAX_PDF_PAGES:
            raise DomainError(422, "TOO_MANY_PAGES", "PDF 最多支持 100 页")
        if page_number is not None and not 1 <= page_number <= page_count:
            raise DomainError(422, "QUIZ_PAGE_NOT_FOUND", f"这份 PDF 共有 {page_count} 页，请指定其中一页")
        pages = enumerate(pdf.pages, 1) if page_number is None else [(page_number, pdf.pages[page_number - 1])]
        characters = 0
        has_text = False
        for number, page in pages:
            text = page.extract_text() or ""
            has_text = has_text or bool(text.strip())
            characters += len(text)
            if characters > MAX_SOURCE_CHARS:
                raise DomainError(422, "TEXT_TOO_LONG", "PDF 文本过长，请拆分后上传")
            for line in text.splitlines():
                yield {"page": number}, line
        if not has_text:
            if page_number is not None:
                raise DomainError(422, "NO_QUIZ_PAGE_TEXT", f"第 {page_number} 页没有可提取的文本，请换一页")
            raise DomainError(422, "NO_PDF_TEXT", "PDF 没有可提取的文本，请上传文字版 PDF 或文本")
    except (PyPdfError, ValueError, RecursionError) as exc:
        raise DomainError(422, "INVALID_PDF", "PDF 无法解析，请检查文件后重新上传") from exc


def _blank(excerpt):
    for pattern, group in ((CODE_TERM, 1), (DEFINITION, 1), (ENGLISH_TERM, 0), (HAN, 0)):
        for match in pattern.finditer(excerpt):
            start, end = match.span(group)
            term = excerpt[start:end]
            if term.lower() in STOP_WORDS or term != term.strip():
                continue
            remainder = excerpt[:start] + excerpt[end:]
            if len(remainder.strip()) < 10 or term.casefold() in remainder.casefold():
                continue
            return term, excerpt[:start] + "【空】" + excerpt[end:]
    return None


def document_passages(format_, content, *, page_number=None):
    units = _pdf_units(content, page_number) if format_ == "pdf" else _text_units(content, format_ == "md")
    for position, line in units:
        for sentence in SENTENCE_BREAK.split(" ".join(line.split())):
            excerpt = sentence.strip()
            if excerpt:
                yield position, excerpt


def prepare_questions(document_id, title, format_, content, *, limit=3):
    candidates = []
    seen_terms = set()
    for position, excerpt in document_passages(format_, content):
        if len(candidates) >= 40 or not 16 <= len(excerpt) <= 360:
            continue
        selected = _blank(excerpt)
        if selected is None:
            continue
        term, prompt = selected
        if term.casefold() in seen_terms or "【空】" in excerpt:
            continue
        seen_terms.add(term.casefold())
        candidates.append((term, prompt, {"title": title, **position, "excerpt": excerpt}))
    if len(candidates) < 3:
        raise DomainError(422, "INSUFFICIENT_EVIDENCE", "请上传至少包含三条不同知识点描述的资料")

    questions = []
    for index, (term, prompt, source) in enumerate(candidates[:limit]):
        options = [other[0] for other in candidates[index + 1:] + candidates[:index]][:2]
        options.append(term)
        stem = "根据资料原文，补全这句话：" + prompt
        fingerprint = hashlib.sha256(stem.encode()).hexdigest()
        Random(fingerprint).shuffle(options)
        questions.append(question(
            "doc-" + fingerprint, "single_choice", stem, options, options.index(term) + 1,
            f"原文在空白处使用的是「{term}」。", source, document_id=document_id,
        ))
    return questions
