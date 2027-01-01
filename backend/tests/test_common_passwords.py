# backend/tests/test_common_passwords.py
"""
Which new passwords are refused because too many people use them (core/common_passwords.py, BUG-731).

What the sign-up, the reset and the change do with the answer: test_auth_schemas.py, and in integration_security/
test_auth_requests_hold_passwords.py and test_account_changes_need_the_password.py.
"""

import gzip
import random
import string
import time
from pathlib import Path

import pytest

from core import common_passwords
from core.common_passwords import COMMON_PASSWORD, is_common_password

# "doberman" is one of the words, "password" and "monkey" are among the most common ones.
COMMON = {
    "listed": [
        "just4fun",
        "r2d2c3po",
        "woaini1314",
        "familyfirst",
        "gmail.com",
        "!@#$%^&*",
        "qwe!@#123",
        "admin@admin.com",
    ],
    "a word": ["doberman", "password", "contraseña", "galatasaray", "shopify1"],
    "a word and a little behind": [
        "doberman7",
        "doberman01",
        "doberman12",
        "Doberman22",
        "doberman69",
        "Doberman123",
        "Doberman@123",
        "doberman1234",
        "doberman12345",
    ],
    "a word and ! or .": ["doberman!", "Doberman.", "Doberman1!", "Doberman123!"],
    "a word with 1 in front": ["1doberman"],
    "a word with signs for letters": ["dob3rman", "doberm@n", "sunsh1ne", "footba11"],
    "digits behind the most common words": [
        "monkey47",
        "Welcome2026",
        "monkey1987",
        "monkey777",
        "monkey321",
        "Monkey4321",
        "monkey1122",
        "monkey1212",
        "monkey0000",
        "monkey123456",
    ],
    "signs behind them": ["monkey!!", "password?", "liverpool!?!?", "Summer2026!", "monkey47#", "Password123!@#"],
    "a sign before the digits": ["Password@123", "Monkey#1", "admin_2024!!"],
    "in front of them": ["7password", "12monkey", "123admin!", "1234monkey", "123password123"],
    "their letters as signs": [
        "P@ssw0rd2026!",
        "Pa$$w0rd1",
        "l3tm31n!!",
        "5un5h1n3",
        "bu77erfly9",
        "l1verp00l7",
        "m4st3r99",
    ],
    "signs between letters": ["i love you", "I_love_you!", "i.love.you", "star-wars", "Harry Potter!"],
    "a phrase that many know": ["correct horse battery staple"],
    "words of the trade": ["ActualPrice1", "woocommerce", "Merchant123", "Changeme2026!", "Administrator2026"],
    "keys in a row": [
        "asdfghjk",  # the English keyboard
        "asdzxcvb",
        "qsdfghjklm",  # the French one
        "azeqsdwxc",
        "wertzuio",  # the German one
        "yxcvbn12",
        "йцукенгш",  # the Russian one
        "фывапрол",
        "ячсмитьб",
        "abcdefgh",
        "poiuytre",
    ],
    "columns of keys": ["1qaz2wsx", "1qay2wsx", "0okm9ijn8uhb", "1qa2ws3ed", "aq1sw2de3"],
    "digits in a row": ["12345678", "87654321", "0123456789", "10203040", "147258369", "159357258", "2580147258"],
    "rows joined": ["qweasdzxc", "qwertyasdf", "abc123def", "aaa111aaa", "aaaabbbb", "123789456"],
    "rows of letters and of digits in turn": [
        "1q2w3e4r",
        "q1w2e3r4",
        "a1b2c3d4",
        "a1a2a3a4",
        "qwe123asd456",
        "zaq12wsx",
    ],
    "rows and easy digits": ["qwerty47", "asdf2026", "asdf1122", "abcd4321", "2020qwerty"],
    "signs in rows": ["!QAZ2wsx", "zaq1@WSX", "asd@fgh!", "123-456-789", "@1234567.", "1234!@#$", "1.2.3.4.5"],
    "every key twice": ["qqwweerr", "66778899", "112233qqwwee", "qqww1122"],
    "digits in a row and a digit": ["12345679", "91234567"],
    "digits in a row and a letter or two": [
        "1234567x",
        "123456ab",
        "a1234567",
        "qq123456",
        "Aa112233",
        "Aa121212",
        "a1234567a",
        "Ab@12345",
        "Aa123456.",
        "123456a@",
        "@Mm123456!",
        "Mm@102030",
    ],
    "the same again": ["aaaaaaaa", "!!!!!!!!", "testtest", "kvhkvhkv", "12121212", "121212121", "03290329"],
    "a common one again": ["passwordpassword", "Doberman1Doberman1"],
    "a date": ["01011990", "31121999", "12311999", "19991231"],
    "two years": ["19901991", "20192020"],
}
OWN = [
    "four seldom kettles whistle",
    "password for the blue kettle",  # it has a common word in it, among others
    "ILoveYouAndTheMoonAndBack",
    "kettle-marathon-violet",
    "the-merchants-own-passphrase",
    "Correct-Horse-7",
    "pässwörd-mit-ümlauten",
    "k3jf82hd",
    "x9$Lq!2v",
    "x9$Lq!2vx9$Lq!2v",
    "Violin7Violin7",
    "83920174-83920174",
    "violet kettle violet kettle",
    "doberman47",  # more than a little around a word that is not among the most common
    "doberman1987",
    "Doberman1?",
    "doberman!!",
    "doberman@1",
    "1doberman1",
    "2doberman",
    "d0berman1",
    "monkey847",
    "password8305",
    "liverpool1020",
    "password-8305-x",
    "password!?!?!?",
    "47password",
    "1234567password",
    "!password-",
    "vpassword47",
    "qwerty847",
    "2-3-4-5-6-7",  # five signs
    "qwe#!?asd",  # three signs among letters
    "83920174",  # no date, no row
    "90456731",  # 4567 is too short for a row among digits
    "1234567847",
    "33991166",
    "llnn4477",
    "73571990",  # nor does 7357 spell "test"
    "41021990",  # no such day
    "12.03.1987",
    "jd12031987",
    "qx83920174",
    "jd203040",
    "kfz123456",
    "xk12345679",
    "Kv@1234!",
]


