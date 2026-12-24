"""What the customer does not want: "Do not cancel it. Where is my order?" only asks where the order is.

Our model and the word rules look for what a question is about, and that one is about cancelling, too. So this comes first. It finds
what somebody turns down, and leaves the rest of the question to them. (Claude needs no help with this.)

A "not" alone says nothing: "why was it not cancelled", "I can't cancel" and "cancel nahi ho raha" want it cancelled. So there is a rule
for each way to turn something down, and everything else stays a question. How well that works: training/declined.txt.

It reads Latin letters only, like our model (reader.simple). So the rules for Hinglish are the rules for Hindi as well.
"""

import re

from app.support.reader import simple
from app.support.topics import PARTS

NOT = r"(?:do not|don'?t|did not|didn'?t|have not|haven'?t|am not|'?m not|are not|was not|wasn'?t|would not|wouldn'?t|never|not)"
WANT = r"(?:want|wanted|need|wish|mean|meant|plan|planning|try|trying|going|intend|looking|ask|asked|asking|request|requested|requesting|say|said|tell|told|here|wanna|gonna|interested in)"
TO_DO = r"(?: (?:to|for|you|u|anyone|anybody|of|about|a|an|any|the|my|full|have|be|get|getting|do|doing|even|really|ever|give|me|issue|process|go|ahead|and))*"
NAHI, MAT, MAINE = "(?:nahi|nahin|nhi|nai)", "(?:mat|mt)", "(?:maine|mene|meine|humne|hamne|(?:main|mai|mein|hum|ham) ne)"
KARO = r"(?:k[a]?r(?:na|ni|o|wana|wani|vana|ana|iye|ein|en|e|u|unga|ungi)|kij\w*)"  # do it, to do it, to have it done
CHAHIYE = r"(?:chah(?:iye|ie|ta|ti|te)|chai+ye|maang\w*|mang\w*)"
ORDER_KO = r"(?: (?:order|address|pata|number|ko|ka|ki|ke|mera|mere|abhi|bilkul|koi|hi|bhi|to|toh|mujhe|please|plz|bhai))*"
NEED = r"(?:[zj]ar+(?:oo|u)ra?t|need)"

# {it} is any word for it, {do} what one asks for, {done} what has happened, and {karna} is "to do it" in Hindi
WORDS = {
    "cancel": {"it": r"(?:cancel|cancle|radd)\w*", "do": "(?:cancel|cancle)(?:l?ing)?", "done": "cancell?ed", "karna": r"(?:cancel|radd) k[a]?r(?:na|wana)"},
    "refund": {"it": r"(?:refund\w*|money(?: back)?|pais[ae](?: [wv]aa?pi?a?s)?)", "do": "(?:refund(?:ing)?|money back)", "done": "refunded",
               "karna": r"refund (?:k[a]?r(?:na|wana)|lena)"},
    "change": {"it": r"(?:(?:chang|edit|modif|badal|badl|chenj)\w*|update (?:my |the )?(?:address|order|number|location))",
               "do": "(?:chang(?:e|ing)|edit(?:ing)?|modify(?:ing)?|update)", "done": "(?:changed|edited|modified)", "karna": r"(?:(?:change|chenj) k[a]?r(?:na|wana)|badal(?:na|ni|wana))"},
}  # fmt: skip

# Whoever stands before it says who does not want it: "they don't want to refund me", "why don't you cancel it?"
OTHERS = ["why", "who", "if", "you", "u", "they", "he", "she", "it", "does", "is", "was", "can", "could", "restaurant", "rider", "driver", "app", "support",
          "kyu", "kyun", "kyon", "tum", "aap"]  # fmt: skip
