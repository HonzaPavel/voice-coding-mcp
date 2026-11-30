"""Searching the owner's Claude Code sessions by content (`list_sessions` with a query).

Two passes over the eligible transcripts of `sessions.Scan`, newest first, inside one time budget:
1. the conversation (titles, the owner's prompts, Claude's text replies), extracted once per
   transcript and cached (folded, case and accent insensitive);
2. for sessions that still miss words, the raw tool calls and results of the main conversation,
   never cached: ASCII-lowercased bytes are searched for each word as JSON writes it, and only a
   line with a hit is parsed and checked exactly.
Matches are ranked, de-duplicated by name and the shown ones get a quote, all in a worker thread.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .auth.text import strip_control_chars
from .projects import compact_name
from .sessions import (
    WHITESPACE_RE,
    Candidate,
    ListSessionsOptions,
    Scan,
    SessionInfo,
    clear_meta_cache,
    owner_prompts,
)
from .text import ELLIPSIS

SEARCH_BUDGET_S = 15.0
"""Target duration of one search (voice mode cuts a tool call at roughly 30 to 40 s)."""
PARSE_MAX = 1024 * 1024
"""Assistant lines longer than this (bytes) are not searched."""
PROMPT_PARSE_MAX = 64 * 1024 * 1024
"""Safety cap for owner prompt lines (a pasted image makes them megabytes long)."""
CHECK_EVERY_BYTES = 8 * 1024 * 1024
"""The deadline is checked at least this often while a transcript is read, and every 1024 lines."""
TOOL_CHUNK = 8 * 1024 * 1024
"""Bytes read at a time when tool output is searched."""
TOOL_PARSE_MAX = 32 * 1024 * 1024
"""Tool lines longer than this (bytes) are not parsed, so a hit in them does not count."""
TEXT_CACHE_MAX_BYTES = 128 * 1024 * 1024
"""Cap on the cached conversation text of all transcripts (see `_ConversationText.cost`)."""
MESSAGE_OVERHEAD = 100
"""Bytes counted per cached message for the Python objects that hold it."""
QUOTE_MAX = 120
"""Characters of a quote, ellipses included."""
WORD_MIN = 2
"""Query words shorter than this (characters) are ignored."""

OWNER = "owner"
CLAUDE = "claude"

_MARKS_RE = re.compile("[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]")
"""Combining marks left by NFKD (accents of Latin, Greek and Cyrillic letters)."""
_EDGE = "\"'`.,;:!?()[]{}<>*_-\u2026\u201c\u201d\u201e\u2018\u2019\u201a\u00ab\u00bb"
"""Stripped from both ends of a query word (quotes, brackets, punctuation)."""
_MARKDOWN_RE = re.compile(r"\*\*|__|`")
_SEP = b"\x00"
"""Separates the folded messages of a conversation (NUL is removed from the texts)."""


def fold(text: str) -> str:
    """Case- and accent-insensitive form for searching: NFKD, combining marks dropped, casefold.
    Only C-level operations; folding is per character, so a string folds to the concatenation of
    its folded characters."""
    return _MARKS_RE.sub("", unicodedata.normalize("NFKD", text)).casefold()


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


@dataclass(frozen=True)
class SearchWord:
    text: str
    """The word as the query said it, trimmed and sanitized (echoed in the answer)."""
    folded: str
    """For the conversation: case and accent folded."""
    raw: bytes
    """Tool output prefilter: the word as JSON writes it (escaped, non-ASCII raw), UTF-8, ASCII lowercased."""
    plain: bytes
    """Tool output check on decoded strings: UTF-8, ASCII lowercased."""


def search_words(query: str) -> list[SearchWord]:
    """The usable words of a query: split on whitespace, control and bidi characters and lone
    surrogates dropped (`strip_control_chars`), quotes and punctuation stripped from both ends (inner dots, hyphens and @ stay),
    words shorter than WORD_MIN characters dropped, duplicates (after folding) dropped."""
    out: dict[str, SearchWord] = {}
    for part in query.split():
        word = strip_control_chars(part).strip(_EDGE)
        folded = fold(word)
        if len(word) < WORD_MIN or len(folded) < WORD_MIN or folded in out:
            continue
        out[folded] = SearchWord(
            word, folded, _utf8(json.dumps(word, ensure_ascii=False)[1:-1]).lower(), _utf8(word).lower()
        )
    return list(out.values())


# --- the conversation -----------------------------------------------------------------------------


class _OutOfTimeError(Exception):
    pass


def _conversation_messages(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """The searchable messages of one parsed transcript line: prompts the owner typed (every block
    `owner_prompts` accepts, replies included) and the `text` blocks of Claude's replies. Everything
    else (tool calls and results, thinking, meta lines, sidechains, synthetic replies) yields nothing."""
    if entry.get("type") == "user":
        return [(OWNER, prompt.text) for prompt in owner_prompts(entry)]
    message = entry.get("message")
    if entry.get("type") != "assistant" or entry.get("isSidechain") is True or not isinstance(message, dict):
        return []
    content = message.get("content")
    if message.get("model") == "<synthetic>" or not isinstance(content, list):
        return []
    texts = [
        b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]
    return [(CLAUDE, text.strip()) for text in texts if text.strip()]


def read_conversation(
    path: str, deadline: float | None = None, clock: Callable[[], float] = time.monotonic
) -> list[tuple[str, str]]:
    """The owner's prompts and Claude's text replies of one transcript, in order. Only lines that
    can hold them are parsed (compact JSON substrings first): owner prompt candidates up to
    PROMPT_PARSE_MAX bytes, assistant lines up to PARSE_MAX. Raises OSError, and _OutOfTimeError
    when `clock()` passes `deadline` (checked every 1024 lines and every CHECK_EVERY_BYTES)."""
    out: list[tuple[str, str]] = []
    read = 0
    next_check = 0
    with open(path, "rb") as handle:
        for count, line in enumerate(handle):
            read += len(line)
            if deadline is not None and (count % 1024 == 0 or read >= next_check):
                if clock() > deadline:
                    raise _OutOfTimeError
                next_check = read + CHECK_EVERY_BYTES
            if b'"type":"user"' in line:
                if b'"tool_use_id"' in line or b'"isMeta":true' in line:
                    continue
                limit = PROMPT_PARSE_MAX
            elif b'"type":"assistant"' in line and b'"type":"text"' in line:
                limit = PARSE_MAX
            else:
                continue
            if len(line) > limit or b'"isSidechain":true' in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out.extend(_conversation_messages(entry))
    return out


@dataclass(frozen=True)
class ConversationText:
    messages: tuple[tuple[str, str], ...]
    """(OWNER or CLAUDE, text without NUL) in transcript order."""
    folded: bytes
    """UTF-8 of the folded messages joined with NUL (`_SEP`); the titles are added per search."""
    cost: int
    """Bytes counted against TEXT_CACHE_MAX_BYTES: the folded text, the messages (2 bytes per
    character, an estimate of Python's string storage) and MESSAGE_OVERHEAD per message."""
    mtime_ns: int = 0
    size: int = 0

    @classmethod
    def of(cls, messages: Sequence[tuple[str, str]], mtime_ns: int = 0, size: int = 0) -> ConversationText:
        clean = tuple((who, text.replace("\x00", "")) for who, text in messages)
        folded = _utf8(fold("\x00".join(text for _, text in clean)))
        cost = len(folded) + sum(len(text) * 2 + MESSAGE_OVERHEAD for _, text in clean)
        return cls(clean, folded, cost, mtime_ns, size)


class _TextCache:
    """Conversation text by transcript path, at most TEXT_CACHE_MAX_BYTES in all, oldest use first.
    Thread safe: searches run in worker threads."""

    def __init__(self) -> None:
        self._entries: dict[str, ConversationText] = {}
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, path: str) -> ConversationText | None:
        """The entry, moved to the end (most recently used)."""
        with self._lock:
            entry = self._entries.pop(path, None)
            if entry is not None:
                self._entries[path] = entry
            return entry

    def discard(self, path: str) -> None:
        with self._lock:
            self._drop(path)

    def _drop(self, path: str) -> None:
        old = self._entries.pop(path, None)
        if old is not None:
            self._bytes -= old.cost

    def put(self, path: str, entry: ConversationText, keep: set[str]) -> None:
        """Caches `entry`, evicting the least recently used entries not in `keep` (the running
        search's newer transcripts, at the end, which the caller keeps under the cap) to make room."""
        with self._lock:
            self._drop(path)
            room = TEXT_CACHE_MAX_BYTES - entry.cost
            victims: list[str] = []
            freed = 0
            for other, old in self._entries.items():
                if self._bytes - freed <= room:
                    break
                if other not in keep:
                    victims.append(other)
                    freed += old.cost
            for other in victims:
                self._drop(other)
            self._entries[path] = entry
            self._bytes += entry.cost

    def keep_only(self, present: set[str]) -> None:
        """Drops the entries of transcripts that are gone."""
        with self._lock:
            for stale in [path for path in self._entries if path not in present]:
                self._drop(stale)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0


