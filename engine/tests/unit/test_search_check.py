"""The summary check (Phase 4 Task 3, Architecture 6.6, plan addition 6): a summary is shown only
when every number, link, e-mail address and quoted phrase in it is in a quote it cites. Every text
here is made up (FR-21.10)."""

import pytest

from clear.search.check import summary_problem

QUOTE = "Lasku 1 234,50 € maksetaan 3.1.2027 klo 14:30. Katso https://example.invalid/lasku."


def test_a_summary_built_from_the_quotes_may_be_shown() -> None:
    text = "The bill of 1 234,50 € is paid on 3.1.2027 at 14:30; see https://example.invalid/lasku."
    assert summary_problem(text, [QUOTE]) is None


def test_summary_withheld_for_an_invented_number() -> None:
    assert summary_problem("The bill is 4 999 euros.", [QUOTE]) is not None
    assert summary_problem("It is paid on 4.1.2027.", [QUOTE]) is not None
    assert summary_problem("A part of it, 234, is paid.", [QUOTE]) is not None


def test_numbers_match_with_spaces_and_thin_spaces_removed() -> None:
    assert summary_problem("The bill is 1 234,50 €.", [QUOTE]) is None
    assert summary_problem("The bill is 1 234,50 €.", [QUOTE]) is None
    assert summary_problem("The bill is 1234,50 €.", [QUOTE]) is None


def test_digits_of_another_script_count_as_the_same_number() -> None:
    urdu = "رقم ۱۵۰۰ روپے ہے۔"
    assert summary_problem("The amount is 1500 rupees.", [urdu]) is None
    assert summary_problem("The amount is 1600 rupees.", [urdu]) is not None


def test_summary_withheld_for_a_link_not_in_the_quotes() -> None:
    assert summary_problem("See https://evil.example.invalid/pay now.", [QUOTE]) is not None
    assert summary_problem("See www.evil.example.invalid for more.", [QUOTE]) is not None
    assert summary_problem("Write to helper@evil.example.invalid today.", [QUOTE]) is not None
    assert summary_problem("See (https://example.invalid/lasku).", [QUOTE]) is None


def test_summary_withheld_for_a_bare_domain_not_in_the_quotes() -> None:
    """Phase 4 review M2: no scheme, no www, no @, still an address to send the owner to."""
    assert summary_problem("Pay at bank-verify.example.invalid/login today.", [QUOTE]) is not None
    assert summary_problem("Open pay.example.invalid.", [QUOTE]) is not None
    quote = "The made-up shop is at shop.example.invalid/open, says the note."
    assert summary_problem("The shop is at shop.example.invalid/open.", [quote]) is None
    # A decimal or a date is a number, not a domain; a sentence end is no domain either.
    assert summary_problem("It costs 1 234,50 € and is paid on 3.1.2027.", [QUOTE]) is None
    assert summary_problem("It is paid.Later it is filed.", [QUOTE]) is None


def test_an_email_address_in_the_quotes_may_be_repeated() -> None:
    quote = "Ask Aino at aino@example.invalid about the keys."
    assert summary_problem("Aino (aino@example.invalid) has the keys.", [quote]) is None


def test_summary_withheld_when_empty() -> None:
    assert summary_problem("", [QUOTE]) is not None
    assert summary_problem("   \n ", [QUOTE]) is not None


def test_only_cited_quotes_count() -> None:
    assert summary_problem("The bill is 1 234,50 €.", []) is not None
    assert summary_problem("The bill is 1 234,50 €.", ["Another made-up quote."]) is not None


def test_a_quoted_phrase_must_be_in_the_quotes() -> None:
    assert summary_problem('The note says "maksetaan 3.1.2027".', [QUOTE]) is None
    assert summary_problem("The note says “pay everything now”.", [QUOTE]) is not None


@pytest.mark.parametrize(
    "text",
    [
        "The bill is 9 999 euros.",
        "Pay at https://evil.example.invalid/x.",
        "",
    ],
)
def test_the_reason_is_a_fixed_sentence_holding_no_content(text: str) -> None:
    reason = summary_problem(text, [QUOTE])
    assert reason is not None
    assert "9" not in reason and "evil" not in reason and "euros" not in reason
