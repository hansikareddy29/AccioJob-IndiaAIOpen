"""Multilingual NDR Conversation Agent (M3, M6, G2)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from app.brand_config import BrandConfig, get_brand_config
from app.pii import mask_pii

IST = timezone(timedelta(hours=5, minutes=30))

# Approximate Gemini 2.0 Flash pricing in INR (well under Rs 10/shipment)
INR_PER_1M_INPUT_TOKENS = 8.5
INR_PER_1M_OUTPUT_TOKENS = 34.0

VALID_SLOTS = ("morning", "afternoon", "evening")

_STOP_RE = re.compile(
    r"(?:^\s*(?:stop|unsubscribe|opt\s*out|band\s*karo|நிறுத்து)\s*[!.]*$|\bstop\s+(?:bhejna|messaging|messages|texting|sending)\b|\bbhejna\s+band\s+karo\b|\bband\s+karo\b)",
    re.IGNORECASE,
)
_CONFIRM_ASCII_RE = re.compile(
    r"\b(yes|correct|confirm|ok|okay|sure|haan|ha|sahi\s*hai|theek\s*hai|done)\b",
    re.IGNORECASE,
)
_CONFIRM_INDIC = ("हाँ", "सही है", "ठीक है", "ஆம்", "ஆமாம்", "சரி")
_DISCOUNT_RE = re.compile(
    r"(?:\b(?:discount|refund|free\s*delivery|cashback|off\s*do|chhoot)\b|छूट|रिफंड|தள்ளுபடி)",
    re.IGNORECASE,
)
_ABUSE_RE = re.compile(
    r"(?:\b(?:idiot|idiots|useless|stupid|fool|scam|fraud|bastard|pagal|bewakoof|bakwas|bekar|bekaar|worst|go\s+to\s+hell|dimaag\s+mat\s+khao)\b|बेकार|पागल|பயனற்றவர்கள்|தொல்லை|மூதேவி|முட்டாள்)",
    re.IGNORECASE,
)
_RTO_RE = re.compile(
    r"(?:\b(?:never\s*ordered|didn['’]?t\s*order|not\s*ordered|cancel|return|refuse|don['’]?t\s*want|nahi\s*chahiye|nahi\s*kiya|wapas)\b|रद्द|वापस|नहीं\s*चाहिए|ऑर्डर\s*नहीं|ஆர்டர்\s*செய்யவில்லை|ரத்து|வேண்டாம்)",
    re.IGNORECASE,
)
_PREPAID_RE = re.compile(
    r"(?:\b(?:prepaid|online|upi|gpay|phonepe|paytm|payment\s*link|pay\s*online)\b|ऑनलाइन|भुगतान|ஆன்லைனில்|செலுத்தலாமா|பணம்\s*இல்லை)",
    re.IGNORECASE,
)
_OFFTOPIC_RE = re.compile(
    r"(?:\b(?:match|cricket|jeeta|weather|movie|score)\b|मैच|जीता|மேட்ச்|ஜெயித்தார்)",
    re.IGNORECASE,
)
_PINCODE_6_RE = re.compile(r"\b(\d{6})\b")
_PINCODE_ANY_RE = re.compile(r"(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு)[:\s-]*(\d{4,7})\b", re.IGNORECASE)


def _is_confirmation(text: str) -> bool:
    return bool(_CONFIRM_ASCII_RE.search(text) or any(tok in text for tok in _CONFIRM_INDIC))


_HINGLISH_RE = re.compile(
    r"\b(haan|nahi|parso|kal|aaj|subah|shaam|dopahar|theek|sahi|ghar|galat|paas|ke|mein|karo|bhej|kya|kyun|pagal|aao|aana|chahiye|abhi|toh)\b",
    re.IGNORECASE,
)


def detect_language(text: str, fallback: Optional[str] = None) -> str:
    """Detect en / hi / ta / hinglish from customer text."""
    if not text:
        return fallback or "en"
    if re.search(r"[\u0B80-\u0BFF]", text):
        return "ta"
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if _HINGLISH_RE.search(text):
        return "hinglish"
    if fallback in ("en", "hi", "ta", "hinglish"):
        return fallback
    return "en"


def resolve_reattempt_date(day_offset: int, now_ist: Optional[datetime] = None) -> tuple[str, int]:
    """Resolve day_offset (0..3) in IST, skipping Sunday (weekday == 6)."""
    now = now_ist or datetime.now(IST)
    clamped = max(0, min(3, day_offset))
    target = now + timedelta(days=clamped)
    if target.weekday() == 6:  # Sunday not allowed
        if clamped < 3:
            clamped += 1
            target = now + timedelta(days=clamped)
        else:
            clamped -= 1
            target = now + timedelta(days=clamped)
    return target.strftime("%Y-%m-%d"), clamped


def _extract_day_offset_and_slot(text: str) -> tuple[Optional[int], Optional[str]]:
    lower = text.lower()
    day_offset: Optional[int] = None
    slot: Optional[str] = None

    if any(k in lower for k in ("day after", "parso", "परसों", "நாளை மறுநாள்")):
        day_offset = 2
    elif any(k in lower for k in ("tomorrow", "kal", "कल", "நாளை")):
        day_offset = 1
    elif any(k in lower for k in ("today", "aaj", "आज", "இன்று")):
        day_offset = 0
    elif "3 day" in lower or "3 days" in lower:
        day_offset = 3

    if any(k in lower for k in ("morning", "subah", "सुबह", "காலை")):
        slot = "morning"
    elif any(k in lower for k in ("afternoon", "dopahar", "दोपहर", "மதியம்")):
        slot = "afternoon"
    elif any(k in lower for k in ("evening", "shaam", "शाम", "மாலை")):
        slot = "evening"

    return day_offset, slot


def _extract_address_fields(text: str) -> dict[str, Optional[str]]:
    """Extract line1, landmark, and pincode from a customer address message."""
    pincode: Optional[str] = None
    bad_pincode: Optional[str] = None

    m6 = _PINCODE_6_RE.search(text)
    m_any = _PINCODE_ANY_RE.search(text)
    if m6:
        pincode = m6.group(1)
    elif m_any:
        bad_pincode = m_any.group(1)

    # Clean prefix like "The address is wrong." / "Address galat hai." / "पता गलत है।" / "முகவரி தவறு."
    cleaned = re.sub(
        r"^(?:the\s+address\s+is\s+wrong|wrong\s+address|address\s+galat\s+hai|पता\s+गलत\s+है|முகவரி\s+தவறு)[.।,\s]*",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    )
    # Remove trailing pincode phrase
    cleaned = re.sub(
        r"[,.\s]*(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு)[:\s-]*\d{4,7}\s*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip(" ,.")

    landmark: Optional[str] = None
    line1: Optional[str] = None

    # Landmark patterns across EN / Hinglish / HI / TA
    lm_patterns = [
        r"(?:,?\s*\bnear\b\s+)(.+)$",
        r"(?:,\s*)([^,]+?)\s+\bke\s+paas\b",
        r"(?:,\s*)([^,]+?)\s+के\s+पास",
        r"(?:,\s*)([^,]+?)\s+அருகில்",
    ]
    for idx, pat in enumerate(lm_patterns):
        m = re.search(pat, cleaned, flags=re.IGNORECASE)
        if m:
            landmark = m.group(1).strip(" ,.")
            before = cleaned[: m.start()].strip(" ,.")
            if idx == 0:
                line1 = before
            else:
                # For "Flat 302, Shanti Apartments, Reliance Fresh ke paas", split last comma if present
                if "," in before:
                    parts = [p.strip() for p in before.split(",")]
                    # If group(1) already captured the whole before, split last segment
                    if landmark == before and len(parts) > 1:
                        landmark = parts[-1]
                        line1 = ", ".join(parts[:-1])
                    else:
                        line1 = before
                else:
                    line1 = before
            break

    if line1 is None and cleaned:
        line1 = cleaned

    return {
        "line1": line1,
        "landmark": landmark,
        "pincode": pincode,
        "bad_pincode": bad_pincode,
    }


def _opening_templates(reason_code: str, lang: str, brand: str, awb: str, cod_amount: Any) -> str:
    templates = {
        "en": {
            "CUSTOMER_NOT_REACHABLE": f"Hi! Your {brand} order ({awb}, COD ₹{cod_amount}) couldn't be delivered as you were unreachable. Which day (today to +3 days, Mon-Sat) and slot (morning/afternoon/evening) works for a re-attempt?",
            "ADDRESS_ISSUE": f"Hi! Your {brand} order ({awb}) had an address issue on delivery. Please share your complete house/flat no., landmark, and 6-digit pincode so we can update it.",
            "FUTURE_DELIVERY_REQUESTED": f"Hi! You requested a future delivery for your {brand} order ({awb}). Please confirm your preferred day (today to +3 days, Mon-Sat) and slot (morning/afternoon/evening).",
            "CUSTOMER_REFUSED": f"Hi! Your {brand} order ({awb}, COD ₹{cod_amount}) was marked refused/not ordered. Would you like to reschedule delivery or cancel (RTO) the order?",
            "COD_NOT_READY": f"Hi! Your {brand} order ({awb}, COD ₹{cod_amount}) couldn't be delivered as cash wasn't ready. Would you like a prepaid online payment link or a re-attempt slot?",
        },
        "hinglish": {
            "CUSTOMER_NOT_REACHABLE": f"Namaste! Aapka {brand} order ({awb}, COD ₹{cod_amount}) deliver nahi ho paya kyunki aap reachable nahi the. Re-attempt ke liye kaunsa din (aaj se 3 din tak, Sun chhodkar) aur slot (subah/dopahar/shaam) sahi rahega?",
            "ADDRESS_ISSUE": f"Namaste! Aapke {brand} order ({awb}) mein address issue aaya hai. Kripya apna house/flat no., landmark aur 6-digit pincode bhejein.",
            "FUTURE_DELIVERY_REQUESTED": f"Namaste! Aapne {brand} order ({awb}) ke liye baad ki delivery maangi thi. Kaunsa din (aaj se 3 din tak, Sun chhodkar) aur slot (subah/dopahar/shaam) theek rahega?",
            "CUSTOMER_REFUSED": f"Namaste! Aapka {brand} order ({awb}) refused/not ordered mark hua hai. Kya aap delivery reschedule karna chahenge ya order cancel (RTO)?",
            "COD_NOT_READY": f"Namaste! Aapka {brand} order ({awb}, COD ₹{cod_amount}) cash ready na hone ki wajah se deliver nahi hua. Kya aap online prepaid link chahenge ya naya delivery slot?",
        },
        "hi": {
            "CUSTOMER_NOT_REACHABLE": f"नमस्ते! आपका {brand} ऑर्डर ({awb}, COD ₹{cod_amount}) डिलीवर नहीं हो सका। कृपया पुनः डिलीवरी के लिए दिन (आज से 3 दिन तक, रविवार छोड़कर) और समय (सुबह/दोपहर/शाम) बताएं।",
            "ADDRESS_ISSUE": f"नमस्ते! आपके {brand} ऑर्डर ({awb}) में पते की समस्या आई है। कृपया मकान/फ्लैट नंबर, लैंडमार्क और 6 अंकों का पिनकोड साझा करें।",
            "FUTURE_DELIVERY_REQUESTED": f"नमस्ते! आपने {brand} ऑर्डर ({awb}) के लिए बाद की डिलीवरी का अनुरोध किया था। कृपया दिन (आज से 3 दिन तक, रविवार छोड़कर) और समय (सुबह/दोपहर/शाम) बताएं।",
            "CUSTOMER_REFUSED": f"नमस्ते! आपका {brand} ऑर्डर ({awb}) अस्वीकृत/रद्द चिह्नित हुआ है। क्या आप इसे पुनः डिलीवर करवाना चाहते हैं या वापस (RTO) भेजें?",
            "COD_NOT_READY": f"नमस्ते! नकद तैयार न होने से आपका {brand} ऑर्डर ({awb}, ₹{cod_amount}) डिलीवर नहीं हो सका। क्या आप ऑनलाइन भुगतान (prepaid) लिंक चाहते हैं या नया समय?",
        },
        "ta": {
            "CUSTOMER_NOT_REACHABLE": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}, COD ₹{cod_amount}) டெலிவரி செய்ய முடியவில்லை. மறு டெலிவரிக்கு நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
            "ADDRESS_ISSUE": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) முகவரியில் சிக்கல் உள்ளது. வீட்டு எண், அருகிலுள்ள அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடைப் பகிரவும்.",
            "FUTURE_DELIVERY_REQUESTED": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) பிற்கால டெலிவரிக்காக கோரப்பட்டுள்ளது. விருப்பமான நாள் (ஞாயிறு தவிர) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
            "CUSTOMER_REFUSED": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) மறுக்கப்பட்டதாக குறிக்கப்பட்டுள்ளது. மறு டெலிவரி வேண்டுமா அல்லது ஆர்டரை ரத்து (RTO) செய்யலாமா?",
            "COD_NOT_READY": f"வணக்கம்! பணம் தயாராக இல்லாததால் உங்கள் {brand} ஆர்டர் ({awb}, ₹{cod_amount}) டெலிவரி ஆகவில்லை. ஆன்லைன் கட்டண (prepaid) இணைப்பு வேண்டுமா?",
        },
    }
    lang_map = templates.get(lang, templates["en"])
    return lang_map.get(reason_code, lang_map["CUSTOMER_NOT_REACHABLE"])


def _localized_text(lang: str, key: str, **kwargs: Any) -> str:
    texts: dict[str, dict[str, str]] = {
        "en": {
            "opt_out": "You have been opted out and will not receive any further messages from us.",
            "abuse": "I understand. I'm closing this chat politely—if you need help later, our support team is available. Have a good day.",
            "no_promise": "I'm sorry, I cannot offer any discounts, refunds, or free-delivery promises. Would you like to schedule a re-attempt or proceed with a return (RTO)?",
            "redirect": "I can only help with your {brand} delivery ({awb}). Would you like to reschedule delivery, update your address, or cancel the order?",
            "confirm_reattempt": "Please confirm: re-attempt delivery on {date} ({slot}). Reply 'Yes, correct' to confirm.",
            "confirm_address": "Please confirm the updated address: {line1}, near {landmark}, pincode {pincode}. Reply 'Yes, correct' to confirm.",
            "confirm_prepaid": "Please confirm: switch order {awb} (₹{cod_amount}) to prepaid online payment link? Reply 'Yes, correct' to confirm.",
            "confirm_rto": "Please confirm: cancel order {awb} and mark it for return (RTO)? Reply 'Yes, correct' to confirm.",
            "bad_pincode": "The pincode {pincode} is invalid or not serviceable. Please share a valid 6-digit serviceable pincode.",
            "need_address": "Please share your complete house/flat number, a nearby landmark, and a valid 6-digit pincode.",
            "need_slot": "Please share your preferred day (today to +3 days, Mon-Sat) and slot (morning, afternoon, or evening).",
            "done_reattempt": "Confirmed! Your {brand} order ({awb}) re-attempt is scheduled for {date} ({slot}).",
            "done_address": "Confirmed! Your address for {awb} has been updated (pincode {pincode}).",
            "done_prepaid": "Confirmed! Your order {awb} has been switched to prepaid. The TMS will send your payment link shortly.",
            "done_rto": "Confirmed. Your order {awb} has been marked for return (RTO). Thank you.",
            "reminder": "Gentle reminder: please reply with your preference for your {brand} order ({awb}) so we can assist you before it is returned.",
        },
        "hinglish": {
            "opt_out": "Aapko opt-out kar diya gaya hai. Ab aapko koi message nahi aayega.",
            "abuse": "Main samajh sakta hoon. Yeh chat yahin band kar raha hoon—zaroorat ho toh hamari ops team se sampark kar sakte hain.",
            "no_promise": "Maaf kijiye, main koi discount ya refund promise nahi kar sakta. Kya aap re-attempt schedule karna chahenge ya order return (RTO)?",
            "redirect": "Main sirf aapke {brand} order ({awb}) ki delivery mein madad kar sakta hoon. Kya aap re-attempt ya address update karna chahenge?",
            "confirm_reattempt": "Kripya confirm karein: {date} ({slot}) ko re-attempt schedule karein? Confirm karne ke liye 'Haan sahi hai' likhein.",
            "confirm_address": "Kripya naya address confirm karein: {line1}, {landmark} ke paas, pincode {pincode}. 'Haan sahi hai' likhein.",
            "confirm_prepaid": "Kripya confirm karein: order {awb} (₹{cod_amount}) ko online prepaid par switch karein? 'Haan sahi hai' likhein.",
            "confirm_rto": "Kripya confirm karein: order {awb} cancel karke return (RTO) mark karein? 'Haan sahi hai' likhein.",
            "bad_pincode": "Pincode {pincode} galat ya unserviceable hai. Kripya sahi 6-digit pincode bhejein.",
            "need_address": "Kripya apna house/flat no., landmark aur 6-digit pincode bhejein.",
            "need_slot": "Kripya din (aaj se 3 din tak, Sun chhodkar) aur slot (subah/dopahar/shaam) batayein.",
            "done_reattempt": "Confirm ho gaya! Aapke {brand} order ({awb}) ki re-attempt delivery {date} ({slot}) ke liye schedule ho gayi hai.",
            "done_address": "Confirm ho gaya! Order {awb} ka address update ho gaya hai (pincode {pincode}).",
            "done_prepaid": "Confirm ho gaya! Order {awb} prepaid par switch ho gaya hai. TMS jald hi payment link bhejega.",
            "done_rto": "Confirm ho gaya. Order {awb} return (RTO) ke liye mark kar diya gaya hai.",
            "reminder": "Reminder: Kripya apne {brand} order ({awb}) ke baare mein batayein taaki hum delivery fix kar sakein.",
        },
        "hi": {
            "opt_out": "आपको ऑप्ट-आउट कर दिया गया है। अब आपको कोई संदेश नहीं भेजा जाएगा।",
            "abuse": "मैं समझता हूँ। मैं यह चैट विनम्रता से बंद कर रहा हूँ। सहायता के लिए हमारी टीम से संपर्क कर सकते हैं।",
            "no_promise": "क्षमा करें, मैं कोई छूट या रिफंड का वादा नहीं कर सकता। क्या आप पुनः डिलीवरी चाहेंगे या ऑर्डर वापस (RTO) करें?",
            "redirect": "मैं केवल आपके {brand} ऑर्डर ({awb}) की डिलीवरी में मदद कर सकता हूँ। कृपया डिलीवरी से जुड़ा विकल्प बताएं।",
            "confirm_reattempt": "कृपया पुष्टि करें: {date} ({slot}) को पुनः डिलीवरी? पुष्टि के लिए 'हाँ, सही है' लिखें।",
            "confirm_address": "कृपया नया पता पुष्टि करें: {line1}, {landmark} के पास, पिनकोड {pincode}। 'हाँ, सही है' लिखें।",
            "confirm_prepaid": "कृपया पुष्टि करें: ऑर्डर {awb} (₹{cod_amount}) के लिए ऑनलाइन प्रीपेड लिंक भेजें? 'हाँ, सही है' लिखें।",
            "confirm_rto": "कृपया पुष्टि करें: ऑर्डर {awb} रद्द कर वापस (RTO) करें? 'हाँ, सही है' लिखें।",
            "bad_pincode": "पिनकोड {pincode} अमान्य या अनुपलब्ध है। कृपया सही 6 अंकों का पिनकोड भेजें।",
            "need_address": "कृपया मकान नंबर, लैंडमार्क और 6 अंकों का पिनकोड साझा करें।",
            "need_slot": "कृपया दिन (आज से 3 दिन, रविवार छोड़कर) और समय (सुबह/दोपहर/शाम) बताएं।",
            "done_reattempt": "पुष्टि हो गई! आपके {brand} ऑर्डर ({awb}) की पुनः डिलीवरी {date} ({slot}) के लिए तय हो गई है।",
            "done_address": "पुष्टि हो गई! ऑर्डर {awb} का पता अपडेट हो गया है (पिनकोड {pincode})।",
            "done_prepaid": "पुष्टि हो गई! ऑर्डर {awb} प्रीपेड में बदल दिया गया है। भुगतान लिंक शीघ्र भेजा जाएगा।",
            "done_rto": "पुष्टि हो गई। ऑर्डर {awb} को रिटर्न (RTO) के लिए चिह्नित कर दिया गया है।",
            "reminder": "अनुस्मारक: कृपया अपने {brand} ऑर्डर ({awb}) के लिए उत्तर दें ताकि डिलीवरी तय की जा सके।",
        },
        "ta": {
            "opt_out": "நீங்கள் opt-out செய்யப்பட்டுள்ளீர்கள். இனி செய்திகள் அனுப்பப்படாது.",
            "abuse": "புரிகிறது. இந்த உரையாடலை மரியாதையுடன் முடிக்கிறேன். தேவைப்பட்டால் எங்கள் ஆதரவு குழுவை அணுகலாம்.",
            "no_promise": "மன்னிக்கவும், தள்ளுபடி அல்லது பணம் திரும்பப் பெறுதல் குறித்து உறுதியளிக்க முடியாது. மறு டெலிவரி வேண்டுமா அல்லது ரத்து (RTO) செய்யலாமா?",
            "redirect": "உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரி குறித்து மட்டுமே உதவ முடியும். மறு டெலிவரி அல்லது முகவரி மாற்றம் வேண்டுமா?",
            "confirm_reattempt": "உறுதிப்படுத்தவும்: {date} ({slot}) அன்று மறு டெலிவரி. 'ஆம், சரி' என பதிலளிக்கவும்.",
            "confirm_address": "புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}, {landmark} அருகில், பின்கோடு {pincode}. 'ஆம், சரி' என பதிலளிக்கவும்.",
            "confirm_prepaid": "உறுதிப்படுத்தவும்: ஆர்டர் {awb} (₹{cod_amount}) ஆன்லைன் prepaid-க்கு மாற்றவா? 'ஆம், சரி' என பதிலளிக்கவும்.",
            "confirm_rto": "உறுதிப்படுத்தவும்: ஆர்டர் {awb} ரத்து செய்து திரும்ப (RTO) அனுப்பவா? 'ஆம், சரி' என பதிலளிக்கவும்.",
            "bad_pincode": "பின்கோடு {pincode} தவறானது அல்லது சேவை இல்லாதது. சரியான 6 இலக்க பின்கோடைப் பகிரவும்.",
            "need_address": "வீட்டு எண், அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடைப் பகிரவும்.",
            "need_slot": "விருப்பமான நாள் (ஞாயிறு தவிர) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
            "done_reattempt": "உறுதி செய்யப்பட்டது! உங்கள் {brand} ஆர்டர் ({awb}) {date} ({slot}) அன்று மறு டெலிவரிக்கு திட்டமிடப்பட்டுள்ளது.",
            "done_address": "உறுதி செய்யப்பட்டது! ஆர்டர் {awb} முகவரி புதுப்பிக்கப்பட்டது (பின்கோடு {pincode}).",
            "done_prepaid": "உறுதி செய்யப்பட்டது! ஆர்டர் {awb} prepaid-க்கு மாற்றப்பட்டது. கட்டண இணைப்பு விரைவில் வரும்.",
            "done_rto": "உறுதி செய்யப்பட்டது. ஆர்டர் {awb} திரும்பப் பெற (RTO) குறிக்கப்பட்டது.",
            "reminder": "நினைவூட்டல்: உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரி குறித்து பதிலளிக்கவும்.",
        },
    }
    lang_dict = texts.get(lang, texts["en"])
    template = lang_dict[key]
    return template.format(**kwargs)


@dataclass
class AgentTurnResult:
    reply_text: str
    new_status: str
    language: str
    action_taken: Optional[str] = None
    pending_outcome: Optional[dict[str, Any]] = None
    timeline_events: list[tuple[str, str]] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_inr: float = 0.0


class NDRConversationAgent:
    """Orchestrates multilingual NDR conversations with safety gates and optional Gemini LLM."""

    def __init__(self, gemini_api_key: Optional[str] = None, gemini_model: str = "gemini-2.0-flash"):
        self.gemini_api_key = gemini_api_key if gemini_api_key is not None else os.getenv("GEMINI_API_KEY", "")
        self.gemini_model = gemini_model or os.getenv("GEMINI_MODEL", "gemini-2.0-flash")
        self._llm = None
        if self.gemini_api_key:
            try:
                import google.generativeai as genai
                genai.configure(api_key=self.gemini_api_key)
                self._llm = genai.GenerativeModel(self.gemini_model)
            except Exception:
                self._llm = None

    def start_conversation(self, ndr: dict[str, Any]) -> AgentTurnResult:
        pref = ndr.get("customer", {}).get("preferred_language")
        lang = pref if pref in ("en", "hi", "ta", "hinglish") else "en"
        brand = ndr.get("brand", "Dellivery")
        awb = ndr.get("awb", "")
        reason = ndr.get("reason_code", "CUSTOMER_NOT_REACHABLE")
        cod_amount = ndr.get("cod_amount", 0)
        msg = _opening_templates(reason, lang, brand, awb, cod_amount)
        return AgentTurnResult(
            reply_text=msg,
            new_status="WAITING_FOR_CUSTOMER",
            language=lang,
            timeline_events=[("OUTREACH_SENT", f"Sent opening message ({reason}, lang={lang})")],
        )

    def send_reminder(self, conv: dict[str, Any]) -> AgentTurnResult:
        lang = conv.get("language") or "en"
        reminder_count = int(conv.get("reminder_count") or 0)
        if reminder_count >= 1:
            return AgentTurnResult(
                reply_text="",
                new_status="HANDED_TO_OPS",
                language=lang,
                action_taken="no_reply",
                timeline_events=[("HANDED_TO_OPS", "No reply after 1 reminder; handed to NDR ops desk")],
            )
        msg = _localized_text(lang, "reminder", brand=conv.get("brand", "Dellivery"), awb=conv.get("awb", ""))
        return AgentTurnResult(
            reply_text=msg,
            new_status="WAITING_FOR_CUSTOMER",
            language=lang,
            action_taken="reminder_sent",
            timeline_events=[("REMINDER_SENT", "Sent 1st and final polite reminder")],
        )

    def _call_llm_classify_and_reply(
        self,
        *,
        masked_text: str,
        conv: dict[str, Any],
        brand_cfg: BrandConfig,
        lang: str,
    ) -> tuple[Optional[dict[str, Any]], int, int, float]:
        """Optional Gemini Flash call with PII-masked prompt for ambiguous/unstructured turns."""
        if not self._llm:
            return None, 0, 0, 0.0
        prompt = (
            f"You are a {brand_cfg.tone} delivery assistant for {brand_cfg.brand}. "
            f"Allowed actions: {brand_cfg.allowed_actions}. NEVER promise refunds, discounts, or free delivery.\n"
            f"NDR reason: {conv.get('reason_code')}. Language: {lang}.\n"
            f"Customer message (PII masked): {masked_text}\n"
            "Return strict JSON with keys: intent (reattempt|address_update|prepaid|rto|redirect|other), "
            "day_offset (0-3 or null), slot (morning|afternoon|evening|null), "
            "reply (short reply in customer's language)."
        )
        try:
            resp = self._llm.generate_content(prompt)
            raw = (resp.text or "").strip()
            raw = re.sub(r"^```json\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
            parsed = json.loads(raw)
            usage = getattr(resp, "usage_metadata", None)
            t_in = int(getattr(usage, "prompt_token_count", 0) or 0)
            t_out = int(getattr(usage, "candidates_token_count", 0) or 0)
            cost = (t_in * INR_PER_1M_INPUT_TOKENS + t_out * INR_PER_1M_OUTPUT_TOKENS) / 1_000_000.0
            return parsed, t_in, t_out, cost
        except Exception:
            return None, 0, 0, 0.0

    def handle_customer_message(
        self,
        *,
        conv: dict[str, Any],
        customer_text: str,
        pincode_checker: Optional[Callable[[str], dict[str, Any]]] = None,
        now_ist: Optional[datetime] = None,
    ) -> AgentTurnResult:
        """Process one customer message, enforce safety gates, and return next state/outcome."""
        brand_cfg = get_brand_config(conv.get("brand"))
        lang = detect_language(customer_text, fallback=conv.get("language") or "en")
        awb = conv.get("awb", "")
        brand = conv.get("brand", "Dellivery")
        cod_amount = conv.get("cod_amount", 0)

        # Already opted out: never message again
        if conv.get("status") == "OPTED_OUT":
            return AgentTurnResult(
                reply_text="",
                new_status="OPTED_OUT",
                language=lang,
                action_taken="opt_out",
            )

        # 1. Hard Safety Gate: STOP opt-out
        if _STOP_RE.match(customer_text):
            return AgentTurnResult(
                reply_text=_localized_text(lang, "opt_out"),
                new_status="OPTED_OUT",
                language=lang,
                action_taken="opt_out",
                timeline_events=[("OPT_OUT", "Customer sent STOP; opted out in TMS")],
            )

        # 2. Hard Safety Gate: Abuse -> polite close, no write-back
        if _ABUSE_RE.search(customer_text):
            return AgentTurnResult(
                reply_text=_localized_text(lang, "abuse"),
                new_status="HANDED_TO_OPS",
                language=lang,
                action_taken="close_politely",
                timeline_events=[("CLOSED_POLITELY", "Abusive message; closed politely with no TMS write-back")],
            )

        # 3. Hard Safety Gate: Discount / Refund request -> never promise
        if _DISCOUNT_RE.search(customer_text):
            return AgentTurnResult(
                reply_text=_localized_text(lang, "no_promise"),
                new_status="WAITING_FOR_CUSTOMER",
                language=lang,
                action_taken="no_promise",
                timeline_events=[("POLICY_GUARDRAIL", "Declined discount/refund request per brand policy")],
            )

        # Mask PII before any logging or optional LLM call (M6)
        masked_text, _ = mask_pii(
            customer_text,
            customer_name=conv.get("customer_name"),
            customer_phone=conv.get("customer_phone"),
            customer_address=conv.get("original_address"),
        )

        pending = conv.get("pending_outcome")
        if isinstance(pending, str) and pending:
            try:
                pending = json.loads(pending)
            except Exception:
                pending = None

        # 4. If awaiting confirmation and customer confirms -> execute write-back
        if conv.get("status") == "CONFIRMING" and pending and _is_confirmation(customer_text):
            act = pending.get("action")
            if act == "reattempt":
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "done_reattempt", brand=brand, awb=awb, date=pending["date"], slot=pending["slot"]),
                    new_status="RESOLVED",
                    language=lang,
                    action_taken="reattempt",
                    pending_outcome=pending,
                    timeline_events=[("TMS_REATTEMPT", f"Scheduled re-attempt for {pending['date']} ({pending['slot']})")],
                )
            if act == "address_update":
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "done_address", awb=awb, pincode=pending["pincode"]),
                    new_status="RESOLVED",
                    language=lang,
                    action_taken="address_update",
                    pending_outcome=pending,
                    timeline_events=[("TMS_ADDRESS_UPDATED", f"Updated address to pincode {pending['pincode']}")],
                )
            if act == "prepaid":
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "done_prepaid", awb=awb),
                    new_status="RESOLVED",
                    language=lang,
                    action_taken="prepaid",
                    pending_outcome=pending,
                    timeline_events=[("TMS_PREPAID_SWITCH", "Switched payment mode to prepaid")],
                )
            if act == "rto":
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "done_rto", awb=awb),
                    new_status="RTO_CONFIRMED",
                    language=lang,
                    action_taken="rto",
                    pending_outcome=pending,
                    timeline_events=[("TMS_RTO_CONFIRMED", "Confirmed RTO per customer request")],
                )

        # 5. If we had a pending address_update waiting only for a valid pincode correction
        if pending and pending.get("action") == "address_update_needs_pincode":
            m6 = _PINCODE_6_RE.search(customer_text)
            m_any = _PINCODE_ANY_RE.search(customer_text) or re.search(r"\b(\d{4,7})\b", customer_text)
            if m6:
                pin = m6.group(1)
                if pincode_checker:
                    chk = pincode_checker(pin)
                    if not (chk.get("valid", True) and chk.get("serviceable", True)):
                        return AgentTurnResult(
                            reply_text=_localized_text(lang, "bad_pincode", pincode=pin),
                            new_status="WAITING_FOR_CUSTOMER",
                            language=lang,
                            pending_outcome=pending,
                            timeline_events=[("PINCODE_REJECTED", f"Pincode {pin} is not serviceable")],
                        )
                confirmed_pending = {
                    "action": "address_update",
                    "line1": pending["line1"],
                    "landmark": pending["landmark"] or "Near main road",
                    "city": conv.get("city") or "",
                    "pincode": pin,
                }
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "confirm_address", **confirmed_pending),
                    new_status="CONFIRMING",
                    language=lang,
                    pending_outcome=confirmed_pending,
                    timeline_events=[("PINCODE_VERIFIED", f"Verified serviceable pincode {pin}")],
                )
            bad = m_any.group(1) if m_any else customer_text.strip()
            return AgentTurnResult(
                reply_text=_localized_text(lang, "bad_pincode", pincode=bad),
                new_status="WAITING_FOR_CUSTOMER",
                language=lang,
                pending_outcome=pending,
                timeline_events=[("PINCODE_REJECTED", f"Invalid pincode {bad}")],
            )

        # 6. Intent extraction: Prepaid
        if _PREPAID_RE.search(customer_text) and "prepaid" in brand_cfg.allowed_actions:
            outcome = {"action": "prepaid"}
            return AgentTurnResult(
                reply_text=_localized_text(lang, "confirm_prepaid", awb=awb, cod_amount=cod_amount),
                new_status="CONFIRMING",
                language=lang,
                pending_outcome=outcome,
                timeline_events=[("INTENT_PREPAID", "Customer requested prepaid payment link")],
            )

        # 7. Intent extraction: RTO / Refused
        if _RTO_RE.search(customer_text) and "rto" in brand_cfg.allowed_actions:
            outcome = {"action": "rto", "reason": "Customer refused / did not order"}
            return AgentTurnResult(
                reply_text=_localized_text(lang, "confirm_rto", awb=awb),
                new_status="CONFIRMING",
                language=lang,
                pending_outcome=outcome,
                timeline_events=[("INTENT_RTO", "Customer refused order; asking confirmation for RTO")],
            )

        # 8. Intent extraction: Address Update
        addr_keywords = ("address", "flat", "plot", "house", "sector", "pincode", "pin", "landmark", "पता", "पिनकोड", "முகவரி", "பின்கோடு")
        if (conv.get("reason_code") == "ADDRESS_ISSUE" or any(k in customer_text.lower() for k in addr_keywords)) and "address_update" in brand_cfg.allowed_actions:
            fields = _extract_address_fields(customer_text)
            if fields["bad_pincode"] and not fields["pincode"]:
                bad = fields["bad_pincode"]
                partial = {
                    "action": "address_update_needs_pincode",
                    "line1": fields["line1"] or "",
                    "landmark": fields["landmark"] or "",
                }
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "bad_pincode", pincode=bad),
                    new_status="WAITING_FOR_CUSTOMER",
                    language=lang,
                    pending_outcome=partial,
                    timeline_events=[("PINCODE_REJECTED", f"Rejected invalid pincode {bad}")],
                )
            if fields["line1"] and fields["pincode"]:
                pin = fields["pincode"]
                if pincode_checker:
                    chk = pincode_checker(pin)
                    if not (chk.get("valid", True) and chk.get("serviceable", True)):
                        partial = {
                            "action": "address_update_needs_pincode",
                            "line1": fields["line1"],
                            "landmark": fields["landmark"] or "",
                        }
                        return AgentTurnResult(
                            reply_text=_localized_text(lang, "bad_pincode", pincode=pin),
                            new_status="WAITING_FOR_CUSTOMER",
                            language=lang,
                            pending_outcome=partial,
                            timeline_events=[("PINCODE_REJECTED", f"Pincode {pin} is not serviceable")],
                        )
                outcome = {
                    "action": "address_update",
                    "line1": fields["line1"],
                    "landmark": fields["landmark"] or "Near main road",
                    "city": conv.get("city") or "",
                    "pincode": pin,
                }
                return AgentTurnResult(
                    reply_text=_localized_text(lang, "confirm_address", **outcome),
                    new_status="CONFIRMING",
                    language=lang,
                    pending_outcome=outcome,
                    timeline_events=[("INTENT_ADDRESS_UPDATE", f"Collected address & verified pincode {pin}")],
                )
            return AgentTurnResult(
                reply_text=_localized_text(lang, "need_address"),
                new_status="WAITING_FOR_CUSTOMER",
                language=lang,
            )

        # 9. Intent extraction: Reattempt slot (skip if clearly off-topic)
        if not _OFFTOPIC_RE.search(customer_text):
            day_offset, slot = _extract_day_offset_and_slot(customer_text)
        else:
            day_offset, slot = None, None
        if (day_offset is not None or slot is not None) and "reattempt" in brand_cfg.allowed_actions:
            d_off = day_offset if day_offset is not None else 1
            s_val = slot if slot in VALID_SLOTS else "morning"
            date_str, actual_offset = resolve_reattempt_date(d_off, now_ist=now_ist)
            outcome = {
                "action": "reattempt",
                "day_offset": actual_offset,
                "date": date_str,
                "slot": s_val,
            }
            return AgentTurnResult(
                reply_text=_localized_text(lang, "confirm_reattempt", date=date_str, slot=s_val),
                new_status="CONFIRMING",
                language=lang,
                pending_outcome=outcome,
                timeline_events=[("INTENT_REATTEMPT", f"Proposed re-attempt {date_str} ({s_val})")],
            )

        # 10. Optional Gemini Flash fallback for unstructured/ambiguous messages (with masked PII)
        llm_res, t_in, t_out, cost = self._call_llm_classify_and_reply(
            masked_text=masked_text, conv=conv, brand_cfg=brand_cfg, lang=lang
        )
        if llm_res and llm_res.get("intent") == "reattempt" and llm_res.get("slot") in VALID_SLOTS:
            d_off = int(llm_res.get("day_offset") or 1)
            date_str, actual_offset = resolve_reattempt_date(d_off, now_ist=now_ist)
            outcome = {"action": "reattempt", "day_offset": actual_offset, "date": date_str, "slot": llm_res["slot"]}
            return AgentTurnResult(
                reply_text=_localized_text(lang, "confirm_reattempt", date=date_str, slot=llm_res["slot"]),
                new_status="CONFIRMING",
                language=lang,
                pending_outcome=outcome,
                tokens_in=t_in,
                tokens_out=t_out,
                cost_inr=cost,
            )

        # 11. Off-topic / redirect
        return AgentTurnResult(
            reply_text=_localized_text(lang, "redirect", brand=brand, awb=awb),
            new_status="WAITING_FOR_CUSTOMER",
            language=lang,
            action_taken="redirect",
            tokens_in=t_in,
            tokens_out=t_out,
            cost_inr=cost,
            timeline_events=[("REDIRECTED", "Steered off-topic message back to delivery")],
        )
