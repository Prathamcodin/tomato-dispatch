"""The words of the plain answers: English, Hindi, and Hindi the way people type it on a phone ("mera order kahan hai?").

fallback.py decides what is said, and never in which words. Here is every sentence once in each language, side by side, so
that anybody who reads both can see that they say the same. Nobody's gender is known, neither the rider's nor ours, so the
Hindi sentences are built to do without ("राइडर रास्ते में है", not "राइडर आ रहा है").
"""

import re
import unicodedata

ENGLISH, HINDI, HINGLISH = LANGUAGES = ("en", "hi", "hi-Latn")

SENTENCES: dict[str, tuple[str, str, str]] = {
    # ---- where the order stands
    "waiting_for_payment": (
        "Your order is placed, and we are waiting for the payment to be confirmed. The restaurant starts cooking once it is.",
        "आपका ऑर्डर मिल गया है और हम भुगतान की पुष्टि का इंतज़ार कर रहे हैं। पुष्टि होते ही रेस्टोरेंट खाना बनाना शुरू करेगा।",
        "Aapka order mil gaya hai aur hum payment confirm hone ka wait kar rahe hain. Confirm hote hi restaurant khana banana shuru karega.",
    ),
    "waiting_for_restaurant": (
        "Your order is placed and your payment went through. We are waiting for {restaurant} to confirm it.",
        "आपका ऑर्डर मिल गया है और भुगतान हो गया है। हम {restaurant} की पुष्टि का इंतज़ार कर रहे हैं।",
        "Aapka order mil gaya hai aur payment ho gaya hai. Hum {restaurant} ke confirm karne ka wait kar rahe hain.",
    ),
    "underpaid": (
        "Your order is placed, but the payment did not cover the total, so the restaurant has not started it yet.",
        "आपका ऑर्डर मिल गया है, लेकिन भुगतान पूरी रकम का नहीं हुआ, इसलिए रेस्टोरेंट ने अभी खाना बनाना शुरू नहीं किया है।",
        "Aapka order mil gaya hai, lekin payment poori rakam ka nahi hua, isliye restaurant ne abhi khana banana shuru nahi kiya hai.",
    ),
    "payment_failed": (
        "Your order is placed, but the payment did not go through, so the restaurant has not started it yet.",
        "आपका ऑर्डर मिल गया है, लेकिन भुगतान नहीं हो पाया, इसलिए रेस्टोरेंट ने अभी खाना बनाना शुरू नहीं किया है।",
        "Aapka order mil gaya hai, lekin payment nahi ho paya, isliye restaurant ne abhi khana banana shuru nahi kiya hai.",
    ),
    "cooking": (
        "{restaurant} has accepted your order and is preparing your food.",
        "{restaurant} ने आपका ऑर्डर स्वीकार कर लिया है और खाना बन रहा है।",
        "{restaurant} ne aapka order accept kar liya hai aur khana ban raha hai.",
    ),
    "finding_a_rider": (
        "Your food is ready at {restaurant} and we are assigning a rider to collect it.",
        "आपका खाना {restaurant} में तैयार है और हम उसे लाने के लिए राइडर ढूँढ रहे हैं।",
        "Aapka khana {restaurant} mein ready hai aur hum use laane ke liye rider dhoondh rahe hain.",
    ),
    "to_the_restaurant": (
        "Your food is ready and your rider is on the way to {restaurant}.",
        "आपका खाना तैयार है और राइडर {restaurant} के रास्ते में है।",
        "Aapka khana ready hai aur rider {restaurant} ke raaste mein hai.",
    ),
    "to_the_restaurant_km": (
        "Your food is ready and your rider is on the way to {restaurant}, about {km} km away from it.",
        "आपका खाना तैयार है और राइडर {restaurant} के रास्ते में है, वहाँ से लगभग {km} किमी दूर।",
        "Aapka khana ready hai aur rider {restaurant} ke raaste mein hai, wahan se lagbhag {km} km door.",
    ),
    "to_you": (
        "Your rider has picked up your food and is on the way to you.",
        "राइडर ने आपका खाना ले लिया है और वह रास्ते में है।",
        "Rider ne aapka khana le liya hai aur woh raaste mein hai.",
    ),
    "to_you_km": (
        "Your rider has picked up your food and is on the way, about {km} km from you.",
        "राइडर ने आपका खाना ले लिया है और वह रास्ते में है, आपसे लगभग {km} किमी दूर।",
        "Rider ne aapka khana le liya hai aur woh raaste mein hai, aapse lagbhag {km} km door.",
    ),
    "no_location": (
        "We have no location from their phone right now.",
        "अभी हमें राइडर के फ़ोन की लोकेशन नहीं मिल रही है।",
        "Abhi humein rider ke phone ki location nahi mil rahi hai.",
    ),
    "last_location": (
        "That is the last position we have: their phone has not sent one for {time}.",
        "यह राइडर की आखिरी लोकेशन है: {time} से उनके फ़ोन से कोई नई लोकेशन नहीं आई है।",
        "Yeh rider ki aakhri location hai: {time} se unke phone se koi nayi location nahi aayi hai.",
    ),
    "delivered": (
        "Your order was delivered {time} ago.",
        "आपका ऑर्डर {time} पहले डिलीवर हो गया था।",
        "Aapka order {time} pehle deliver ho gaya tha.",
    ),
    "yes_delivered": (
        "Yes, your order was delivered {time} ago.",
        "हाँ, आपका ऑर्डर {time} पहले डिलीवर हो गया था।",
        "Haan, aapka order {time} pehle deliver ho gaya tha.",
    ),
    "somebody_took_it_in": (
        "If it is not with you, please check whether somebody took it in for you.",
        "अगर यह आपके पास नहीं है, तो कृपया देख लें कि किसी ने आपके लिए ले तो नहीं लिया।",
        "Agar yeh aapke paas nahi hai, to please dekh lein ki kisi ne aapke liye le to nahi liya.",
    ),
    "cancelled": (
        "This order was cancelled.",
        "यह ऑर्डर रद्द हो गया है।",
        "Yeh order cancel ho gaya hai.",
    ),
    "cancelled_because": (
        "This order was cancelled ({reason}).",
        "यह ऑर्डर रद्द हो गया है ({reason})।",
        "Yeh order cancel ho gaya hai ({reason}).",
    ),
    "we_change_nothing": (
        "All right, we are not changing anything about your order.",
        "ठीक है, हम आपके ऑर्डर में कुछ नहीं बदल रहे हैं।",
        "Theek hai, hum aapke order mein kuch nahi badal rahe hain.",
    ),
    "not_yet": ("No, not yet.", "नहीं, अभी नहीं।", "Nahi, abhi nahi."),
    "not_delivered": ("It has not been delivered.", "यह डिलीवर नहीं हुआ है।", "Yeh deliver nahi hua hai."),
    # ---- when, and why so late
    "arrives": (
        "It should reach you {within}.",
        "यह {within} आप तक पहुँच जाना चाहिए।",
        "Yeh {within} aap tak pahunch jaana chahiye.",
    ),
    "not_late": (
        "It is not late: we promised it {within}.",
        "इसमें देर नहीं हुई है: हमने इसे {within} पहुँचाने का वादा किया है।",
        "Ismein der nahi hui hai: humne ise {within} pahunchane ka vaada kiya hai.",
    ),
    "only_waiting_for_that": (
        "That is the only thing it is waiting for.",
        "बस इसी का इंतज़ार है।",
        "Bas isi ka wait hai.",
    ),
    "was_in_time": (
        "It arrived within the time we promised.",
        "यह वादे के समय के अंदर पहुँच गया था।",
        "Yeh vaade ke time ke andar pahunch gaya tha.",
    ),
    "was_late": (
        "It was delivered {time} later than we promised, and we are sorry about that.",
        "यह वादे से {time} की देरी से पहुँचा, इसके लिए हमें खेद है।",
        "Yeh vaade se {time} ki deri se pahuncha, iske liye humein khed hai.",
    ),
    "is_late": (
        "It is running {time} late, and we are sorry about that.",
        "इसमें {time} की देरी हो रही है, इसके लिए हमें खेद है।",
        "Ismein {time} ki deri ho rahi hai, iske liye humein khed hai.",
    ),
    "may_be_late": (
        "It may arrive later than we promised.",
        "यह वादे के समय से देर से पहुँच सकता है।",
        "Yeh vaade ke time se late pahunch sakta hai.",
    ),
    "main_reason": (
        "Main reason: {reason}.",
        "मुख्य कारण: {reason}।",
        "Wajah: {reason}.",
    ),
    # ---- the search for a rider
    "no_search_yet": (
        "We look for a rider as soon as the food is ready, and it is not ready yet.",
        "खाना तैयार होते ही हम राइडर ढूँढते हैं, और खाना अभी तैयार नहीं है।",
        "Khana ready hote hi hum rider dhoondhte hain, aur khana abhi ready nahi hai.",
    ),
    "no_rider_yet": (
        "There is no rider yet, because the food is not ready.",
        "अभी कोई राइडर नहीं है, क्योंकि खाना तैयार नहीं है।",
        "Abhi koi rider nahi hai, kyunki khana ready nahi hai.",
    ),
    "accepted": (
        "A rider has accepted your order.",
        "एक राइडर ने आपका ऑर्डर स्वीकार कर लिया है।",
        "Ek rider ne aapka order accept kar liya hai.",
    ),
    "accepted_after": (
        "A rider has accepted your order; before that, {others}.",
        "एक राइडर ने आपका ऑर्डर स्वीकार कर लिया है; उससे पहले {others}।",
        "Ek rider ne aapka order accept kar liya hai; usse pehle {others}.",
    ),
    "nobody_accepted": (
        "Your food has been ready at {restaurant} for {time}, and no rider has accepted it yet.",
        "आपका खाना {restaurant} में {time} से तैयार है, और अभी तक किसी राइडर ने इसे स्वीकार नहीं किया है।",
        "Aapka khana {restaurant} mein {time} se ready hai, aur abhi tak kisi rider ne ise accept nahi kiya hai.",
    ),
    "so_far": ("So far {others}.", "अब तक {others}।", "Ab tak {others}."),
    "did_not_answer": ("{n} did not answer in time", "{n} ने समय पर जवाब नहीं दिया", "{n} ne time par jawab nahi diya"),
    "declined": ("{n} declined", "{n} ने मना कर दिया", "{n} ne mana kar diya"),
    "and": ("{one} and {other}", "{one} और {other}", "{one} aur {other}"),
    "asking": (
        "We have asked a rider just now and are waiting for the answer.",
        "हमने अभी एक राइडर से पूछा है और जवाब का इंतज़ार कर रहे हैं।",
        "Humne abhi ek rider se poocha hai aur jawab ka wait kar rahe hain.",
    ),
    "nobody_free": (
        "There was no free rider in range so far; we keep looking.",
        "अब तक आसपास कोई खाली राइडर नहीं मिला; हम ढूँढ रहे हैं।",
        "Ab tak aas-paas koi free rider nahi mila; hum dhoondh rahe hain.",
    ),
    "looking": ("We are looking for one now.", "हम अभी राइडर ढूँढ रहे हैं।", "Hum abhi rider dhoondh rahe hain."),
    "asking_the_next": ("We are asking the next one.", "हम अगले राइडर से पूछ रहे हैं।", "Hum agle rider se pooch rahe hain."),
    # ---- money
    "paid": ("Your payment of {total} went through.", "आपका {total} का भुगतान हो गया है।", "Aapka {total} ka payment ho gaya hai."),
    "paid_too_little": (
        "Your payment did not cover the total of {total}.",
        "आपका भुगतान {total} की कुल रकम से कम था।",
        "Aapka payment {total} ki total rakam se kam tha.",
    ),
    "not_paid": ("Your payment of {total} did not go through.", "आपका {total} का भुगतान नहीं हो पाया।", "Aapka {total} ka payment nahi ho paya."),
    "was_paid": ("Your payment went through.", "आपका भुगतान हो गया था।", "Aapka payment ho gaya tha."),
    "to_be_paid": (
        "The total is {total}, and we have not received the payment yet.",
        "कुल रकम {total} है, और हमें अभी भुगतान नहीं मिला है।",
        "Total rakam {total} hai, aur humein abhi payment nahi mila hai.",
    ),
    "owed": (
        "{amount} is marked as due back to you for this order.",
        "इस ऑर्डर के {amount} आपको वापस मिलने हैं।",
        "Is order ke {amount} aapko wapas milne hain.",
    ),
    "nothing_paid": (
        "We have not received a payment for this order, so there is nothing to pay back.",
        "इस ऑर्डर का कोई भुगतान हमें नहीं मिला है, इसलिए वापस करने के लिए कुछ नहीं है।",
        "Is order ka koi payment humein nahi mila hai, isliye wapas karne ke liye kuch nahi hai.",
    ),
    "payout_day": (
        "I cannot see from here on which day it reaches you.",
        "यहाँ यह नहीं दिखता कि यह रकम किस दिन आप तक पहुँचेगी।",
        "Yahan yeh nahi dikhta ki yeh rakam kis din aap tak pahunchegi.",
    ),
    "only_the_items": (
        "The total is only the price of the items: no fees were added and no discount was taken off.",
        "कुल रकम सिर्फ़ आइटम की कीमत है: न कोई फ़ीस जोड़ी गई है, न कोई छूट घटाई गई है।",
        "Total rakam sirf items ki keemat hai: na koi fees jodi gayi hai, na koi discount ghataya gaya hai.",
    ),
    "nothing_more_to_pay": (
        "There is nothing more to pay, not to the rider either.",
        "अब और कुछ नहीं देना है, राइडर को भी नहीं।",
        "Ab aur kuch nahi dena hai, rider ko bhi nahi.",
    ),
    "no_refund": (
        "There is no refund due on this order.",
        "इस ऑर्डर पर कोई रिफंड बाकी नहीं है।",
        "Is order par koi refund baaki nahi hai.",
    ),
    "can_cancel": (
        "You can still cancel it from the order itself; I cannot do that here.",
        "आप इसे अभी भी अपने ऑर्डर में जाकर रद्द कर सकते हैं; यहाँ से यह नहीं हो सकता।",
        "Aap ise abhi bhi apne order mein jaakar cancel kar sakte hain; yahan se yeh nahi ho sakta.",
    ),
    "money_back": (
        "If you do, the {amount} you paid is due back to you.",
        "रद्द करने पर आपके दिए हुए {amount} आपको वापस मिलेंगे।",
        "Cancel karne par aapke diye hue {amount} aapko wapas milenge.",
    ),
    "cannot_cancel": ("It can no longer be cancelled.", "अब इसे रद्द नहीं किया जा सकता।", "Ab ise cancel nahi kiya ja sakta."),
    "food_is_made": (
        "It can no longer be cancelled by you, because the food is already made.",
        "अब आप इसे रद्द नहीं कर सकते, क्योंकि खाना बन चुका है।",
        "Ab aap ise cancel nahi kar sakte, kyunki khana ban chuka hai.",
    ),
    # ---- after the delivery
    "sorry": ("I am sorry to hear that.", "यह जानकर हमें खेद है।", "Yeh jaankar humein khed hai."),
    "records": (
        "Our records show it was delivered {time} ago, so please check whether somebody took it in for you.",
        "हमारे रिकॉर्ड के अनुसार यह {time} पहले डिलीवर हुआ था, इसलिए कृपया देख लें कि किसी ने आपके लिए ले तो नहीं लिया।",
        "Hamare record ke hisaab se yeh {time} pehle deliver hua tha, isliye please dekh lein ki kisi ne aapke liye le to nahi liya.",
    ),
    "still_missing": (
        "If it is still missing, I cannot trace it or refund it from here: that needs a person from our team.",
        "अगर यह फिर भी न मिले, तो यहाँ से इसे ढूँढना या रिफंड करना मुमकिन नहीं है: इसके लिए हमारी टीम के किसी व्यक्ति की ज़रूरत है।",
        "Agar yeh phir bhi na mile, to yahan se ise dhoondhna ya refund karna mumkin nahi hai: iske liye hamari team ke kisi insaan ki zaroorat hai.",
    ),
    "food_trouble": (  # the same before we know of the delivery: then nothing may sound as if the food were there
        "I cannot see from here what was in the bag, so I cannot put this right or refund it: that needs a person from our team.",
        "यहाँ यह नहीं दिखता कि बैग में क्या था, इसलिए यहाँ से इसे ठीक करना या रिफंड करना मुमकिन नहीं है: इसके लिए हमारी टीम के किसी व्यक्ति की ज़रूरत है।",
        "Yahan yeh nahi dikhta ki bag mein kya tha, isliye yahan se ise theek karna ya refund karna mumkin nahi hai: iske liye hamari "
        "team ke kisi insaan ki zaroorat hai.",
    ),
    "wrong_food": (
        "I can see when an order was delivered but not what was in the bag, so I cannot put this right or refund it from here: "
        "that needs a person from our team.",
        "यहाँ यह दिखता है कि ऑर्डर कब डिलीवर हुआ, पर यह नहीं कि बैग में क्या था, इसलिए यहाँ से इसे ठीक करना या रिफंड करना मुमकिन नहीं है: "
        "इसके लिए हमारी टीम के किसी व्यक्ति की ज़रूरत है।",
        "Yahan yeh dikhta hai ki order kab deliver hua, par yeh nahi ki bag mein kya tha, isliye yahan se ise theek karna ya refund karna "
        "mumkin nahi hai: iske liye hamari team ke kisi insaan ki zaroorat hai.",
    ),
    # ---- what we cannot do from here, and say so
    "cannot_change": (
        "An order cannot be changed once it is placed: not the items, not the address, not the phone number.",
        "ऑर्डर देने के बाद उसमें कुछ बदला नहीं जा सकता: न आइटम, न पता, न फ़ोन नंबर।",
        "Order dene ke baad usmein kuch badla nahi ja sakta: na items, na address, na phone number.",
    ),
    "no_contact": (
        "I cannot call the rider from here, and I do not have their number.",
        "यहाँ से राइडर को फ़ोन करना मुमकिन नहीं है, और उनका नंबर भी यहाँ नहीं है।",
        "Yahan se rider ko phone karna mumkin nahi hai, aur unka number bhi yahan nahi hai.",
    ),
    "rider_trouble": (
        "I can see where a rider is but not what happened there, so I cannot put this right from here: that needs a person from our team.",
        "यहाँ यह दिखता है कि राइडर कहाँ है, पर यह नहीं कि वहाँ क्या हुआ, इसलिए यहाँ से इसे ठीक करना मुमकिन नहीं है: "
        "इसके लिए हमारी टीम के किसी व्यक्ति की ज़रूरत है।",
        "Yahan yeh dikhta hai ki rider kahan hai, par yeh nahi ki wahan kya hua, isliye yahan se ise theek karna mumkin nahi hai: "
        "iske liye hamari team ke kisi insaan ki zaroorat hai.",
    ),
    "no_person": (
        "I am a program, and I cannot connect you to a person from here.",
        "यह एक प्रोग्राम है, और यहाँ से किसी व्यक्ति से बात कराना मुमकिन नहीं है।",
        "Yeh ek program hai, aur yahan se kisi insaan se baat karana mumkin nahi hai.",
    ),
    # ---- everything else
    "items": ("You ordered {items}.", "आपने यह ऑर्डर किया है: {items}।", "Aapne yeh order kiya hai: {items}."),
    "only_this_order": (
        "I can only talk about this one order, not about anybody else's.",
        "यहाँ सिर्फ़ इसी ऑर्डर की जानकारी मिल सकती है, किसी और के ऑर्डर की नहीं।",
        "Yahan sirf isi order ki jaankari mil sakti hai, kisi aur ke order ki nahi.",
    ),
    "welcome": ("Happy to help!", "आपकी मदद करके खुशी हुई!", "Aapki madad karke khushi hui!"),
    "only_orders": (
        "I can only help with this order's status and delivery.",
        "यहाँ सिर्फ़ इस ऑर्डर की स्थिति और डिलीवरी में मदद मिल सकती है।",
        "Yahan sirf is order ke status aur delivery mein madad mil sakti hai.",
    ),
}

