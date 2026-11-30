"""Searching the text of the owner's sessions (list_sessions with a query)."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.session_fixtures import (
    append_lines,
    assistant_text,
    claude_home,
    peer_message,
    prompt,
    tool_result,
    tool_use,
    write_transcript,
)
from voice_coding_mcp import session_search as search_module
from voice_coding_mcp.clock import DAY_MS
from voice_coding_mcp.session_search import (
    CLAUDE,
    MESSAGE_OVERHEAD,
    OWNER,
    ConversationText,
    Quote,
    SearchOptions,
    SearchResult,
    build_quote,
    clear_caches,
    fold,
    read_conversation,
    search_sessions,
    search_tool_output,
    search_words,
)
from voice_coding_mcp.sessions import ListSessionsOptions, sessions_at


def sid(n: int) -> str:
    return f"44444444-0000-4000-8000-{n:012x}"


@dataclass(frozen=True)
class Home:
    home: str
    root: str
    alpha: str
    beta: str
    outside: str

    def options(self, **overrides: Any) -> ListSessionsOptions:
        return ListSessionsOptions(claude_home=self.home, project_roots=[self.root], days=7, live={}, **overrides)


@pytest.fixture(autouse=True)
def empty_caches() -> Iterator[None]:
    clear_caches()
    yield
    clear_caches()


@pytest.fixture
def home(real_tmp: Path) -> Home:
    root = os.path.join(real_tmp, "projects")
    alpha = os.path.join(root, "alpha")
    beta = os.path.join(root, "beta")
    outside = os.path.join(real_tmp, "elsewhere")
    for directory in (alpha, beta, outside):
        os.makedirs(directory)
    return Home(claude_home(str(real_tmp)), root, alpha, beta, outside)


async def search(home: Home, query: str, **options: Any) -> SearchResult:
    sessions = options.pop("sessions", None) or home.options()
    return await search_sessions(SearchOptions(sessions=sessions, query=query, **options))


def query_words(query: str) -> list[str]:
    return [word.folded for word in search_words(query)]


def text_cache_bytes() -> int:
    return search_module._text_cache._bytes


def cached_paths() -> list[str]:
    return list(search_module._text_cache._entries)


def ids(result: SearchResult) -> list[str]:
    return [m.session.id for m in result.matches]


# --- what is searched -----------------------------------------------------------------------------


def test_reads_only_owner_prompts_and_claude_text(home: Home) -> None:
    cwd = home.alpha
    path = write_transcript(
        home.home,
        sid(1),
        [
            prompt(cwd, "owner typed this"),
            {**prompt(cwd, "meta line"), "isMeta": True},
            {
                **prompt(cwd, ""),
                "isMeta": True,
                "message": {"role": "user", "content": [{"type": "text", "text": "Base directory for this skill"}]},
            },
            prompt(cwd, "<command-name>/clear</command-name>"),
            {**prompt(cwd, "<local-command-stdout>output</local-command-stdout>"), "turnOrigin": None},
            {**prompt(cwd, "<task-notification>done</task-notification>"), "turnOrigin": "task_notification"},
            {**prompt(cwd, "synthetic"), "turnOrigin": "host_synthetic"},
            peer_message(cwd, "other", "relayed words"),
            {**prompt(cwd, "sidechain prompt"), "isSidechain": True},
            {
                **prompt(cwd, ""),
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "<system-reminder>context</system-reminder>"},
                        {"type": "text", "text": "after the reminder"},
                    ],
                },
            },
            {
                **prompt(cwd, ""),
                "turnOrigin": None,
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "tool output"}],
                },
            },
            assistant_text(cwd, "claude answered"),
            {
                **assistant_text(cwd, ""),
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hidden thoughts"},
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "echo tool call"}},
                    ],
                },
            },
            {
                **assistant_text(cwd, "API Error"),
                "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "x"}]},
            },
            {**assistant_text(cwd, "sidechain reply"), "isSidechain": True},
            {"type": "attachment", "attachment": {"type": "text", "content": "attached words"}, "cwd": cwd},
            {"type": "api-request-blob", "blob": '{"type":"user","message":"blob words"}'},
        ],
    )
    assert read_conversation(path) == [
        (OWNER, "owner typed this"),
        (OWNER, "after the reminder"),
        (CLAUDE, "claude answered"),
    ]


def test_searches_reply_prompts_without_their_marker(home: Home) -> None:
    path = write_transcript(
        home.home,
        sid(1),
        [prompt(home.alpha, "<!-- reply 2 -->\n> Claude's quoted words\n\nMy answer to that")],
    )
    assert read_conversation(path) == [(OWNER, "> Claude's quoted words\n\nMy answer to that")]


def test_reads_prompts_with_a_pasted_image_over_the_parse_limit(home: Home) -> None:
    image = {"type": "image", "source": {"type": "base64", "data": "A" * (2 * 1024 * 1024)}}
    line = {
        **prompt(home.alpha, ""),
        "message": {"role": "user", "content": [image, {"type": "text", "text": "what is on the picture"}]},
    }
    path = write_transcript(home.home, sid(1), [line])
    assert read_conversation(path) == [(OWNER, "what is on the picture")]


def test_folds_case_and_accents() -> None:
    assert fold("Přihlášení ÚČET Straße") == "prihlaseni ucet strasse"
    assert query_words("  Kytary.CZ   přihlášení kytary.cz ") == ["kytary.cz", "prihlaseni"]
    assert query_words("a z ok") == ["ok"], "words shorter than 2 characters are ignored"
    word = search_words('Přihlášení C:\\di"r')
    assert [w.raw for w in word] == ["přihlášení".encode(), b'c:\\\\di\\"r']
    assert [w.plain for w in word] == ["přihlášení".encode(), b'c:\\di"r']


def test_strips_quotes_and_punctuation_from_the_ends_of_words() -> None:
    words = search_words('"billing fix", kytary.cz? (shop@kytary.cz) -x- ...')
    assert [w.text for w in words] == ["billing", "fix", "kytary.cz", "shop@kytary.cz"]
    assert query_words("ok" + chr(0xD800) + " " + chr(0xD800)) == ["ok"], "lone surrogates do not crash"
    assert query_words("ab" + chr(0x202E) + "c") == ["abc"], "format characters are dropped"


async def test_every_word_must_occur_somewhere_in_the_session(home: Home) -> None:
    now = time.time() * 1000
    write_transcript(
        home.home,
        sid(1),
        [
            prompt(home.alpha, "Vyřeš přihlášení"),
            assistant_text(home.alpha, "Hotovo, opravil jsem Účet."),
            {"type": "custom-title", "customTitle": "Gitarový obchod", "sessionId": sid(1)},
        ],
        now - DAY_MS,
    )
    write_transcript(home.home, sid(2), [prompt(home.alpha, "Jen přihlášení")], now - 2 * DAY_MS)
    assert ids(await search(home, "PRIHLASENI")) == [sid(1), sid(2)]
    assert ids(await search(home, "prihlaseni ucet")) == [sid(1)], "words from different messages"
    assert ids(await search(home, "gitarovy ucet")) == [sid(1)], "a title counts"
    assert ids(await search(home, "prihlaseni kubernetes")) == []


# --- which sessions -------------------------------------------------------------------------------


async def test_finds_sessions_of_any_age_with_the_listing_rules(home: Home) -> None:
    now = time.time() * 1000
    write_transcript(home.home, sid(1), [prompt(home.alpha, "needle recent")], now - DAY_MS)
    write_transcript(home.home, sid(2), [prompt(home.beta, "needle old")], now - 200 * DAY_MS)
    write_transcript(home.home, sid(3), [prompt(home.outside, "needle outside")], now - DAY_MS)
    write_transcript(home.home, sid(4), [{**prompt(home.alpha, "needle headless"), "entrypoint": "sdk-cli"}])
    write_transcript(home.home, sid(5), [prompt(home.alpha, "needle task")], now - 3 * DAY_MS)
    write_transcript(home.home, sid(6), [{**prompt(home.alpha, "needle reopened"), "entrypoint": "sdk-cli"}])
    os.utime(os.path.join(home.home, "projects", "-encoded-cwd", f"{sid(6)}.jsonl"), (1, (now - 4 * DAY_MS) / 1000))
    subagents = os.path.join(home.home, "projects", "-encoded-cwd", sid(1), "subagents")
    os.makedirs(subagents)
    append_lines(os.path.join(subagents, f"{sid(7)}.jsonl"), [prompt(home.alpha, "needle in a subagent")])
    options = home.options(exclude_ids={sid(5), sid(6)}, include={sid(6): "Reopened (voice 3)"})
    result = await search(home, "needle", sessions=options)
    assert ids(result) == [sid(1), sid(6), sid(2)]
    assert result.complete
    assert result.searched == 3
    assert result.matches[1].session.name == "Reopened (voice 3)"
    assert ids(await search(home, "needle", sessions=options, project="beta")) == [sid(2)]


async def test_finds_the_sessions_of_remembered_transcripts_whatever_their_age(home: Home) -> None:
    now = time.time() * 1000
    old = write_transcript(home.home, sid(1), [prompt(home.alpha, "old")], now - 100 * DAY_MS)
    outside = write_transcript(home.home, sid(2), [prompt(home.outside, "outside")], now - 100 * DAY_MS)
    excluded = write_transcript(home.home, sid(3), [prompt(home.alpha, "task")], now - 100 * DAY_MS)
    gone = os.path.join(home.home, "projects", "-encoded-cwd", f"{sid(4)}.jsonl")
    found = await sessions_at(home.options(exclude_ids={sid(3)}), [old, outside, excluded, gone])
    assert [s.id for s in found] == [sid(1)]


# --- quotes ---------------------------------------------------------------------------------------


def quote_of(query: str, *items: tuple[str, str]) -> Quote | None:
    return build_quote(ConversationText.of(items), [w.encode() for w in query_words(query)])


def test_quotes_the_message_with_the_most_words_the_earliest_on_ties() -> None:
    messages = ((OWNER, "Kytary only"), (CLAUDE, "Kytary and Freelo"), (OWNER, "Freelo and kytary again"))
    assert quote_of("kytary freelo", *messages) == Quote(CLAUDE, "Kytary and Freelo")
    assert quote_of("kytary", *messages) == Quote(OWNER, "Kytary only")
    assert quote_of("title-only", *messages) is None


def test_a_quote_is_a_clean_window_cut_at_words() -> None:
    words = " ".join(f"word{i}" for i in range(60))
    text = f"{words} Kytary.cz\n\n\u202eflipped\u200b and   then {words}"
    quote = quote_of("KYTARY", (CLAUDE, text))
    assert quote is not None
    assert len(quote.text) <= 120
    assert quote.text.startswith("…word")
    assert quote.text.endswith("…")
    assert "Kytary.cz flipped and then word0" in quote.text
    assert not any(c in quote.text for c in "\n\u202e\u200b")
    assert "  " not in quote.text
    # Whole words only on both sides.
    inner = quote.text.strip("…")
    assert all(part.startswith("word") or part in ("Kytary.cz", "flipped", "and", "then") for part in inner.split())


def test_a_short_message_is_quoted_whole_and_accents_map_back() -> None:
    assert quote_of("prihlaseni", (OWNER, "  Oprav   PŘIHLÁŠENÍ\n")) == Quote(OWNER, "Oprav PŘIHLÁŠENÍ")
    start = quote_of("prihlaseni", (OWNER, "Přihlášení " + "dál " * 60))
    assert start is not None
    assert start.text.startswith("Přihlášení dál")
    assert start.text.endswith("…")
    assert len(start.text) <= 120


def test_a_quote_is_fit_to_be_read_aloud() -> None:
    quote = quote_of("kytary", (CLAUDE, 'Use **`kytary.cz`** as the "shop" and __bold__'))
    assert quote == Quote(CLAUDE, "Use kytary.cz as the 'shop' and bold")


def test_markers_around_the_match_are_dropped_wherever_the_window_starts() -> None:
    for pad in range(195, 205):
        quote = quote_of("kytary", (CLAUDE, "x" * pad + " **Kytary.cz** done"))
        assert quote is not None
        assert "*" not in quote.text, pad
        assert "Kytary.cz done" in quote.text


def test_quotes_from_a_long_message_with_a_small_window() -> None:
    text = "Straße ﬁle " * 50_000 + "the Kytary.cz needle " + "tail " * 1000
    started = time.monotonic()
    quote = quote_of("kytary.cz", (CLAUDE, text))
    assert time.monotonic() - started < 0.2
    assert quote is not None
    assert "the Kytary.cz needle" in quote.text
    assert quote.text.startswith("…")
    assert quote.text.endswith("…")
    assert len(quote.text) <= 120


def test_the_cache_counts_an_overhead_per_message() -> None:
    text = ConversationText.of([(OWNER, "ab"), (CLAUDE, "cd")])
    assert text.cost == len(text.folded) + 2 * (4 + MESSAGE_OVERHEAD)


# --- budget and cache -----------------------------------------------------------------------------


class StepClock:
    """Monotonic seconds that advance by one on every call."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        now = self.t
        self.t += 1
        return now