RULES: list[tuple[str, list[str]]] = [
    # I don't want (you to give me) a refund. I never asked to change it. I don't want it cancelled
    (rf"{NOT}(?: (?:really|actually|even|ever|just))* {WANT}{TO_DO} {{it}}", OTHERS),
    (rf"{NOT} want(?: (?:it|this|that|my|the|order|food|address|number|to|be|get))+ {{done}}", OTHERS),
    (rf"(?:would not|wouldn'?t) (?:like|prefer){TO_DO} {{it}}", OTHERS),
    # Nobody asked you to cancel. Why would I cancel it? Forget the refund. A refund is not what I want
    (rf"(?:nobody|no one|who)(?: is|'s| has)? (?:asked|asking|told|said|wants?|wanted){TO_DO} {{it}}", []),
    (r"why (?:would|should) (?:i|we)(?: (?:want|need|to|a|the|my))* {it}", []),
    (r"(?:forget|never ?mind|ignore|skip|leave)(?: (?:about|the|a|my|that))* {it}", ["don't", "dont", "not", "never", "didn't", "didnt", "you", "u", "they"]),
    (r"{it} is(?: not|n'?t) what (?:i|we)(?: am|'m)? (?:want|need|asked for|asking for|mean|meant)", []),
    (r"what (?:i|we) (?:want|need|asked for) is(?: not|n'?t)(?: (?:a|the|my|to))* {it}", []),
    # Don't cancel. Please do not give me a refund. I told you not to cancel it
    (r"not to {do}", []),
    (r"you (?:do not|don'?t) (?:need|have) to {do}", ["why", "if"]),
    (r"(?:do not|don'?t|never|under no circumstances?|(?<=please )not|(?<=pls )not|(?<=kindly )not)(?: (?:please|pls|plz|ever|even|you dare|dare|go|and|just|try|to))*"
     r"(?: (?:give|issue|process|send|make|start|request)(?: (?:me|us|for|my|the|a|an|any))*)? {do}", [*OTHERS, "i", "we"]),
    # No need to cancel. A meal instead of a refund. No refund needed. My food, not a refund
    (r"(?:no need|instead of|rather than)(?: (?:to|for|of|a|an|any|the|my|getting|you))* {it}", []),
    (r"(?:no|not a|not the) {it}(?: (?:is|was))? (?:needed|required|necessary|wanted|please|pls|plz|thanks|thank you)", []),
    (r"{it} (?:is |was )?not (?:needed|required|necessary|wanted)", []),
    (r"^not (?:a |the |my )?{it}$", []),
    # Cancel mat karna. Mat karna cancel. Address mat badlo. ("der mat karo cancel kar do" is somebody in a hurry)
    (rf"{{it}}{ORDER_KO} {MAT}(?: (?:k[a]?r|kij|ho|do|de|dij)\w*)+", []),
    (rf"{{it}}{ORDER_KO} {MAT}$", []),
    (rf"(?<!na ){MAT} (?:{{it}}(?: {KARO})?|{KARO} {{it}}(?! k[a]?r))", ["der", "wait"]),
    # Cancel nahi karna. Refund (wefund) nahi chahiye. Nahi karna cancel. Badalna nahi hai. Refund ki zaroorat nahi
    (rf"{{it}}(?: [wv](?:efund|ancel))?{ORDER_KO} (?:{NAHI}|na) (?:{KARO}|{CHAHIYE}|lena|bol[ao]|kaha)(?! (?:de|di|pa|ho)\w*)", []),
    (rf"{NAHI} (?:{KARO}|{CHAHIYE}) {{it}}(?! (?:k[a]?r|chah|chai|do)\w*)", ["order", "khana", "ye", "yeh", "food"]),
    (rf"{{karna}} {NAHI}(?! (?:aa|pata|ho)\w*)", []),
    (rf"{MAINE} kab {{it}} {CHAHIYE}", []),
    (rf"{NAHI} {{karna}}", ["kyu", "kyun", "kyon"]),
    (rf"{{it}}(?: (?:k[a]?r(?:ne|wane)|lene|ki|ka|ke|liye|order|koi|abhi|ab|mujhe|bilkul))* {NEED} {NAHI}", []),
    (r"{it} (?:ko )?(?:rehne|rahne|chhodo|chodo)(?: do| dijiye)?", []),  # refund rehne do
    # Kisi ne cancel karne ko nahi bola. Kisne bola cancel karne ko
    (rf"kisi ne(?: \w+){{{{0,2}}}} {{it}}(?: (?:k[a]?rne|ke|ko|liye))* {NAHI} (?:bol[ao]|kaha)", []),
    (r"kisne (?:bol[ao]|kaha)(?: (?:tha|tumse|aapse|ki|ko|order|address))* {it}(?: (?:k[a]?rne|ko|ke|liye))*", []),
]  # fmt: skip
# I did not cancel it. Maine cancel nahi kiya. Nobody says "I did not refund it", and "I have not refund" is somebody who waits for one
NOT_ME: list[tuple[str, list[str]]] = [
    (r"(?:i|we)(?: am|'m| are| have|'ve| did|m)? ?(?:not|n'?t|never)(?: (?:even|ever|actually))* {it}", []),
    (rf"{MAINE}(?: \w+){{{{0,3}}}} {{it}}(?: (?:k[a]?rne|ke|ko|liye|to|toh|order))* {NAHI} (?:kiya|kia|kara|bol[ao]|kaha)", []),
    (rf"{MAINE}(?: \w+){{{{0,2}}}} {NAHI} {{it}}(?: (?:kiya|kia))?", []),
    (rf"{{it}} {NAHI} k[a]?r rah[aie] (?:hu|hoon|hun)", []),
    (rf"{MAINE} kab {{it}}(?: (?:k[a]?rne|ke|ko|liye))* (?:kiya|kia|bol[ao]|kaha)", []),
]
# What belongs to it: "don't cancel (my order please) where is it"
OBJECT = r"(?: (?:my|the|this|that|it|me|order|food|address|number|please|pls|plz|now|yet|at all|anymore|any more|anything|for|ko|ka|ki|hai|h|tha|thi|ji|bhai|sir|ok|okay))*"