_text_cache = _TextCache()


def clear_caches() -> None:
    """Empties the metadata and conversation text caches (for tests and measurements)."""
    clear_meta_cache()
    _text_cache.clear()


def _conversation(candidate: Candidate, deadline: float, clock: Callable[[], float]) -> tuple[ConversationText, bool]:
    """The conversation of a transcript and whether it came from the cache; read again in full
    when its mtime or size changed."""
    cached = _text_cache.get(candidate.path)
    if cached is not None and cached.mtime_ns == candidate.mtime_ns and cached.size == candidate.size:
        return cached, True
    messages = read_conversation(candidate.path, deadline, clock)
    return ConversationText.of(messages, candidate.mtime_ns, candidate.size), False


# --- tool output ----------------------------------------------------------------------------------


def _strings(value: object, out: list[bytes]) -> None:
    """The string values (not keys) nested in `value`, as UTF-8 with ASCII lowercased."""
    if isinstance(value, str):
        out.append(_utf8(value).lower())
    elif isinstance(value, dict):
        for item in value.values():
            _strings(item, out)
    elif isinstance(value, list):
        for item in value:
            _strings(item, out)


def _tool_strings(line: bytes) -> list[bytes]:
    """The searchable tool output of one transcript line: for a main-chain user line its
    `tool_result` content (not `toolUseResult`, which mostly repeats it plus bookkeeping), for a
    main-chain assistant line its `tool_use` inputs; nothing for every other line (progress,
    attachments, api-request blobs, ...) nor for a line over TOOL_PARSE_MAX bytes."""
    if len(line) > TOOL_PARSE_MAX:
        return []
    if line.startswith(b'{"type":"') and not line.startswith((b'{"type":"user"', b'{"type":"assistant"')):
        return []  # internal records are written type first: skip parsing them
    try:
        entry = json.loads(line)
    except ValueError:
        return []
    if not isinstance(entry, dict) or entry.get("isSidechain") is not False:
        return []
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    sources: list[object] = []
    if entry.get("type") == "user":
        sources = [b.get("content") for b in blocks if b.get("type") == "tool_result"]
    elif entry.get("type") == "assistant":
        sources = [b.get("input") for b in blocks if b.get("type") == "tool_use"]
    out: list[bytes] = []
    _strings(sources, out)
    return out


