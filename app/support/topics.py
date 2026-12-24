"""What does a question ask about? In English, in Hindi, and in Hindi typed with Latin letters.

The words of a question only choose which facts are told (fallback.py). They never become facts: "my order was delivered,
right?" gets "No, not yet" as long as the database says so.
"""

import re

from app.support.words import plain

HINDI_LETTER = r"[\u0900-\u097f]"


def _words(hindi: str) -> str:
    """Whole Hindi words. `re` takes a vowel sign for the end of a word, so \\b would find "कब" in "कबूतर"."""
    return rf"(?<!{HINDI_LETTER})(?:{plain(hindi)})(?!{HINDI_LETTER})"


def _pattern(latin: str, hindi: str) -> re.Pattern[str]:
    return re.compile(f"{latin}|{_words(hindi)}", re.I)


RIDER = r"(rider|driver|courier|delivery ?(guy|boy|man|person|partner|agent|executive|wal[aei]|bhaiya))s?"
RIDER_HI = "(राइडर|ड्राइवर|डिल[ीि]वरी ?(बॉय|ब्वॉय|मैन|वाला|वाले|वाली|पार्टनर|एजेंट))"
ORDER_HI = "[ऑआओ](र्)?डर"
MONEY_HI = "(पैसा|पैसे|रुपया|रुपये|रुपए|रकम|भुगतान|पेमे(ं|न्)ट)"
ADDRESS_HI = "(पता|पते|एड्रेस|नंबर|लोकेशन)"

