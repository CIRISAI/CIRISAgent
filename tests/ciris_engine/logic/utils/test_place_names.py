"""Two spellings of one name are one name, in every script the list has."""

import pytest

from ciris_engine.logic.utils.place_names import as_compared, beginning, plain, with_such_words


@pytest.mark.parametrize(
    "one,other",
    [
        ("MÜNCHEN", "munchen"),
        ("Łódź", "lodz"),
        ("İstanbul", "istanbul"),
        ("ısparta", "ISPARTA"),
        ("Đà Nẵng", "da nang"),
        ("Ọ̀yọ́", "Oyo"),
        ("L’Aquila", "l'aquila"),
        ("Xi’an", "Xian"),
        ("Stoke-on-Trent", "stoke on trent"),
        ("St. Louis", "St Louis"),
        ("الإسكندرية", "الاسكندريه"),  # hamza and the two ways to end a word
        ("شیراز", "شيراز"),  # the Persian keyboard's letters and the Arabic one's
        ("کراچی", "كراچي"),
        ("紐約", "纽约"),  # as Taiwan writes it and as Beijing does
        ("廣州市", "广州"),  # with "city" on it
        ("横浜", "橫濱"),  # as Japan writes it today and as it did
        ("さっぽろ", "サッポロ"),
        ("수원시", "수원"),
        ("इन्दौर", "इंदौर"),  # the nasal as a letter and as a dot
        ("मुम्बई", "मुंबई"),
        ("गाँधीनगर", "गांधीनगर"),
        ("ባሕር ዳር", "ባህር ዳር"),  # Amharic's rows of letters for one sound
        ("ሐዋሳ", "ሃዋሳ"),
        ("เชียงใหม่", "เชียงใหม"),  # without the tone mark
        ("กรุงเทพฯ", "กรุงเทพ"),
        ("မန္တလေးမြို့", "မန္တလေး"),
        ("Кёльн", "Кельн"),
    ],
)
def test_two_spellings_are_one_name(one: str, other: str) -> None:
    assert as_compared(one) == as_compared(other) != ""


@pytest.mark.parametrize(
    "one,other",
    [
        ("パリ", "バリ"),  # Paris and Bari
        ("กรุง", "กรง"),  # Thai's u is a letter
        ("津市", "津"),  # Tsu: the "city" is its name
        ("Rom", "Roma"),
        ("ʻAkko", "Akkol"),
    ],
)
def test_two_names_stay_two(one: str, other: str) -> None:
    assert as_compared(one) != as_compared(other)


def test_only_letters_and_one_space_between_words() -> None:
    assert as_compared("  San   José (Costa Rica) / CR ") == "san jose costa rica cr"
    assert as_compared("خرم‌آباد") == as_compared("خرماباد")  # the joiner nobody sees
    assert as_compared("?!") == ""
    assert as_compared("") == ""
    assert plain(" Zürich ") == "zurich"


def test_what_the_index_is_asked() -> None:
    assert beginning("new") == "00006e00006500" "0077"
    assert beginning("york") == beginning("yoruba")[:12] + "000072"
    assert beginning("a") == "000061"
    assert beginning("北京市")[:6] == "005317"
    # A whole word is asked for as it is, an unfinished one by how it begins; each word once.
    assert with_such_words("new yo") == '"00006e000065000077" "00007900006f"*'
    assert with_such_words("san san") == '"00007300006100006e"'
    assert with_such_words("") == ""