def _find_in_tool_lines(block: bytes, low: bytes, word: SearchWord, parsed: dict[int, list[bytes]]) -> bool:
    """Whether `word` occurs in the tool output of a line of `block` (complete lines; `low` is its
    ASCII-lowercased copy, `parsed` caches the strings of lines already parsed)."""
    pos = low.find(word.raw)
    while pos != -1:
        start = low.rfind(b"\n", 0, pos) + 1
        end = low.find(b"\n", pos)
        end = len(low) if end == -1 else end
        if start not in parsed:
            parsed[start] = _tool_strings(block[start:end])
        if any(word.plain in value for value in parsed[start]):
            return True
        pos = low.find(word.raw, end)
    return False


def search_tool_output(
    path: str, words: Sequence[SearchWord], deadline: float | None = None, clock: Callable[[], float] = time.monotonic
) -> set[int]:
    """Indices of the `words` found in the tool calls and results of a transcript's main
    conversation. Reads TOOL_CHUNK pieces; a partial last line is carried to the next piece, so
    words and line starts never cross a boundary. Raises OSError, and _OutOfTimeError when
    `clock()` passes `deadline` (checked before each piece)."""
    found: set[int] = set()
    parts: list[bytes] = []
    with open(path, "rb") as handle:
        while len(found) < len(words):
            if deadline is not None and clock() > deadline:
                raise _OutOfTimeError
            chunk = handle.read(TOOL_CHUNK)
            newline = chunk.rfind(b"\n")
            if chunk and newline == -1:
                parts.append(chunk)  # one line longer than a piece
                continue
            parts.append(chunk[:newline] if chunk else b"")
            block = b"".join(parts)
            parts = [chunk[newline + 1 :]] if chunk else []
            low = block.lower()
            parsed: dict[int, list[bytes]] = {}
            for index, word in enumerate(words):
                if index not in found and _find_in_tool_lines(block, low, word, parsed):
                    found.add(index)
            if not chunk:
                break
    return found


# --- quotes ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    who: str
    """OWNER or CLAUDE."""
    text: str


