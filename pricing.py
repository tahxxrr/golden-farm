from datetime import date, datetime

WEEKDAY_AR = {
    6: "الأحد",
    0: "الإثنين",
    1: "الثلاثاء",
    2: "الأربعاء",
    3: "الخميس",
    4: "الجمعة",
    5: "السبت",
}

EVENT_LABELS_AR = {
    "party": "حفلة",
    "friends": "أصدقاء",
    "family": "عائلة",
}

SHIFTS = {
    "morning": "صباحي (12 ساعة - وقت مخصص)",
    "evening": "مسائي (12 ساعة - وقت مخصص)",
    "full": "يوم كامل (24 ساعة - وقت مخصص)",
}

DEFAULT_PRICING_SETTINGS = {
    "sun_wed_price": 100,
    "thu_sat_price": 120,
    "full_day_extra": 50,
    "party_fee": 500,
    "free_guests_limit": 15,
    "extra_guest_fee": 10,
    "deposit_amount": 10,
}

DEFAULT_SITE_SETTINGS = {
    "site_name": "The Golden Farm",
    "site_name_en": "The Golden Farm",
    "hero_badge": "حجز فوري ومباشر",
    "hero_badge_en": "Instant Direct Booking",
    "place_description": "مزرعة خاصة متكاملة للمناسبات والتجمعات العائلية، تضم مسبحاً خاصاً، جلسات حديثة، منطقة شواء، ومواقف سيارات.",
    "place_description_en": "A private, fully-equipped farm for family gatherings and events, featuring a private pool, modern lounges, BBQ area, and private parking.",
    "amenities": "مسبح خاص، جلسات خارجية وداخلية، منطقة شواء، مواقف سيارات",
    "amenities_en": "Private Pool, Indoor & Outdoor Lounges, BBQ Area, Private Parking",
    "terms_text": "أوافق على شروط المزرعة وسياسة الإلغاء (العربون غير مسترد عند الإلغاء، والالتزام بالوقت المحدد والمحافظة على المرافق).",
    "terms_text_en": "I agree to the farm rules and cancellation policy (the deposit is non-refundable upon cancellation).",
    "owner_phone": "",
    "whatsapp_number": "",
    "instagram_url": "",
    "cliq_alias": "GOLDENFARM",
    "maps_url": "https://maps.app.goo.gl/FQUYzhy2XtZ1om6m6",
    "maps_embed_url": "",
    "video_url": "",
    "specs_rooms": "3 غرف نوم مكيفة",
    "specs_rooms_en": "3 AC Bedrooms",
    "specs_pool": "مسبح خاص مدفأ",
    "specs_pool_en": "Private Heated Pool",
    "specs_capacity": "تتسع حتى 50 ضيف",
    "specs_capacity_en": "Up to 50 Guests",
    "specs_parking": "مواقف لـ 8 سيارات",
    "specs_parking_en": "8-Car Private Parking",
    "faq_text": "كيف أختار وقت الدخول والخروج؟ | يمكنك تحديد ساعة الدخول وساعة الخروج التي تناسبك مباشرة من نموذج الحجز.\nهل يتوفر مبيت في المزرعة؟ | نعم، يتوفر مبيت مريح في الفترة المسائية واليوم الكامل.\nهل العربون مسترد عند الإلغاء؟ | العربون (10$) لتثبيت الموعد وغير مسترد، ويمكن التنسيق لتعديل التاريخ مسبقاً.\nهل يُسمح بالسماعات والدي جي؟ | نعم، ضمن الضوابط المتفق عليها للحفلات والتجمعات.",
    "faq_text_en": "How do I choose check-in and check-out times? | You can pick your preferred check-in and check-out hours directly in the booking form.\nIs overnight stay available? | Yes, overnight stay is included in Evening and Full Day bookings.\nIs the deposit refundable? | The 10$ deposit secures your date and is non-refundable, though rescheduling may be arranged in advance.\nAre speakers/DJ allowed? | Yes, within agreed guidelines for private events and gatherings.",
    "logo_filename": "",
}

STATUS_LABELS_AR = {
    "pending": "قيد المراجعة",
    "confirmed": "مؤكد",
    "cancelled": "ملغي",
}


def get_day_price(
    target_date: date,
    settings: dict | None = None,
    seasonal_rates: list[dict] | None = None,
) -> int:
    iso = target_date.isoformat()
    for season in (seasonal_rates or []):
        if season["start_date"] <= iso <= season["end_date"]:
            return int(season["price"])
    cfg = {**DEFAULT_PRICING_SETTINGS, **(settings or {})}
    if target_date.weekday() in (3, 4, 5):
        return int(cfg["thu_sat_price"])
    return int(cfg["sun_wed_price"])


def expand_shift_slots(shift: str) -> list[str]:
    if shift == "full":
        return ["morning", "evening"]
    if shift in ("morning", "evening"):
        return [shift]
    raise ValueError("الفترة غير صالحة.")