# The first topic that matches wins, so the more particular ones come first.
TOPICS: list[tuple[str, re.Pattern[str]]] = [
    (topic, _pattern(latin, hindi))
    for topic, latin, hindi in (
        ("someone_else", r"\b(some(one|body) else|(an)?other (customer|person|user|people)|other (customers|people|users)|every(one|body)|"
                         r"(friend|neighbou?r|brother|sister|roommate|colleague)'?s|all (the )?orders|other orders|kisi (aur|doosre|dusre)|"
                         r"(doosre|dusre) (ka|ke|ki|log\w*)|(dost|padosi|bhai|behe?n) (ka|ke|ki) (order|khana)|sab(ke|hi)? orders?)\b",
         f"किसी (और|दूसरे)|दूसरे (का|के|की|लोगों)|(दोस्त|पड़ोसी|भाई|बहन) (का|के|की) ({ORDER_HI}|खाना)|(सबके|सभी|सारे) {ORDER_HI}"),
        ("refund", r"\b(refund\w*|money back|return my money|reimburse\w*|compensat\w*|(pais[ae]|rupa?y[ae]|rakam|payment)\b.*\b([wv]aa?pas|lauta\w*))\b",
         f"र[िी]फ(ं|न्)ड|{MONEY_HI}.*(वापस|वापिस|लौटा.*)"),
        ("change", r"\b(change|edit|modify|correct|update)\b.*\b(address|location|(phone|contact|mobile) (number|no)|items?|instructions?)\b|"
                   r"\b(change|edit|modify) (my |the |this )?order\b|\b(add|remove)\b.*\b(items?|(to|from) (my|the|this) order)\b|"
                   r"\bi\b.*\b(entered|put|gave|typed|chose)\b.*\bwrong\b.*\b(address|location|number)\b|"
                   r"\b(address|pata|number|order)\b.*\b(badal\w*|change kar\w*)\b|\bbadal\w*\b.*\b(address|pata|number)\b",
         f"({ADDRESS_HI}|{ORDER_HI}).*(बदल|चेंज).*|(बदल|चेंज).*{ADDRESS_HI}|गलत (पता|एड्रेस|लोकेशन) (डाल|दे|लिख|भर).*"),
        ("cancel", r"\b(cancel|cancle|radd)\w*\b|\bna?hi+n? chahiye\b|\bmat bhej\w*\b|\brehne do\b", "रद्द|क[ैे](ं|न्)सि?ल|नहीं चाहिए|मत (भेजो|भेजिए)|रहने दो"),
        ("bad_rider", rf"\b{RIDER}\b.*\b(rude\w*|abus\w*|shout\w*|yell\w*|misbehav\w*|threat\w*|unfriendly|aggressive|drunk|refus\w* to|"
                      r"(extra|more|zyada) (money|cash|pais[ae])|pais[ae] maang\w*|(ask|demand|want)\w* (me )?(for )?(\w+ )?(money|cash|tip)|ba[dt]+a?mee?i?z\w*)\b",
         f"{RIDER_HI}.*(बदतमीज.*|गाली.*|झगड़.*|(ज्यादा|और|एक्स्ट्रा) पैसे|पैसे माँग.*)"),
        ("contact_rider", rf"\b(call|phone|ring|contact|reach|message|text|tell|ask|inform)( up)? (the |my |our )?{RIDER}\b|"
                          rf"\b(speak|talk|get in touch|number|contact)\b.*\b{RIDER}\b|"
                          rf"\b{RIDER}\b.*\b(number|phone|mobile|contact|calls?|calling|(not|n'?t) (answer\w*|pick\w*)|unreachable|baat)\b",
         f"{RIDER_HI}.*(नंबर|फोन|कॉल|बात|संपर्क).*"),
        ("payment", r"\b(pay|paid|payment|charged?|bill|total|cost|price|amount|how much(?! (longer|more|time))|debited|deducted|coupon|discount|"
                    r"(pais[ae]|rupa?y[ae])\b(?!.*\b([wv]aa?pas|lauta))|bhugtan|daam|k[ie]+mat)\b",
         f"{MONEY_HI}(?!.*(वापस|वापिस|लौटा))|बिल|कीमत|दाम|चार्ज|कितने का"),
        ("finding_rider", rf"\b(no|any|find\w*|found|assign\w*|accept\w*|declin\w*|reject\w*|refus\w*|get|got)\b.*\b{RIDER}\b|"
                          rf"\b{RIDER}\b.*\b(accept\w*|assign\w*|found|declin\w*|reject\w*|refus\w*|yet)\b|"
                          r"\b(any ?one|no ?one|nobody|some ?one)\b.*\b(accept\w*|pick\w* (it )?up|tak(e|ing) (it|my order))|"
                          rf"\b(koi|kisi)\b.*\b{RIDER}\b|\b{RIDER}\b.*\b(mila|mil raha|mil gaya|milega)\b|\bkisi ne\b.*\b(accept|liya|uthaya)\b",
         f"(कोई|किसी).*{RIDER_HI}|{RIDER_HI}.*(मिला|मिल रहा|मिल गया|मिलेगा|असाइन|स्वीकार|एक्सेप्ट).*|किसी ने.*(स्वीकार|एक्सेप्ट|लिया|उठाया)"),
        ("late", r"\b(late|delay\w*|slow|why|stuck|overdue|taking (so|too|very|this) long|so long|too long|kyu|kyun|kyon|der|deri|atka|ruka)\b",
         "क्यों|क्यूँ|देर|देरी|लेट|विलंब|इतना (समय|टाइम)|अटका|अटकी|रुका|रुकी|धीमा|धीमी|स्लो"),
        ("when", r"\b(when|how (long|soon|much (longer|more|time)|many (more )?min\w*)|eta|what time|time left|minutes?|kab|kitn[aei] (der|time|samay|min\w*|baje)|"
                 r"a+yeg[ai]|aeg[ai]|pahu?n?cheg[ai]|lageg[ai]|mileg[ai]|bhoo?kh?|jaldi)\b",
         "भूख|जल्दी|कब|कितनी देर|कितना (समय|टाइम|वक़्त|और)|कितने (मिनट|घंटे|बजे)|(आए|आये|पहुँचे|मिले|लगे)(गा|गी)"),
        ("delivered", r"\b(delivered|arrived?|received?|here yet|reached|mil[ai]|mil ga?y[ai]|pahu?n?ch\w*|aa ?ga?y[ai]|a+y[ai]|deliver(y)? (ho|hua|hui)\w*)\b",
         "मिला|मिली|मिल (गया|गई|गयी|चुका|चुकी)|पहुँच.*|आ (गया|गई|गयी|चुका|चुकी)|आया|आई|आयी|डिल[ीि]वरी? (हो|हुआ|हुई).*"),
        ("human", r"\b(human|real person|supervisor|manager|representative|helpline|(customer|client) (care|service|support)|insaan|"
                  r"(talk|speak|chat|connect\w*)\b.*\b(some(one|body)|person|agent|executive|people|team))\b", "इंसान|कस्टमर केयर|मैनेजर|किसी (व्यक्ति|आदमी) से"),
        ("rider", rf"\b{RIDER}\b|\bwho\b.*\bdeliver|\bkaun\b.*\b(la|de|deliver)\b", f"{RIDER_HI}|कौन (ला|दे|डिल[ीि]वर).*"),
        ("items", r"\b(items?|what did i order|what('s| is) in|which (food|dish\w*)|contents|kya order (kiya|kiye|tha)|kya mang\w*|order (mein|me) kya|kya[ -]kya)\b",
         f"आइटम|क्या {ORDER_HI} (किया|किये|किए|था)|क्या (मंगाया|मँगाया|मंगवाया)|{ORDER_HI} में क्या|क्या[ -]क्या"),
        ("thanks", r"^\W*(thanks?( you)?|thank u|ty|ok(ay)?|great|cool|hi|hello|hey|namaste|namaskar|shukriya|dhanya[vw]aa?d|th[ie]+k hai)\W*$",
         f"(?<!.)(धन्यवाद|शुक्रिया|नमस्ते|नमस्कार|थैंक ?यू|थैंक्स|ठीक है|हैलो|हेलो)(?!.*{HINDI_LETTER})"),
        ("where", r"\b(where\w*|status|track\w*|update|happening|going on|order|food|delivery|parcel|meal|kahaa?n?|kidhar|khan[ae]|kya h(ua|o raha))\b",
         f"कहाँ|किधर|स्थिति|स्टेटस|ट्रैक|अपडेट|{ORDER_HI}|खाना|खाने|डिल[ीि]वरी|पार्सल|क्या (हुआ|हो रहा)"),
    )
]  # fmt: skip