def _clean(text: str) -> str:
    """Text fit to be read aloud: markdown emphasis and backticks dropped, `"` as `'`, whitespace
    runs as one space (not trimmed), control and bidi characters dropped (`strip_control_chars`)."""
    text = WHITESPACE_RE.sub(" ", _MARKDOWN_RE.sub("", text).replace('"', "'"))
    return WHITESPACE_RE.sub(" ", strip_control_chars(text))


def _original_index(text: str, folded_chars: int) -> int:
    """Index of the character of `text` whose folded form holds folded character `folded_chars`.
    Folds 4096-character blocks (C level) and only the block with the match per character."""
    done = 0
    for start in range(0, len(text), 4096):
        block = text[start : start + 4096]
        size = len(fold(block))
        if done + size > folded_chars:
            for offset, char in enumerate(block):
                done += len(fold(char))
                if done > folded_chars:
                    return start + offset
        done += size
    return len(text)


def build_quote(conversation: ConversationText, needles: Sequence[bytes], max_len: int = QUOTE_MAX) -> Quote | None:
    """A short excerpt of the message with the most query words (`needles`: folded, UTF-8; the
    earliest message on ties) around its first matching word: about `max_len` characters cut at
    words with an ellipsis, built from a small window of the original text. None when no message
    holds a word."""
    segments = conversation.folded.split(_SEP)
    hits = [sum(1 for n in needles if n in segment) for segment in segments]
    best = max(range(len(hits)), key=lambda i: (hits[i], -i))
    if not hits[best] or best >= len(conversation.messages):
        return None
    segment = segments[best]
    pos = min(segment.find(n) for n in needles if n in segment)
    who, text = conversation.messages[best]
    at = _original_index(text, len(segment[:pos].decode("utf-8", errors="replace")))
    # Clean the window first, then find the match in it (cleaning may remove characters around it).
    window = _clean(text[max(0, at - 200) : at + 400]).strip()
    folded: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(window):
        piece = fold(char)
        folded.append(piece)
        origin.extend([index] * len(piece))
    flat = "".join(folded)
    spots = [flat.find(n.decode("utf-8", errors="replace")) for n in needles]
    spot = origin[min(p for p in spots if p != -1)] if any(p != -1 for p in spots) else 0
    return Quote(who, _window(window, spot, max_len, at > 200, at + 400 < len(text)))


