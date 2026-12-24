"""Hindi letters as people type them with Latin ones: "मेरा ऑर्डर कहाँ है" becomes "mera order kahan hai".

Our own model (reader.py) started as an English one and knows no other letters. Hinglish it learned from the practice questions,
and with this it reads Hindi as well.
"""

VOWELS = dict(zip("अआइईउऊऋएऐओऔऑ", ["a", "a", "i", "i", "u", "u", "ri", "e", "ai", "o", "au", "o"], strict=True))
SIGNS = dict(zip("ािीुूृेैोौॉ", ["a", "i", "i", "u", "u", "ri", "e", "ai", "o", "au", "o"], strict=True))  # a vowel after a consonant
CONSONANTS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh",
    "ण": "n", "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n", "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l",
    "व": "w", "श": "sh", "ष": "sh", "स": "s", "ह": "h",
}  # fmt: skip
WITH_A_DOT = {"ज": "z", "फ": "f"}  # the others sound nearly the same with it
DOT, NO_VOWEL, NASAL = "\u093c", "\u094d", "\u0901\u0902"

# English words in Hindi letters, which the model knows best in English, and the usual spelling of some small Hindi words.
AS_USUAL = {
    "ordar": "order", "raidar": "rider", "diliwri": "delivery", "deliwri": "delivery", "diliwar": "deliver", "fon": "phone", "phon": "phone",
    "nanbar": "number", "kainsil": "cancel", "kensil": "cancel", "kainsal": "cancel", "riphand": "refund", "rifand": "refund", "pement": "payment",
    "edres": "address", "aitam": "item", "restorent": "restaurant", "restaurent": "restaurant", "bil": "bill", "kupan": "coupon", "kaul": "call",
    "kol": "call", "kastamar": "customer", "keyar": "care", "tikat": "ticket", "laukeshan": "location", "lokeshan": "location", "get": "gate",
    "apdet": "update", "traik": "track", "parsal": "parcel", "paik": "pack", "kanpharm": "confirm", "let": "late", "baik": "bike", "asain": "assign",
    "wej": "veg", "nonwej": "nonveg", "baink": "bank", "phel": "fail", "charj": "charge", "kaish": "cash", "gard": "guard", "paiket": "packet",
    "mainejar": "manager", "maich": "match", "minat": "minute", "stetas": "status", "bauy": "boy",
    "men": "mein", "hun": "hu", "kyon": "kyu", "nahin": "nahi", "chahie": "chahiye", "aya": "aaya", "aega": "aayega", "jaega": "jayega",
    "thik": "theek", "dur": "door", "pas": "paas", "bat": "baat", "sath": "saath", "mainne": "maine", "nam": "naam",
}  # fmt: skip


def in_latin_letters(word: str) -> str:
    """The word has to come in NFD, where every dot is a letter of its own.

    A consonant without a sign is followed by a short "a", which nobody writes: "गलत" is "galat". But it is silent at the end of
    a word, and between two syllables that have a vowel: "करना" is "karna"."""
    sounds: list[list[str]] = []  # a consonant and its vowel. "?" is that short "a"
    for letter in word:
        if letter in CONSONANTS:
            sounds.append([CONSONANTS[letter], "?"])
        elif letter in VOWELS:
            sounds.append(["", VOWELS[letter]])
        elif letter in NASAL:
            if sounds and sounds[-1][1] == "?":
                sounds[-1][1] = "a"
            sounds.append(["n", ""])
        elif not sounds:
            continue  # a sign that stands alone
        elif letter in SIGNS:
            sounds[-1][1] = SIGNS[letter]
        elif letter == NO_VOWEL:
            sounds[-1][1] = ""
        elif letter == DOT:
            sounds[-1][0] = {CONSONANTS[plain]: dotted for plain, dotted in WITH_A_DOT.items()}.get(sounds[-1][0], sounds[-1][0])
    for i in range(len(sounds) - 1, -1, -1):  # from the end, because what is silent there decides what comes before it
        if sounds[i][1] == "?":
            at_the_end = 0 < i == len(sounds) - 1
            between = 0 < i < len(sounds) - 1 and sounds[i - 1][1] and sounds[i + 1][1] not in ("", "?")
            sounds[i][1] = "" if at_the_end or between else "a"
    latin = "".join(consonant + vowel for consonant, vowel in sounds)
    return AS_USUAL.get(latin, latin)