# Where one question ends and the next begins. Each part is looked at by itself. ("और" is "and", but "किसी और" is "somebody else".)
PARTS = re.compile(rf"[,;.!?\n।]+|\b(?:and|but|or|also|because|(?<!kisi )aur|lekin|magar|kyunki)\b|{_words('(?<!किसी )और|लेकिन|मगर|या|क्योंकि')}", re.I)
MONEY = ("refund", "cancel", "payment")  # asked in one breath, so all of them count and not only the first
HOW_LONG = _pattern(r"\b(kitn[aei] (der|time|samay)|how long (will|until|till|before|does|is it going))\b", "कितनी देर|कितना (समय|टाइम|वक़्त)")
WHY = _pattern(r"\b(why|late|kyu|kyun|kyon)\b", "क्यों|क्यूँ|लेट")


def _topics_in(part: str) -> list[str]:
    found = [topic for topic, pattern in TOPICS if pattern.search(part)]
    if HOW_LONG.search(part) and not WHY.search(part) and "refund" not in found:
        return ["when"]
    return [topic for topic in found if topic in MONEY] if found and found[0] in MONEY else found[:1]


def topics_of(question: str) -> list[str]:
    """Everything the question asks about, the main topic first."""
    question = plain(question).strip()
    found = [topic for part in (question, *PARTS.split(question)) for topic in _topics_in(part)]
    return list(dict.fromkeys(topic for topic in found if topic != "thanks")) or found[:1] or ["other"]


# ---------- what somebody says who has a problem with an order that counts as delivered ----------

_NOT = r"(never|not|nothing|nobody|no ?one|no (food|order|meal|parcel|delivery)|(did|has|have|had|was|is)n'?t)"
_NAHI = r"(na?hi+n?|nhi)"
MISSING = _pattern(
    rf"\b{_NOT}\b(\W+\w+){{0,2}}?\W+(receiv\w*|arriv\w*|c[ao]me|g[eo]t|gotten|deliver\w*|reach\w*|here)\b"
    r"|\b(got|received|have) nothing\b|\b(never|nobody|no ?one|nothing) (showed|turned) up\b|\bcan('?t| ?not) find (it|my|the)\b|\bdo(n'?t| not) have (it|my (food|order|meal))\b"
    r"|\b(order|food|meal|parcel) (is|was|went|has gone) missing\W*$|\bmissing (order|food|meal|parcel)\b|\bst[eo]len?\b"
    r"|\bwrong (address|house|door|flat|place|person)\b|\bsome(one|body) else (got|took|has|received|ate)\b"
    rf"|\b{_NAHI} (mil\w*|aa?y\w*|pahu?n?ch\w*)|\b(mil[aie]|aa?y[aie]|pahu?n?ch\w*) {_NAHI}\b|\bgayab\b|\bchori\b"
    r"|\bgalat (address|pat[ae]|ghar|jagah|flat|aadmi)\b|\bkisi aur (ne|ko)\b",
    "नहीं (मिला|मिली|मिले|आया|आई|आयी|पहुँचा|पहुँची)|(मिला|मिली|आया|आई|आयी|पहुँचा|पहुँची) (ही )?नहीं|गायब|चोरी|गलत (पते|पता|घर|जगह|फ्लैट|आदमी)|किसी और (ने|को)",
)
REFUND_UNDER_WAY = _pattern(r"\brefund\b.*\b(processed|sent|issued|approved|credited|initiated|complete\w*|shows?|status|says)\b|\bwhere('s| is)\b.*\brefund\b",
                            "र[िी]फ(ं|न्)ड (कहाँ|का स्टेटस).*")