def _window(text: str, at: int, max_len: int, cut_before: bool, cut_after: bool) -> str:
    """About `max_len` characters of `text` around index `at` (a third before it), cut at spaces,
    with an ellipsis on each side where text is left out."""
    start = max(0, min(at - max_len // 3, len(text) - max_len))
    end = min(len(text), start + max_len)
    if start > 0:
        space = text.find(" ", start, at)
        start = space + 1 if space != -1 else start
    if end < len(text):
        space = text.rfind(" ", at, end)
        end = space if space > at else end
    head = ELLIPSIS if start > 0 or cut_before else ""
    tail = ELLIPSIS if end < len(text) or cut_after else ""
    body = text[start:end].strip()
    if len(head) + len(body) + len(tail) > max_len:
        tail = ELLIPSIS
        body = body[: max_len - len(head) - len(tail)].rstrip()
    return head + body + tail


# --- the search -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchMatch:
    session: SessionInfo
    conversation_words: int
    """Query words found in the name, the owner's prompts or Claude's replies."""
    name_words: int
    """Query words found in the session's titles."""
    message_hits: int
    """Conversation messages that contain a query word."""
    tool_words: int
    """Query words found only in tool calls or results."""
    quote: Quote | None = None
    """Set for the first `limit` matches."""


@dataclass(frozen=True)
class SearchResult:
    matches: list[SearchMatch]
    """Matching sessions, one per name (the best ranked), best first."""
    words: list[SearchWord]
    searched: int
    """Transcripts whose conversation was searched."""
    complete: bool
    """False when the budget ran out in the conversation pass (the tool pass then did not run)."""
    searched_back_to_ms: float | None
    """With `complete` False: mtime of the oldest transcript the search got to (None: none)."""
    tool_searched: int
    """Transcripts whose tool output was searched."""
    tool_skipped: bool
    """Tool output was not searched: enough names matched in their conversation."""
    tool_complete: bool
    """False when tool output was not searched for every candidate (budget, in either pass)."""
    tool_back_to_ms: float | None
    """With `tool_complete` False: mtime of the oldest transcript whose tool output was searched."""


@dataclass(frozen=True)
class SearchOptions:
    sessions: ListSessionsOptions
    """`days` is ignored: a search covers every transcript."""
    query: str
    project: str | None = None
    """Only sessions in this project (directory name)."""
    limit: int = 5
    """Matches that get a quote; with at least this many names matching every word in the
    conversation, tool output is not searched."""
    budget_s: float = SEARCH_BUDGET_S
    clock: Callable[[], float] = time.monotonic
    """Monotonic seconds; injectable for tests."""


async def search_sessions(options: SearchOptions) -> SearchResult:
    """Sessions in which every query word occurs, over all transcripts regardless of age, with the
    listing's eligibility rules; best match first. Runs in a worker thread."""
    return await asyncio.to_thread(_search_sync, options)


@dataclass
class _Entry:
    info: SessionInfo
    candidate: Candidate
    text: ConversationText
    in_conversation: list[bool]
    name_words: int
    message_hits: int
    """Conversation messages that contain a query word."""
    tool_words: int = 0

    @property
    def rank(self) -> tuple[int, int, int, float]:
        """Sort key: more words in the conversation, then in the name, then more messages with a
        word, then newest."""
        return (-sum(self.in_conversation), -self.name_words, -self.message_hits, -self.info.last_activity_ms)


def _search_sync(options: SearchOptions) -> SearchResult:
    clock = options.clock
    deadline = clock() + options.budget_s
    words = search_words(options.query)
    needles = [_utf8(w.folded) for w in words]
    scan = Scan.of(options.sessions)
    full: list[_Entry] = []
    partial: list[_Entry] = []
    keep: set[str] = set()
    kept = 0
    searched = 0
    reached: float | None = None
    complete = True
    for candidate in sorted(scan.candidates(), key=lambda c: (-c.mtime_ns, c.path)) if words else []:
        if clock() > deadline:  # also before the metadata read
            complete = False
            break
        info = scan.session_info(candidate)
        if info is not None and (options.project is None or info.project == options.project):
            try:
                text, cached = _conversation(candidate, deadline, clock)
            except _OutOfTimeError:
                complete = False
                break
            except OSError:
                text, cached = None, False
            if text is not None:
                if cached or kept + text.cost <= TEXT_CACHE_MAX_BYTES:  # newest first stay cached
                    if not cached:
                        _text_cache.put(candidate.path, text, keep)
                    keep.add(candidate.path)
                    kept += text.cost
                else:
                    _text_cache.discard(candidate.path)
                searched += 1
                titles = _utf8(fold("\n".join(info.titles)))
                in_name = [n in titles for n in needles]
                in_text = [n in text.folded for n in needles]
                hits = (
                    sum(1 for part in text.folded.split(_SEP) if any(n in part for n in needles)) if any(in_text) else 0
                )
                in_conversation = [a or b for a, b in zip(in_name, in_text, strict=True)]
                entry = _Entry(info, candidate, text, in_conversation, sum(in_name), hits)
                (full if all(in_conversation) else partial).append(entry)
        reached = candidate.mtime_ms
    tool_searched = 0
    tool_reached: float | None = None
    tool_complete = complete
    tool_skipped = complete and bool(partial) and len({compact_name(e.info.name) for e in full}) >= options.limit
    if complete and not tool_skipped:
        for entry in partial:
            missing = [i for i, hit in enumerate(entry.in_conversation) if not hit]
            try:
                if clock() > deadline:
                    raise _OutOfTimeError
                found = search_tool_output(entry.candidate.path, [words[i] for i in missing], deadline, clock)
            except _OutOfTimeError:
                tool_complete = False
                break
            except OSError:
                found = set()
            tool_searched += 1
            tool_reached = entry.candidate.mtime_ms
            if len(found) == len(missing):
                entry.tool_words = len(missing)
                full.append(entry)
    scan.prune()
    _text_cache.keep_only(scan.present)
    matches: list[SearchMatch] = []
    names: set[str] = set()
    for e in sorted(full, key=lambda e: e.rank):  # one per name: the best ranked
        name = compact_name(e.info.name)
        if name in names:
            continue
        names.add(name)
        quote = build_quote(e.text, needles) if len(matches) < options.limit else None
        matches.append(SearchMatch(e.info, sum(e.in_conversation), e.name_words, e.message_hits, e.tool_words, quote))
    return SearchResult(
        matches,
        words,
        searched,
        complete,
        None if complete else reached,
        tool_searched,
        tool_skipped,
        tool_complete,
        None if tool_complete else tool_reached,
    )