@pytest.mark.parametrize("password", [pytest.param(p, id=f"{kind}: {p}") for kind, ps in COMMON.items() for p in ps])
def test_a_common_one(password):
    assert is_common_password(password)


@pytest.mark.parametrize("password", [p for ps in COMMON.values() for p in ps])
def test_in_any_case(password):
    assert is_common_password(password.upper()) and is_common_password(password.lower())


@pytest.mark.parametrize("password", OWN)
def test_one_of_ones_own(password):
    assert not is_common_password(password)


def test_random_ones():
    """What a password manager makes up. Of eight characters one in some thousands looks like a common one."""
    chance = random.Random(731)
    signs = string.ascii_letters + string.digits + string.punctuation
    made_up = ["".join(chance.choices(signs, k=8 + n % 13)) for n in range(3000)]

    assert [password for password in made_up if is_common_password(password)] == []


def test_the_longest_passwords_take_no_time():
    longest = [
        "a" * 127 + "b",
        "qwert" * 25 + "x12",
        "x9$Lq!2v" * 16,
        "a!" * 63 + "xy",
        "!" * 120 + "kvhrqzpt",
        "1" * 12 + "kvhrqzpt" * 13 + "1" * 12,
        *["1234" + "\u0390" * 107 + "@111111111111!!!!"] * 100,  # each of these letters is three in casefold()
    ]
    started = time.process_time()

    assert [password for password in longest if is_common_password(password)] == []
    assert time.process_time() - started < 1, "a thousandth of a second or two for each"


def test_the_text_fits_every_place_that_shows_it():
    """pydantic fills in {names}; the frontend has rules for some words of the backend's texts (lib/api/client.ts)."""
    assert "{" not in COMMON_PASSWORD
    assert not any(
        words in COMMON_PASSWORD.lower() for words in ("already exists", "incorrect", "deactivated", "token")
    )


class TestTheList:
    MOST_COMMON, WORDS, PASSWORDS = common_passwords._read_lists()

    def test_has_the_three_parts(self):
        assert len(self.MOST_COMMON) > 500 and len(self.WORDS) > 5_000 and len(self.PASSWORDS) > 20_000
        assert self.WORDS > self.MOST_COMMON

    def test_is_small_letters_without_blanks_at_the_ends(self):
        assert [text for text in self.WORDS | self.PASSWORDS if text != text.casefold().strip()] == []

    def test_has_no_password_that_the_length_refuses_already(self):
        assert [password for password in self.PASSWORDS if len(password) < 8] == []

    def test_names_its_source_and_licence(self):
        packed = Path(common_passwords.__file__).with_name("common_passwords.txt.gz").read_bytes()
        head = gzip.decompress(packed).decode().split("# MOST COMMON WORDS\n")[0]

        assert "zxcvbn" in head and "Permission is hereby granted, free of charge" in head