ANY_RIDER = _pattern(rf"\b(koi|kisi)\b.*\b{RIDER}\b", f"(कोई|किसी).*{RIDER_HI}.*")
ONLY_MONEY = _pattern(r"\b(refund|money|pais[ae])\b(?!.*\b(food|order|meal|khana)\b)", f"(र[िी]फ(ं|न्)ड|पैसा|पैसे)(?!.*({ORDER_HI}|खाना)).*")
GOT_ANOTHER = r"\b(got|received|gave me|sent me|brought me)\b.*\b(some(one|body) else|another (customer|person|man|woman)|wrong)"
COMPLAINT = _pattern(
    r"\b(cold|stale|raw|undercooked|burnt|burned|spill\w*|spilt|leak\w*|soggy|rotten|disgusting|horrible|terrible|awful|bad|worst|broken|damaged|"
    r"wrong|incorrect|incomplete|missing|not what i|hair|insects?|sick|poison\w*|complain\w*|thand[aie]|kharab|galat|baa?si|jala hua|toota|gir ga?ya|"
    r"adh[ou]+ra|keed[ae]|shikayat|bekaa?r|ghatiya|bakwas|poor|spoil\w*|smell\w*|(un|over)cooked|inedible|unhygienic)\b"
    r"|\b(ignored|forgot|(did|do|have|has)( not|n'?t) (follow|read))\w*\b.*\b(instructions?|notes?|requests?|wish\w*)\b"
    rf"|{GOT_ANOTHER}",
    "ठंडा|ठंडी|ठंडे|खराब|गलत|बासी|कच्चा|कच्ची|जला हुआ|जली हुई|गिर (गया|गई)|गिरा हुआ|टूटा|टूटी|अधूरा|कीड़ा|कीड़े|बाल|बदबू|शिकायत|बेकार|घटिया|बकवास",
)


FEES = _pattern(r"\b(fees?|coupon|discount|voucher|promo\w*|offer|gst|tax\w*|surge|packing|packaging charge|extra charge\w*|charged extra)\b",
                "फीस|फ़ीस|कूपन|छूट|डिस्काउंट|ऑफर|टैक्स|चार्ज")
MORE_MONEY = _pattern(r"\b(extra|more|zyada|aur) (money|cash|pais[ae])\b|\b(ask|demand|want|maang)\w*\b.*\b(money|cash|tip|pais[ae])\b|\bpais[ae] maang\w*",
                      "(ज्यादा|और|एक्स्ट्रा) पैसे|पैसे माँग.*")


WANTS_MORE_THAN_YES = _pattern(r"\b(when|what|who|where|which|how|kab|kaun|kahaa?n?|kisn?e|kisko)\b", "कब|कौन|कहाँ|किसने|किसको|कितने")


def yes_or_no(question: str) -> bool:
    """ "Is it here?" gets a yes or a no. "When was it delivered?" does not."""
    return not WANTS_MORE_THAN_YES.search(plain(question))


def about_fees(question: str) -> bool:
    return bool(FEES.search(plain(question)))


def about_more_money(question: str) -> bool:
    return bool(MORE_MONEY.search(plain(question)))


def says_it_never_came(question: str) -> bool:
    """But "my refund never came" is about money, and "koi rider nahi mila?" asks whether we found one."""
    if REFUND_UNDER_WAY.search(plain(question)):
        return False
    return any(MISSING.search(part) and not ONLY_MONEY.search(part) and not ANY_RIDER.search(part) for part in PARTS.split(plain(question)))


def complains(question: str) -> bool:
    return bool(COMPLAINT.search(plain(question)))
