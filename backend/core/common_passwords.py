# backend/core/common_passwords.py
"""
New passwords that are refused because too many people have them (BUG-731).

Whoever guesses passwords starts with the most common ones, and the sign-in leaves strangers about 2,400
guesses a day for one account (core/password_attempts.py). About as many passwords as that makes in a year
occur 5,000 times and more in known breaches. The sign-up, the reset and the change refuse those of them that
are known here, and the usual forms of common words. A password in use stays as it is until it is changed: the
sign-in does not ask here.

common_passwords.txt.gz has the passwords and the words; its head says where they come from. Refused,
whatever the case, are
  * the passwords;
  * a word with the little that people put around one: a digit, 12, 69, 123, 1234 and the like, ! or . behind
    it, or a 1 in front;
  * one of the most common words with some more around it (Welcome2026!, 123admin, P@ssw0rd_99);
  * keys in a row, also with digits among them (qwerty!, 1q2w3e4r, qwe123), and digits in a row with little
    beside them (Aa123456@);
  * a date without dots, and any of these, or up to four characters, again and again.
A phrase that has a common word among others in it is not refused.
"""

import gzip
import re
from pathlib import Path

COMMON_PASSWORD: str = (
    "Too many people use this password, or one very like it, so it is easy to guess. "
    "Choose another one, such as three or four unrelated words."
)

# Keys in a row.
_ROWS: tuple[str, ...] = (
    *("01234567890", "147258369", "159357", "2580", "abcdefghijklmnopqrstuvwxyz"),
    *("qwertyuiop", "asdfghjkl", "zxcvbnm"),  # the English keyboard
    *("azertyuiop", "qsdfghjklm", "wxcvbn", "qwertzuiop", "yxcvbnm"),  # the French and the German one
    *("йцукенгшщзхъ", "фывапролджэ", "ячсмитьбю"),  # the Russian one
    *("qazwsxedcrfvtgbyhnujmikolp", "qaywsxedc", "zsexdrcftvgybhunjimko"),  # columns
    *("qawsedrftgyhujikolp", "aqswdefrgthyjukilop"),  # two rows in turn
)
_IN_A_ROW: str = " ".join(row + " " + row[::-1] for row in _ROWS)

# 31121999, 12311999, 19991231, and two years (19901991).
_DATE = re.compile(
    r"(?:(?:0[1-9]|[12]\d|3[01])(?:0[1-9]|1[0-2])|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])|(?:19|20)\d\d)(?:19|20)\d\d"
    r"|(?:19|20)\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
)
_SIGN_BETWEEN_LETTERS = re.compile(r"(?<=[^\W\d_])[\W_](?=[^\W\d_])")
_BEHIND_A_WORD = re.compile(r"(?:\d|01|1[0-3]|2[1-3]|[69]9|@?123|1234|12345)?[!.]?")
_BEFORE_THE_MOST_COMMON = re.compile(r"(?:\d|12|123|1234)?")
_BEHIND_THE_MOST_COMMON = re.compile(r"[\W_]?(\d{0,12})[\W_]{0,4}")
_YEAR = re.compile(r"(?:19|20)\d\d")
_LETTERS_FOR = str.maketrans({"@": "a", "4": "a", "3": "e", "1": "i", "0": "o", "$": "s", "5": "s", "7": "t"})
_WITH_1_FOR_L = _LETTERS_FOR | str.maketrans({"1": "l"})


def _read_lists() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """The most common words, all the words, and the passwords, in small letters."""
    text = gzip.decompress(Path(__file__).with_name("common_passwords.txt.gz").read_bytes()).decode()
    _, most_common, others, passwords = re.split(r"^# [A-Z ]+\n", text, flags=re.MULTILINE)
    return (
        frozenset(most_common.splitlines()),
        frozenset(most_common.splitlines() + others.splitlines()),
        frozenset(passwords.splitlines()),
    )