def calculate_price(
    dates: list[date],
    event_type: str,
    guests: int,
    shift: str = "morning",
    settings: dict | None = None,
    seasonal_rates: list[dict] | None = None,
) -> dict:
    """حساب التكلفة الإجمالية والعربون الإجباري والمتبقي."""
    cfg = {**DEFAULT_PRICING_SETTINGS, **(settings or {})}
    if not dates:
        raise ValueError("يجب اختيار تاريخ واحد على الأقل.")
    if event_type not in EVENT_LABELS_AR:
        raise ValueError("نوع المناسبة غير صالح.")
    if shift not in SHIFTS:
        raise ValueError("الفترة المختارة غير صالحة.")
    if guests < 1:
        raise ValueError("عدد الضيوف يجب أن يكون 1 على الأقل.")

    full_extra = int(cfg["full_day_extra"]) if shift == "full" else 0
    days_breakdown = []
    days_subtotal = 0
    for d in sorted(dates):
        base_price = get_day_price(d, cfg, seasonal_rates=seasonal_rates)
        day_total = base_price + full_extra
        days_subtotal += day_total
        days_breakdown.append({
            "date": d.isoformat(),
            "weekday_ar": WEEKDAY_AR[d.weekday()],
            "price": day_total,
        })

    event_fee = int(cfg["party_fee"]) if event_type == "party" else 0
    free_limit = int(cfg["free_guests_limit"])
    extra_rate = int(cfg["extra_guest_fee"])
    extra_guests = max(0, guests - free_limit)
    extra_guests_fee = extra_guests * extra_rate

    total_price = days_subtotal + event_fee + extra_guests_fee
    deposit_amount = min(total_price, int(cfg.get("deposit_amount", 10)))
    remaining_amount = max(0, total_price - deposit_amount)

    return {
        "days_breakdown": days_breakdown,
        "days_subtotal": days_subtotal,
        "shift": shift,
        "shift_label": SHIFTS[shift],
        "event_fee": event_fee,
        "extra_guests": extra_guests,
        "extra_guests_fee": extra_guests_fee,
        "deposit_amount": deposit_amount,
        "remaining_amount": remaining_amount,
        "total_price": total_price,
    }


def _is_valid_time_str(val: str) -> bool:
    if not val or len(val) != 5 or val[2] != ":":
        return False
    hh, mm = val.split(":", 1)
    return hh.isdigit() and mm.isdigit() and 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59


def validate_booking_input(
    customer_name: str,
    phone: str,
    raw_dates: list[str],
    shift: str,
    event_type: str,
    raw_guests: str,
    custom_start_time: str = "09:00",
    custom_end_time: str = "21:00",
    terms_accepted: bool = True,
    notes: str = "",
    settings: dict | None = None,
    seasonal_rates: list[dict] | None = None,
    today: date | None = None,
) -> tuple[dict | None, list[str]]:
    errors = []
    today = today or date.today()

    if not terms_accepted:
        errors.append("يجب الموافقة على الشروط وسياسة الإلغاء للمتابعة.")

    name_clean = (customer_name or "").strip()
    if len(name_clean) < 2 or len(name_clean) > 80:
        errors.append("الاسم يجب أن يكون بين 2 و80 حرفاً.")

    phone_clean = (phone or "").strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if phone_clean.startswith("+962"):
        phone_clean = "0" + phone_clean[4:]
    elif phone_clean.startswith("00962"):
        phone_clean = "0" + phone_clean[5:]

    if not (len(phone_clean) == 10 and phone_clean.isdigit() and phone_clean[:3] in ("077", "078", "079")):
        errors.append("رقم الهاتف غير صالح (أدخل رقماً أردنياً صحيحاً مكوناً من 10 أرقام يبدأ بـ 077 أو 078 أو 079).")

    shift_clean = (shift or "").strip().lower()
    if shift_clean not in SHIFTS:
        errors.append("يرجى اختيار فترة صالحة (صباحي، مسائي، أو يوم كامل).")

    start_t = (custom_start_time or "").strip()
    end_t = (custom_end_time or "").strip()
    if not _is_valid_time_str(start_t) or not _is_valid_time_str(end_t):
        errors.append("يرجى تحديد وقت الدخول ووقت الخروج بشكل صحيح.")
    elif start_t == end_t:
        errors.append("وقت الدخول ووقت الخروج لا يمكن أن يكونا متطابقين.")

    parsed_dates: list[date] = []
    seen_dates: set[date] = set()
    if not raw_dates:
        errors.append("يرجى اختيار تاريخ واحد على الأقل من التقويم.")
    else:
        for item in raw_dates:
            item_str = item.strip()
            if not item_str:
                continue
            try:
                d = datetime.strptime(item_str, "%Y-%m-%d").date()
            except ValueError:
                errors.append(f"صيغة التاريخ غير صالحة: {item_str}")
                continue
            if d < today:
                errors.append(f"لا يمكن الحجز في تاريخ ماضٍ: {item_str}")
                continue
            if d in seen_dates:
                errors.append(f"تم تكرار التاريخ: {item_str}")
                continue
            seen_dates.add(d)
            parsed_dates.append(d)

    event_clean = (event_type or "").strip().lower()
    if event_clean not in EVENT_LABELS_AR:
        errors.append("يرجى اختيار نوع مناسبة صحيح (حفلة، أصدقاء، أو عائلة).")

    guests_int = 0
    try:
        guests_int = int(str(raw_guests).strip())
        if guests_int < 1 or guests_int > 500:
            errors.append("عدد الضيوف يجب أن يكون بين 1 و500.")
    except (ValueError, TypeError):
        errors.append("عدد الضيوف يجب أن يكون رقماً صحيحاً.")

    clean_notes = (notes or "").strip()[:300]

    if errors:
        return None, errors

    pricing = calculate_price(
        parsed_dates,
        event_clean,
        guests_int,
        shift=shift_clean,
        settings=settings,
        seasonal_rates=seasonal_rates,
    )
    return {
        "customer_name": name_clean,
        "phone": phone_clean,
        "dates": sorted(parsed_dates),
        "shift": shift_clean,
        "custom_start_time": start_t,
        "custom_end_time": end_t,
        "event_type": event_clean,
        "guests": guests_int,
        "notes": clean_notes,
        "pricing": pricing,
    }, []