async def test_stops_at_the_budget_and_says_how_far_it_got(home: Home) -> None:
    now = time.time() * 1000
    for n in range(1, 5):
        write_transcript(home.home, sid(n), [prompt(home.alpha, f"needle {n}")], now - n * DAY_MS)
    # Per transcript: one check before it and one when its text is read (not cached yet).
    result = await search(home, "needle", clock=StepClock(), budget_s=4.5)
    assert ids(result) == [sid(1), sid(2)]
    assert not result.complete
    assert result.searched == 2
    assert result.searched_back_to_ms == pytest.approx(now - 2 * DAY_MS, abs=1)
    full = await search(home, "needle")
    assert full.complete
    assert full.searched_back_to_ms is None
    assert ids(full) == [sid(n) for n in range(1, 5)]


async def test_runs_out_of_time_inside_a_transcript_by_bytes_read(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search_module, "CHECK_EVERY_BYTES", 1000)
    write_transcript(home.home, sid(1), [prompt(home.alpha, f"line {n} " + "x" * 600) for n in range(10)])
    # Before the transcript, at its first line, then about every second line (1000 bytes).
    result = await search(home, "line", clock=StepClock(), budget_s=3.5)
    assert result.matches == []
    assert not result.complete
    assert not result.tool_complete, "the tool output was not searched either"
    assert result.searched_back_to_ms is None
    assert text_cache_bytes() == 0, "a transcript read only in part is not cached"