# Read at the start, so that a build without the list does not start.
_MOST_COMMON_WORDS, _WORDS, _PASSWORDS = _read_lists()
_LONGEST_WORD: int = max(map(len, _WORDS))


def is_common_password(password: str) -> bool:
    text = password.casefold()
    joined = _SIGN_BETWEEN_LETTERS.sub("", text)  # i_love_you
    repeated = _repeated(text)
    return (
        not _PASSWORDS.isdisjoint((text, joined))
        or _DATE.fullmatch(text) is not None
        or (repeated != text and (len(repeated) < 5 or is_common_password(repeated)))
        or _is_a_row(text)
        or _is_a_word(text)
        or _is_a_word(joined)
    )


def _is_a_word(text: str) -> bool:
    """Whether it is a word of the list with little around it, or one of the most common with some more."""
    starts = [n for n in range(5) if _BEFORE_THE_MOST_COMMON.fullmatch(text, 0, n)]
    ends = [
        n
        for n in range(3, min(len(text), 4 + _LONGEST_WORD) + 1)  # at most four digits stand in front
        if (behind := _BEHIND_THE_MOST_COMMON.fullmatch(text, n)) and _is_easy(behind[1])
    ]
    return (
        not _WORDS.isdisjoint(_spellings(text))
        or text.removeprefix("1") in _WORDS
        or any(text[:end] in _WORDS for end in ends if _BEHIND_A_WORD.fullmatch(text, end))
        or any(not _MOST_COMMON_WORDS.isdisjoint(_spellings(text[start:end])) for start in starts for end in ends)
    )


def _spellings(text: str) -> tuple[str, ...]:
    """The text with the letters that its signs and digits stand for, if it has letters of its own."""
    if not text.islower():
        return (text,)
    return text.translate(_LETTERS_FOR), text.translate(_WITH_1_FOR_L)


def _is_a_row(text: str) -> bool:
    """
    Whether it is letters in a row with digits that people add, or digits in a row, also with one more digit or
    with one or two letters (12345679, a1234567, Aa123456@). Two signs may stand anywhere, four among digits alone:
    more would make one of 500 random passwords of eight characters a row.
    """
    letters = "".join(filter(str.isalpha, text))
    digits = "".join(filter(str.isdecimal, text))
    if len(text) - len(letters) - len(digits) > (2 if letters else 4):
        return False
    if _is_made_of_rows(letters or digits) and _is_easy(digits):
        return True
    rows = (digits,) if letters else (digits[1:], digits[:-1])
    return len(letters) <= 2 and any(len(row) >= 5 and _is_easy(row) for row in rows)


def _is_easy(digits: str) -> bool:
    """Whether people add these digits to a word: one or two, a year, 1122, 1212, 1234, 4321, 102030."""
    return (
        len(digits) <= 2
        or _YEAR.fullmatch(digits) is not None
        or (len(digits) >= 6 and "102030405060708090".startswith(digits))
        or _repeated(digits) != digits
        or _is_made_of_rows(digits)
    )


def _is_made_of_rows(text: str) -> bool:
    """Whether all of it is pieces of three and more keys in a row, or of one key repeated (qweasd, 123789, aaabbb)."""
    cuts = {0}
    for end in range(3, len(text) + 1):
        for start in cuts & {end - 3, end - 4, end - 5}:  # a longer piece is some of these
            piece = text[start:end]
            if piece in _IN_A_ROW or len(set(piece)) == 1:
                cuts.add(end)
    if text[::2] == text[1::2]:  # every key twice: qqwwee, and qqww too
        once = text[::2]
        return len(text) in cuts or _is_made_of_rows(once) or (len(once) == 2 and once in _IN_A_ROW)
    return len(text) in cuts


def _repeated(text: str) -> str:
    """What the text is over and over (test for testtest, 12 for 1212121), else all of it."""
    return next((text[:n] for n in range(1, len(text) // 2 + 1) if text[n:] == text[:-n]), text)