# The delay reasons of delays.py, which has the English ones. Two for those that sound different once they are over.
REASONS: dict[str, tuple[str, str]] = {
    "PAYMENT_PENDING": ("भुगतान का इंतज़ार है", "payment ka wait hai"),
    "RESTAURANT_CONFIRMATION_DELAY": ("रेस्टोरेंट ने अभी पुष्टि नहीं की है", "restaurant ne abhi confirm nahi kiya hai"),
    "KITCHEN_DELAY": ("रसोई में सामान्य से ज़्यादा समय लग रहा है", "kitchen mein normal se zyada time lag raha hai"),
    "NO_RIDER_NEARBY": ("रेस्टोरेंट के पास कोई खाली राइडर नहीं है", "restaurant ke paas koi free rider nahi hai"),
    "WAITING_FOR_RIDER_ANSWER": ("एक राइडर से पूछा गया है और जवाब का इंतज़ार है", "ek rider se poocha gaya hai aur jawab ka wait hai"),
    "RIDERS_NOT_ACCEPTING": ("पास के राइडरों ने समय पर स्वीकार नहीं किया", "paas ke riders ne time par accept nahi kiya"),
    "ASSIGNMENT_DELAY": ("राइडर मिलने में ज़्यादा समय लगा", "rider milne mein zyada time laga"),
    "RIDER_OFFLINE": ("राइडर से संपर्क टूट गया है", "rider se contact toot gaya hai"),
    "RIDER_REASSIGNED": ("राइडर बदलना पड़ा", "rider badalna pada"),
    "RIDER_FAR_FROM_RESTAURANT": ("राइडर रेस्टोरेंट से दूर है", "rider restaurant se door hai"),
    "RIDER_STATIONARY": ("राइडर कुछ समय से एक ही जगह पर है", "rider kuch time se ek hi jagah par hai"),
    "SLOW_PICKUP": ("रेस्टोरेंट से खाना लेने में ज़्यादा समय लगा", "restaurant se khana lene mein zyada time laga"),
    "SLOW_TRAFFIC": ("रास्ते में ट्रैफ़िक धीमा है", "raaste mein traffic slow hai"),
    "SLOW_RIDE": ("रास्ते में सामान्य से ज़्यादा समय लगा", "raaste mein normal se zyada time laga"),
    "HIGH_DEMAND": ("अभी बहुत ज़्यादा ऑर्डर हैं", "abhi bahut zyada orders hain"),
    "LONG_DISTANCE": ("डिलीवरी की दूरी ज़्यादा है", "delivery ki doori zyada hai"),
}
PAST_REASONS: dict[str, tuple[str, str]] = {
    "PAYMENT_PENDING": ("भुगतान देर से आया", "payment late aaya"),
    "RESTAURANT_CONFIRMATION_DELAY": ("रेस्टोरेंट ने देर से पुष्टि की", "restaurant ne late confirm kiya"),
    "KITCHEN_DELAY": ("रसोई में सामान्य से ज़्यादा समय लगा", "kitchen mein normal se zyada time laga"),
    "NO_RIDER_NEARBY": ("शुरू में रेस्टोरेंट के पास कोई खाली राइडर नहीं था", "shuru mein restaurant ke paas koi free rider nahi tha"),
    "HIGH_DEMAND": ("उस समय बहुत ज़्यादा ऑर्डर थे", "us time bahut zyada orders the"),
}