async def test_the_cache_follows_changed_and_vanished_transcripts(home: Home) -> None:
    now = time.time() * 1000
    path = write_transcript(home.home, sid(1), [prompt(home.alpha, "first apple")], now - DAY_MS)
    other = write_transcript(home.home, sid(2), [prompt(home.alpha, "other pear")], now - 2 * DAY_MS)
    assert ids(await search(home, "apple")) == [sid(1)]
    cached = text_cache_bytes()
    assert cached > 0
    # Same size, new mtime.
    write_transcript(home.home, sid(1), [prompt(home.alpha, "first melon")], now - DAY_MS + 1000)
    assert ids(await search(home, "melon")) == [sid(1)]
    # Same mtime, new size.
    write_transcript(home.home, sid(1), [prompt(home.alpha, "first banana!")], now - DAY_MS + 1000)
    assert ids(await search(home, "banana")) == [sid(1)]
    assert ids(await search(home, "melon")) == []
    os.remove(other)
    assert ids(await search(home, "pear")) == []
    assert text_cache_bytes() < cached + 10
    assert cached_paths() == [path]


async def test_the_cache_keeps_the_newest_transcripts_under_its_cap(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time() * 1000
    paths = [
        write_transcript(home.home, sid(n), [prompt(home.alpha, f"needle {'x' * 100} {n}")], now - n * DAY_MS)
        for n in range(1, 6)
    ]
    first = await search(home, "needle")
    one = text_cache_bytes() // 5
    clear_caches()
    monkeypatch.setattr(search_module, "TEXT_CACHE_MAX_BYTES", one * 3)
    second = await search(home, "needle")
    assert ids(second) == ids(first), "what does not fit is still searched"
    assert sorted(cached_paths()) == sorted(paths[:3])
    assert text_cache_bytes() <= one * 3


# --- tool output ----------------------------------------------------------------------------------


def tool_lines(cwd: str) -> list[dict[str, Any]]:
    return [
        prompt(cwd, "please look"),
        tool_use(cwd, "Bash", {"command": "grep -r Alpha-Word ."}),
        tool_result(cwd, 'found "Beta-Word" and Přihlášení in C:\\dir\nfoo :colon-word'),
        {**tool_result(cwd, "x"), "toolUseResult": {"stdout": "result-word"}},
        {
            **tool_result(cwd, "x"),
            "type": "progress",
            "data": {"message": {"content": [{"type": "tool_result", "content": "progress-word"}]}},
        },
        {
            **tool_use(cwd, "Read", {"file_path": "/tmp/a"}),
            "message": {**tool_use(cwd, "Read", {})["message"], "usage": {"service_tier": "standard"}},
        },
        {**tool_result(cwd, "sidechain-word"), "isSidechain": True},
        {
            **assistant_text(cwd, ""),
            "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "thinking-word"}]},
        },
        {"type": "attachment", "attachment": {"content": "attachment-word"}},
        {"type": "api-request-blob", "message": {"content": [{"type": "text", "text": "blob-word"}]}},
        {"type": "system", "content": "system-word"},
    ]


def found(path: str, query: str) -> list[str]:
    words = search_words(query)
    hits = search_tool_output(path, words)
    return [words[i].folded for i in sorted(hits)]


def test_finds_words_only_in_main_chain_tool_calls_and_results(home: Home) -> None:
    path = write_transcript(home.home, sid(1), tool_lines(home.alpha))
    assert found(path, "alpha-word BETA-WORD") == ["alpha-word", "beta-word"], "ASCII letters ignore case"
    for internal in ["sidechain-word", "thinking-word", "attachment-word", "blob-word", "system-word", "please"]:
        assert found(path, internal) == [], internal
    assert found(path, "Přihlášení") == ["prihlaseni"]
    assert found(path, "prihlaseni") == [], "other letters must match exactly"
    assert found(path, "PŘIHLÁŠENÍ") == [], "non-ASCII letters keep their case"
    assert found(path, "C:\\dir") == ["c:\\dir"], "found through its JSON-escaped form"
    assert found(path, "result-word :colon-word") == ["colon-word"], "toolUseResult is not searched"
    assert found(path, "progress-word") == [], "subagent progress lines are not the session's tool output"
    assert found(path, "dirnfoo") == [], "an escaped newline is not the letter n"
    assert found(path, "nfoo") == []


def test_bookkeeping_and_keys_of_tool_lines_do_not_count(home: Home) -> None:
    path = write_transcript(home.home, sid(1), tool_lines(home.alpha))
    assert found(path, "elsewhere") == [], "the cwd value"
    assert found(path, "toolu_1") == [], "ids"
    assert found(path, "stdout") == [], "a key"
    assert found(path, "standard") == [], "usage bookkeeping"
    assert found(path, "bash") == [], "the tool name"
    assert found(path, "read") == [], "the tool name"
    assert found(path, "grep") == ["grep"], "the input"


def test_tool_lines_over_the_parse_cap_are_skipped(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_transcript(home.home, sid(1), tool_lines(home.alpha))
    monkeypatch.setattr(search_module, "TOOL_PARSE_MAX", 100)
    assert found(path, "grep") == []


def test_words_and_lines_crossing_read_pieces_are_found(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd = home.alpha
    path = write_transcript(home.home, sid(1), [*tool_lines(cwd), tool_result(cwd, "x" * 5000 + " tail-word")])
    for size in (7, 64, 333, 4096):
        monkeypatch.setattr(search_module, "TOOL_CHUNK", size)
        assert found(path, "alpha-word beta-word tail-word blob-word") == ["alpha-word", "beta-word", "tail-word"]


async def test_tool_output_adds_matches_ranked_after_conversation_ones(home: Home) -> None:
    now = time.time() * 1000
    write_transcript(home.home, sid(1), [prompt(home.alpha, "hello"), *tool_lines(home.alpha)[1:3]], now - DAY_MS)
    write_transcript(
        home.home,
        sid(2),
        [
            prompt(home.alpha, "alpha-word here"),
            assistant_text(home.alpha, "and beta-word"),
            {"type": "custom-title", "customTitle": "Alpha-word notes", "sessionId": sid(2)},
        ],
        now - 30 * DAY_MS,
    )
    write_transcript(
        home.home,
        sid(3),
        [prompt(home.alpha, "alpha-word beta-word"), assistant_text(home.alpha, "beta-word")],
        now - 20 * DAY_MS,
    )
    write_transcript(home.home, sid(4), [prompt(home.alpha, "alpha-word beta-word")], now - 10 * DAY_MS)
    result = await search(home, "alpha-word beta-word")
    # sid(3) and the newer sid(4) share a name: the better ranked sid(3) stays.
    assert ids(result) == [sid(2), sid(3), sid(1)], "name words, then messages with a word, then newest"
    assert [(m.conversation_words, m.name_words, m.message_hits, m.tool_words) for m in result.matches] == [
        (2, 1, 2, 0),
        (2, 0, 2, 0),
        (0, 0, 0, 2),
    ]
    assert result.tool_searched == 1
    assert not result.tool_skipped
    assert result.matches[0].quote is not None
    assert result.matches[2].quote is None
    assert ids(await search(home, "alpha-word beta-word", limit=3)) == ids(result), "two names match: no fast path"
    assert [m.quote is not None for m in (await search(home, "alpha-word beta-word", limit=1)).matches] == [
        True,
        False,
    ]
    fast = await search(home, "alpha-word beta-word", limit=2)
    assert ids(fast) == [sid(2), sid(3)]
    assert fast.tool_skipped
    assert fast.tool_searched == 0


async def test_the_budget_also_covers_the_tool_output(home: Home) -> None:
    now = time.time() * 1000
    for n in range(1, 4):
        lines = [prompt(home.alpha, f"session {n}"), *tool_lines(home.alpha)[1:3]]
        write_transcript(home.home, sid(n), lines, now - n * DAY_MS)
    # Conversations: 2 calls per transcript (6), then 2 per tool scan (before it, first piece).
    result = await search(home, "beta-word", clock=StepClock(), budget_s=10.5)
    assert result.complete
    assert ids(result) == [sid(1), sid(2)]
    assert not result.tool_complete
    assert result.tool_searched == 2
    assert result.tool_back_to_ms == pytest.approx(now - 2 * DAY_MS, abs=1)