# "I want my food, not a refund", "refund nahi chahiye, khana chahiye": that is no other question
ONLY_THE_FOOD = re.compile(r"(?:(?:i|we|mujhe|please|just|only|bas)? ?(?:want|need|send|bring|deliver|give)?(?: me)?(?: (?:my|the))? ?(?:food|order|meal|khana)"
                           r"(?: (?:chah\w*|chai+ye|bhej\w*|la|lao|de|do|dena|dijiye))*)")  # fmt: skip
# Alone, these are what is left of the sentence it stood in: "I (don't want a refund)"
SCRAPS = {
    "i", "we", "me", "my", "the", "a", "it", "this", "that", "and", "but", "so", "just", "only", "bas", "to", "please", "pls", "plz", "ok",
    "okay", "hi", "hello", "hey", "sir", "bhai", "bhaiya", "yaar", "ji", "hai", "h", "tha", "said", "told", "you", "no", "nahi", "haan",
    "mujhe", "mera", "meri", "mere", "maine", "order", "food", "address", "number", "pata", "bina", "puche", "galti", "se", "bhi",
}  # fmt: skip


def _rules() -> list[tuple[str, re.Pattern[str], list[str]]]:
    return [
        (what, re.compile(rf"(?<![a-z']){rule.format(**words)}(?![a-z']){OBJECT}(?![a-z'])"), not_after)
        for what, words in WORDS.items()
        for rule, not_after in (RULES if what == "refund" else RULES + NOT_ME)
    ]


COMPILED = _rules()


def _declined_in(text: str) -> tuple[str, re.Match[str]] | None:
    """The first thing that is turned down here."""
    first = None
    for what, rule, not_after in COMPILED:
        for found in rule.finditer(text):
            before = text[: found.start()].split()
            if before and before[-1] in not_after and before[-2:] not in (["sure", "you"], ["hope", "you"]):
                continue
            if first is None or (found.start(), -found.end()) < (first[1].start(), -first[1].end()):
                first = what, found
            break
    return first


def without_declined(question: str) -> tuple[str, tuple[str, ...]]:
    """The question without what it turns down, and what that was. If it turns nothing down, it comes back as it is."""
    declined, rest = [], []
    for part in PARTS.split(question):
        text = simple(part)
        while found := _declined_in(text):
            declined.append(found[0])
            text = " ".join(f"{text[: found[1].start()]} {text[found[1].end() :]}".split())
        if set(text.split()) - SCRAPS and not (declined and ONLY_THE_FOOD.fullmatch(text)):
            rest.append(text)
    return (", ".join(rest), tuple(dict.fromkeys(declined))) if declined else (question, ())