_TIMES = {  # how many of a unit: less than one, one, more
    "minutes": (
        ("less than a minute", "एक मिनट से कम समय", "ek minute se kam time"),
        ("about a minute", "लगभग एक मिनट", "lagbhag ek minute"),
        ("about {n} minutes", "लगभग {n} मिनट", "lagbhag {n} minute"),
    ),
    "hours": (None, None, ("about {n} hours", "लगभग {n} घंटे", "lagbhag {n} ghante")),
    "days": (None, None, ("about {n} days", "लगभग {n} दिन", "lagbhag {n} din")),
}
_WITHIN = ("in {time}", "{time} में", "{time} mein")


class Voice:
    """Says things in one language: say("cooking", restaurant="Dosa Corner")."""

    def __init__(self, language: str = ENGLISH) -> None:
        self.language, self._column = language, LANGUAGES.index(language)

    def __call__(self, sentence: str, **facts: object) -> str:
        return SENTENCES[sentence][self._column].format(**facts)

    def _time(self, n: int, unit: str) -> str:
        return _TIMES[unit][min(max(n, 0), 2)][self._column].format(n=n)

    def minutes(self, minutes: int) -> str:
        return self._time(minutes, "minutes")

    def within(self, minutes: int) -> str:
        return _WITHIN[self._column].format(time=self.minutes(max(1, minutes)))

    def how_long(self, seconds: float) -> str:
        """As a customer would say it: "about 5 minutes", "about 3 hours"."""
        minutes = int(seconds // 60)
        size, unit = next((s, u) for s, u in ((1440, "days"), (60, "hours"), (1, "minutes")) if minutes >= 2 * s or s == 1)
        return self._time(round(minutes / size), unit)

    def money(self, amount: float, currency: str) -> str:
        return f"₹{amount:.2f}" if currency == "INR" and self.language != ENGLISH else f"{amount:.2f} {currency}"

    def reason(self, reason: dict) -> str:
        """A delay reason as support tools show it. The English one comes with its evidence."""
        if self.language == ENGLISH:
            return f"{_inside(reason['reason'])} ({_inside(reason['evidence'])})"
        past = PAST_REASONS.get(reason["code"]) if reason["resolved"] else None
        return (past or REASONS[reason["code"]])[self._column - 1]


def _inside(sentence: str) -> str:
    """With a small first letter, to stand inside another sentence. But leave "GPS" alone."""
    return sentence if sentence[:2].isupper() else sentence[:1].lower() + sentence[1:]


# ---------- which language is this? ----------


def plain(text: str) -> str:
    """One spelling for what can be typed in several: "कहाँ" and "कहां", "ख़राब" and "खराब", ’ and '."""
    text = unicodedata.normalize("NFD", text).replace("’", "'")
    return text.replace("\u093c", "").replace("\u0901", "\u0902").replace("\u200c", "").replace("\u200d", "")


# Words that make a sentence Hindi. Not those that English has as well ("do", "main", "the", "mile", "a mere minute").
_HINGLISH = re.compile(
    r"\b(mer[ai]|mujhe|hume|humein|hamara|aapka|kaha|kahaa?n|kidhar|kab|kyu|kyun|kyon|kya|kaun|kaise|kitn[aei]|hai|hain|tha|thi|na?hi+n?|nhi|abhi|"
    r"khana|pais[ae]|[wv]aa?pas|chahiye|kar|karo|karna|karke|kardo|mil(a|i|ega|egi|enge)|aa(ya|yi|yega|yegi|gaya|gayi)|ayega|gay[ai]|hua|hui|"
    r"raha|rahi|rahe|der|deri|lagega|lagegi|jaldi|bhejo|batao|shukriya|dhanya[vw]aa?d|namaste|thand[aie]|kharab|galat|kisi|koi)\b",
    re.I,
)


def language_of(question: str) -> str:
    if re.search(r"[\u0900-\u097f]", question):
        return HINDI
    return HINGLISH if _HINGLISH.search(question) else ENGLISH
