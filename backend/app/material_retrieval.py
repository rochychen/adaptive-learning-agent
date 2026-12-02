import math
import re
import unicodedata
from collections import Counter

from .document_questions import PAGE, PAGE_RANGE, parse_number

PASSAGE_CHARS = 460
PASSAGE_OVERLAP = 40
QUERY_PASSAGES = 6
OVERVIEW_PASSAGES = 12

OVERVIEW = re.compile(
    r"(?:总结|概括|概述|介绍|梳理|解释|讲解)(?:一下)?\s*(?:这份|这个|当前|整份|整篇|这篇)?\s*"
    r"(?:资料|文档|全文|文章|文件|pdf|主要内容)(?:的?(?:主要)?内容)?(?=$|[\s。,.!?！？；;])"
    r"|^(?:请)?(?:概述|概览|摘要)\s*[。.!！]?$"
    r"|\b(?:summarize|summarise|overview of)\s+(?:this|the)\s+(?:document|file|material|pdf)\b"
)
FOLLOW_UP = re.compile(r"^(?:那(?:么)?\s*)?(?:它|这个|这一点|前者|后者|上述|上面|继续|接着)|^(?:what about|and (?:its|it))\b")
ALL_TOPICS = re.compile(r"^(?:全部|都要|都讲|都讲讲|全部都讲|全部讲一下|全部内容|所有考点|所有内容)(?:吧|呢)?[。.!！?？]*$")
WHOLE_SCOPE = r"全文|整份(?:资料|文档|文件|\s*pdf)|整个(?:资料|文档|文件|\s*pdf)|所有页|全部页|全篇"
WHOLE_DOCUMENT = re.compile(WHOLE_SCOPE)
WHOLE_ONLY = re.compile(rf"^(?:请|就)?(?:{WHOLE_SCOPE})(?:吧|呢)?[。.!！?？]*$")
PAGE_ONLY = re.compile(
    rf"^(?:(?:只|就|那|先|是|看|讲一下|讲讲|讲|说|解释|总结|选|用|根据)\s*){{0,3}}{PAGE.pattern}"
    r"\s*[,，]?\s*(?:(?:的|吧|呢|内容|部分|就行|可以|都讲讲|讲讲|全部|都讲)\s*){0,4}[。.!！?？]*$"
)
QUERY_FILLER = re.compile(
    r"请根据|这份资料|当前资料|这份文档|当前文档|资料里|文档里|资料中|文档中|文中|请问|告诉我|"
    r"是什么|是什么意思|是多少|有哪些|有什么|怎么办|怎么|如何|为什么|什么时候|在哪里|"
    r"在哪一页|在哪页|第几页|讲一下|解释一下|介绍一下|总结一下|请|吗|呢|吧"
)
WORD = re.compile(r"[a-z0-9]+(?:[_.+-][a-z0-9]+)*|[\u3400-\u9fff]+")
ENGLISH_FILLER = frozenset("a an and are as can could do does for from how in is it its me of on or please the this to was what when where which who why would you".split())
HAN_FILLER = frozenset("的了是在和把与呢吗吧那它这我你有个就也")


def build_passages(units):
    passages = []
    for position, excerpt in units:
        for start in range(0, max(1, len(excerpt) - PASSAGE_OVERLAP), PASSAGE_CHARS - PASSAGE_OVERLAP):
            text = excerpt[start:start + PASSAGE_CHARS].strip()
            if not text:
                continue
            last = passages[-1] if passages else None
            if last and all(last.get(key) == value for key, value in position.items()):
                joined = last["excerpt"] + " " + text
                if len(joined) <= PASSAGE_CHARS:
                    last["excerpt"] = joined
                    continue
            passages.append({**position, "excerpt": text})
    return passages


def _terms(text, *, query=False):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    if query:
        normalized = QUERY_FILLER.sub(" ", normalized)
    for word in WORD.findall(normalized):
        if word.isascii():
            if word not in ENGLISH_FILLER:
                yield word
        else:
            if not query or len(word) == 1:
                yield from (char for char in word if char not in HAN_FILLER)
            yield from (word[index:index + 2] for index in range(len(word) - 1))


def _overview(passages):
    distinct = {}
    for passage in passages:
        distinct.setdefault(passage["excerpt"], passage)
    passages = list(distinct.values())
    if len(passages) <= OVERVIEW_PASSAGES:
        return passages
    # Sample each part of the material, including the start and end.
    last = len(passages) - 1
    return [passages[index * last // (OVERVIEW_PASSAGES - 1)] for index in range(OVERVIEW_PASSAGES)]


def _mentioned_page(text):
    pages = {parse_number(number) for number in PAGE.findall(text)}
    return next(iter(pages)) if len(pages) == 1 and not PAGE_RANGE.search(text) else None


def follow_up_page(previous_questions):
    for previous in previous_questions:
        normalized = unicodedata.normalize("NFKC", previous).strip().casefold()
        if WHOLE_DOCUMENT.search(normalized):
            break
        page = _mentioned_page(normalized)
        if page is not None:
            return page
        if not (ALL_TOPICS.fullmatch(normalized) or FOLLOW_UP.search(normalized)):
            break
    return None


def chat_page(message, previous_questions):
    normalized = unicodedata.normalize("NFKC", message).strip().casefold()
    if WHOLE_DOCUMENT.search(normalized):
        return None
    page = _mentioned_page(normalized)
    if page is not None or PAGE.search(normalized):
        return page
    if ALL_TOPICS.fullmatch(normalized) or FOLLOW_UP.search(normalized):
        return follow_up_page(previous_questions)
    return None


def select_passages(passages, message, previous_questions=(), *, page=None):
    normalized = unicodedata.normalize("NFKC", message).strip().casefold()
    all_topics = bool(ALL_TOPICS.fullmatch(normalized))
    if page is not None:
        passages = [passage for passage in passages if passage.get("page") == page]
    if OVERVIEW.search(normalized) or WHOLE_ONLY.fullmatch(normalized) or PAGE_ONLY.fullmatch(normalized) or (all_topics and page is not None):
        return _overview(passages)

    current = set() if all_topics else set(_terms(PAGE.sub(" ", normalized), query=True))
    prior = set()
    if previous_questions and (all_topics or FOLLOW_UP.search(normalized)):
        prior = set(_terms(PAGE.sub(" ", previous_questions[0]), query=True))
    wanted = current | prior
    if not wanted:
        return _overview(passages) if all_topics else []

    matches = [wanted.intersection(_terms(passage["excerpt"])) for passage in passages]
    frequency = Counter(term for found in matches for term in found)
    # Rare technical terms carry more weight than common words.
    weights = {term: math.log1p(len(passages) / count) for term, count in frequency.items()}
    candidates = [
        (math.fsum(weights[term] for term in found & current) * 2 + math.fsum(weights[term] for term in found & prior), index)
        for index, found in enumerate(matches)
        if found
    ]
    ranked = sorted(candidates, key=lambda candidate: (-candidate[0], candidate[1]))
    selected = []
    seen = set()
    for _, index in ranked:
        passage = passages[index]
        if passage["excerpt"] in seen:
            continue
        seen.add(passage["excerpt"])
        selected.append(passage)
        if len(selected) == QUERY_PASSAGES:
            break
    return _overview(passages) if all_topics and not selected else selected
