"""Unit tests for bluedirector.voice.agent (SentenceChunker).

Run: uv run python -m unittest discover -s tests -v
"""

import unittest

from bluedirector.voice.agent import SentenceChunker


def words(n):
    return " ".join(f"w{i}" for i in range(1, n + 1))


def collect(deltas):
    c = SentenceChunker()
    out = []
    for d in deltas:
        out.extend(c.feed(d))
    return out + c.flush()


class SentenceChunkerTest(unittest.TestCase):
    def test_first_chunk_flushes_at_sentence_end(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("Hello. Rest"), ["Hello."])
        self.assertEqual(c.flush(), ["Rest"])

    def test_sentence_end_needs_trailing_whitespace(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("Hello."), [])
        self.assertEqual(c.flush(), ["Hello."])

    def test_first_chunk_clause_fallback(self):
        self.assertEqual(
            collect(["Well, this is a test"]), ["Well,", "this is a test"]
        )
        for punct in (";", ":"):
            self.assertEqual(
                collect([f"Well{punct} more"]), [f"Well{punct}", "more"]
            )

    def test_sentence_end_beats_earlier_clause(self):
        self.assertEqual(collect(["Stop, wait. Go"]), ["Stop, wait.", "Go"])

    def test_first_chunk_word_fallback_boundary(self):
        c = SentenceChunker()
        self.assertEqual(c.feed(words(14)), [])
        self.assertEqual(c.flush(), [words(14)])
        self.assertEqual(collect([words(15)]), [words(15)])
        self.assertEqual(collect([words(16)]), [words(15), "w16"])

    def test_first_sentence_end_beats_word_cap(self):
        self.assertEqual(collect([words(20) + ". "]), [words(20) + "."])

    def test_first_chunk_takes_only_first_sentence(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("One. Two. Three. Four."), ["One."])
        self.assertEqual(c.flush(), ["Two. Three. Four."])

    def test_groups_three_sentences(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        self.assertEqual(c.feed("One. Two. Three. Four"), ["One. Two. Three."])
        self.assertEqual(c.flush(), ["Four"])

    def test_multiple_chunks_per_feed(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        self.assertEqual(
            c.feed("One. Two. Three. Four. Five. Six. Seven."),
            ["One. Two. Three.", "Four. Five. Six."],
        )
        self.assertEqual(c.flush(), ["Seven."])

    def test_group_emits_at_word_cap(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        two_sentences = f"{words(25)}. {words(25)}. "
        self.assertEqual(
            c.feed(two_sentences), [f"{words(25)}. {words(25)}."]
        )

    def test_long_single_sentence_emits_whole(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        self.assertEqual(c.feed(words(45) + ". "), [words(45) + "."])

    def test_buffered_tail_over_cap_splits_after_last_end(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        self.assertEqual(c.feed("Yo. " + words(40)), ["Yo.", words(40)])

    def test_no_sentence_end_word_cap(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        self.assertEqual(c.feed(words(39)), [])
        self.assertEqual(c.feed(" w40"), [words(40)])
        self.assertEqual(c.flush(), [])

    def test_deltas_accumulate(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("Hel"), [])
        self.assertEqual(c.feed("lo. "), ["Hello."])
        self.assertEqual(c.feed("Wor"), [])
        self.assertEqual(c.feed("ld."), [])
        self.assertEqual(c.flush(), ["World."])

    def test_empty_and_whitespace_feeds(self):
        c = SentenceChunker()
        self.assertEqual(c.feed(""), [])
        self.assertEqual(c.feed("   "), [])
        self.assertEqual(c.flush(), [])

    def test_flush_returns_remainder_once(self):
        c = SentenceChunker()
        c.feed("tail")
        self.assertEqual(c.flush(), ["tail"])
        self.assertEqual(c.flush(), [])

    def test_flush_does_not_reset_first(self):
        c = SentenceChunker()
        c.feed("Hi. ")
        c.flush()
        self.assertEqual(c.feed("Again. "), [])
        self.assertEqual(c.flush(), ["Again."])

    def test_closing_quote_and_paren_in_boundary(self):
        self.assertEqual(
            collect(['He said "hi." Next']), ['He said "hi."', "Next"]
        )
        self.assertEqual(collect(["Really!) Next"]), ["Really!)", "Next"])

    def test_multi_punct_and_ellipsis(self):
        self.assertEqual(
            collect(["Wait... really?! Yes"]), ["Wait...", "really?! Yes"]
        )
        self.assertEqual(collect(["Hmm… ok"]), ["Hmm…", "ok"])

    def test_newline_is_boundary(self):
        self.assertEqual(collect(["one\ntwo"]), ["one", "two"])
        self.assertEqual(collect(["one\r\ntwo"]), ["one", "two"])

    def test_lone_cr_not_a_boundary(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("one\rtwo"), [])
        self.assertEqual(c.flush(), ["one\rtwo"])

    def test_decimal_not_a_boundary(self):
        self.assertEqual(
            collect(["3.14 is pi. Done. "]), ["3.14 is pi.", "Done."]
        )

    def test_abbreviation_period_does_not_split(self):
        for text in (
            "e.g. this thing",
            "Mr. Smith arrived",
            "U.S. history",
            "J. Smith left",
            "Oct. 31 is Friday",
        ):
            with self.subTest(text=text):
                c = SentenceChunker()
                self.assertEqual(c.feed(text), [])
                self.assertEqual(c.flush(), [text])

    def test_abbreviation_keeps_later_boundaries(self):
        self.assertEqual(
            collect(["Mr. Smith arrived. He left. "]),
            ["Mr. Smith arrived.", "He left."],
        )

    def test_numbered_list_marker_not_a_boundary(self):
        self.assertEqual(
            collect(["1. First item\n2. Second item"]),
            ["1. First item", "2. Second item"],
        )

    def test_leading_newlines_still_flush_first_chunk(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("\n\nHello. "), ["Hello."])
        self.assertEqual(c.flush(), [])


if __name__ == "__main__":
    unittest.main()
