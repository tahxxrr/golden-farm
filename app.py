import base64
import csv
import hmac
import io
import json
import os
import csv
import hmac
import json
import re
import secrets
import urllib.request
import smtplib
import time
from collections import defaultdict
from datetime import date
from email.message import EmailMessage
from functools import wraps
from urllib.parse import quote

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

from threading import Thread
from PIL import Image

from db import (
    get_uploaded_blob,
    save_uploaded_blob,
    add_blocked_date,
    add_expense,
    add_gallery_photo,
    add_review,
    add_seasonal_rate,
    add_waitlist_entry,
    approve_review,
    create_booking,
    delete_blocked_date,
    delete_booking,
    delete_expense,
    delete_gallery_photo,
    delete_review,
    delete_seasonal_rate,
    delete_waitlist_entry,
    find_bookings,
    get_all_bookings_with_stats,
    get_availability_map,
    get_pricing_settings,
    get_site_settings,
    has_pending_booking_for_phone,
    init_db,
    list_blocked_dates,
    list_expenses,
    list_gallery_photos,
    list_reviews,
    list_seasonal_rates,
    list_waitlist_entries,
    record_visit,
    update_booking_status,
    update_settings,
)
from i18n import TRANSLATIONS
from pricing import (
    EVENT_LABELS_AR,
    SHIFTS,
    STATUS_LABELS_AR,
    validate_booking_input,
)

load_dotenv()

ALLOWED_RECEIPT_EXTS = {"png", "jpg", "jpeg", "webp", "pdf"}
ALLOWED_PHOTO_EXTS = {"png", "jpg", "jpeg", "webp"}
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 600
MAX_BOOKINGS_PER_IP_HOUR = 3


def _extract_embed_from_maps_url(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    # If user pasted full <iframe src="...">
    m_iframe = re.search(r'src=["\'](https://[^"\']+)["\']', val)
    if m_iframe:
        val = m_iframe.group(1)
    if "output=embed" in val or "/maps/embed" in val:
        return val
    m_3d4d = re.search(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", val)
    if m_3d4d:
        return f"https://maps.google.com/maps?q={m_3d4d.group(1)},{m_3d4d.group(2)}&z=16&output=embed"
    m_at = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", val)
    if m_at:
        return f"https://maps.google.com/maps?q={m_at.group(1)},{m_at.group(2)}&z=16&output=embed"
    return ""

def _is_valid_receipt_file(file_storage, ext):
    try:
        raw = file_storage.read()
        file_storage.seek(0)
        if ext == "pdf":
            return raw.startswith(b"%PDF-") and len(raw) > 100
        img = Image.open(io.BytesIO(raw))
        img.verify()
        return img.format in ["JPEG", "PNG", "WEBP"]
    except Exception:
        return False


def _resolve_maps_embed_url(maps_url: str) -> str:
    direct = _extract_embed_from_maps_url(maps_url)
    if direct:
        return direct
    url = (maps_url or "").strip()
    if not url.startswith("http"):
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            final_url = resp.geturl()
            resolved = _extract_embed_from_maps_url(final_url)
            if resolved:
                return resolved
            html_snippet = resp.read(32768).decode("utf-8", errors="ignore")
            return _extract_embed_from_maps_url(html_snippet)
    except Exception:
        return ""


def _youtube_embed_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    if "youtube.com/embed/" in url:
        return url
    if "youtu.be/" in url:
        vid = url.split("youtu.be/")[-1].split("?")[0].split("&")[0].strip("/")
        return f"https://www.youtube.com/embed/{vid}" if vid else ""
    if "youtube.com/shorts/" in url:
        vid = url.split("youtube.com/shorts/")[-1].split("?")[0].split("&")[0].strip("/")
        return f"https://www.youtube.com/embed/{vid}" if vid else ""
    if "youtube.com/watch" in url and "v=" in url:
        vid = url.split("v=")[-1].split("&")[0].strip()
        return f"https://www.youtube.com/embed/{vid}" if vid else ""
    return ""


def _allowed_ext(filename: str, allowed: set[str]) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in allowed


def _send_admin_email_notification(booking: dict) -> None:
    api_key = os.environ.get("BREVO_API_KEY")
    admin_email = os.environ.get("ADMIN_EMAIL")
    if not (api_key and admin_email):
        return
    try:
        dates_str = ", ".join(d["date"] for d in booking["dates"])
        body_text = (
            "تم استلام طلب حجز جديد:\n\n"
            f"الرمز: {booking['booking_code']}\n"
            f"العميل: {booking['customer_name']} ({booking['phone']})\n"
            f"الفترة: {booking['shift_label']}\n"
            f"التواريخ: {dates_str}\n"
            f"العربون: {booking['deposit_amount']}$\n"
            f"الإجمالي: {booking['total_price']}$\n"
        )
        payload = json.dumps({
            "sender": {"name": "The Golden Farm", "email": admin_email},
            "to": [{"email": admin_email}],
            "subject": f"حجز جديد: {booking['booking_code']} - {booking['customer_name']}",
            "textContent": body_text,
        }).encode("utf-8")

        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={
                "accept": "application/json",
                "api-key": api_key,
                "content-type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except Exception as exc:
        print("EMAIL_ERROR:", exc, flush=True)

def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    app.config["DATABASE_PATH"] = os.environ.get("DATABASE_PATH", "bookings.db")
    app.config["ADMIN_PASSWORD"] = os.environ.get("ADMIN_PASSWORD", "")
    base_dir = os.path.dirname(os.path.abspath(__file__))
    app.config["UPLOAD_FOLDER"] = os.path.join(base_dir, "uploads")
    app.config["GALLERY_FOLDER"] = os.path.join(base_dir, "uploads", "gallery")
    app.config["LOGO_FOLDER"] = os.path.join(base_dir, "uploads", "logo")
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    if test_config:
        app.config.update(test_config)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    os.makedirs(app.config["GALLERY_FOLDER"], exist_ok=True)
    os.makedirs(app.config["LOGO_FOLDER"], exist_ok=True)
    init_db(app.config["DATABASE_PATH"])

    failed_logins: dict[str, list[float]] = defaultdict(list)
    booking_rate: dict[str, list[float]] = defaultdict(list)

    def get_csrf_token() -> str:
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_hex(32)
        return session["csrf_token"]

    def verify_csrf(form_token: str | None = None) -> None:
        token = session.get("csrf_token")
        candidate = form_token if form_token is not None else request.form.get("csrf_token")
        if not token or not candidate or not hmac.compare_digest(token, candidate):
            abort(403, description="رمز الحماية (CSRF) غير صالح. يرجى تحديث الصفحة والمحاولة مجدداً.")

    def whatsapp_confirm_url(b: dict) -> str:
        phone = "".join(ch for ch in b["phone"] if ch.isdigit())
        if phone.startswith("07") and len(phone) == 10:
            phone = "962" + phone[1:]
        dates_str = "، ".join(d["booking_date"] for d in b["dates"])
        text = (
            f"مرحباً {b['customer_name']}،\n"
            f"تم تأكيد حجزك في The Golden Farm برمز: {b['booking_code']}\n"
            f"التواريخ: {dates_str}\n"
            f"الفترة: {SHIFTS.get(b['shift'], b['shift'])}\n"
            f"الإجمالي: {b['total_price']}$ (تم استلام عربون {b.get('deposit_amount', 10)}$)"
        )
        return f"https://wa.me/{phone}?text={quote(text)}"
    app.jinja_env.globals["csrf_token"] = get_csrf_token
    app.jinja_env.globals["event_labels"] = EVENT_LABELS_AR
    app.jinja_env.globals["status_labels"] = STATUS_LABELS_AR
    app.jinja_env.globals["shift_labels"] = SHIFTS
    app.jinja_env.globals["whatsapp_confirm_url"] = whatsapp_confirm_url

    @app.context_processor
    def inject_globals():
        s = get_site_settings(app.config["DATABASE_PATH"])
        p = get_pricing_settings(app.config["DATABASE_PATH"])
        lang = session.get("lang", "ar")
        if lang not in TRANSLATIONS:
            lang = "ar"

        if lang == "en":
            site_view = {
                **s,
                "site_name": s.get("site_name_en") or s.get("site_name"),
                "hero_badge": s.get("hero_badge_en") or s.get("hero_badge"),
                "place_description": s.get("place_description_en") or s.get("place_description"),
                "terms_text": s.get("terms_text_en") or s.get("terms_text"),
                "specs_rooms": s.get("specs_rooms_en") or s.get("specs_rooms"),
                "specs_pool": s.get("specs_pool_en") or s.get("specs_pool"),
                "specs_capacity": s.get("specs_capacity_en") or s.get("specs_capacity"),
                "specs_parking": s.get("specs_parking_en") or s.get("specs_parking"),
            }
            raw_am = s.get("amenities_en") or s.get("amenities", "")
            amenities_list = [a.strip() for a in raw_am.replace("،", ",").split(",") if a.strip()]
            raw_faq = s.get("faq_text_en") or s.get("faq_text", "")
        else:
            site_view = dict(s)
            amenities_list = [a.strip() for a in s.get("amenities", "").replace(",", "،").split("،") if a.strip()]
            raw_faq = s.get("faq_text", "")

        faq_list = []
        for line in raw_faq.splitlines():
            if "|" in line:
                q_part, a_part = line.split("|", 1)
                if q_part.strip() and a_part.strip():
                    faq_list.append({"q": q_part.strip(), "a": a_part.strip()})

        if not s.get("maps_embed_url") and s.get("maps_url"):
            resolved_map = _resolve_maps_embed_url(s["maps_url"])
            if resolved_map:
                update_settings({"maps_embed_url": resolved_map}, app.config["DATABASE_PATH"])
                s["maps_embed_url"] = resolved_map
                site_view["maps_embed_url"] = resolved_map

        site_view["video_embed_url"] = _youtube_embed_url(s.get("video_url", ""))

        return {
            "site": site_view,
            "pricing_cfg": p,
            "amenities_list": amenities_list,
            "faq_list": faq_list,
            "lang": lang,
            "t": TRANSLATIONS[lang],
        }

    def admin_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("is_admin"):
                flash("يرجى تسجيل الدخول للوصول إلى لوحة الإدارة.", "warning")
                return redirect(url_for("admin_login"))
            return view(*args, **kwargs)

        return wrapped

    @app.route("/set-lang/<lang>", methods=["GET"])
    def set_lang(lang: str):
        if lang in ("ar", "en"):
            session["lang"] = lang
        return redirect(request.referrer or url_for("index"))

    @app.route("/", methods=["GET"])
    def index():
        record_visit(
            request.remote_addr or "unknown",
            request.headers.get("User-Agent", ""),
            app.config["DATABASE_PATH"],
        )
        a = secrets.randbelow(7) + 2
        b = secrets.randbelow(7) + 1
        session["captcha_answer"] = a + b
        captcha_q = f"{a} + {b}"

        availability = get_availability_map(app.config["DATABASE_PATH"], from_date=date.today())
        reviews = list_reviews(approved_only=True, db_path=app.config["DATABASE_PATH"])
        photos = list_gallery_photos(app.config["DATABASE_PATH"])
        avg_rating = round(sum(r["rating"] for r in reviews) / len(reviews), 1) if reviews else 0
        return render_template(
            "index.html",
            availability_map=availability,
            today_iso=date.today().isoformat(),
            reviews=reviews,
            avg_rating=avg_rating,
            photos=photos,
            captcha_q=captcha_q,
        )
    def _persist_uploaded_file(file_obj, folder: str, filename: str, max_px: int = 1280) -> None:
        file_obj.seek(0)
        raw = file_obj.read()
        ext = filename.rsplit(".", 1)[-1].lower()
        mime = "application/pdf" if ext == "pdf" else "image/jpeg"

        if ext != "pdf":
            try:
                img = Image.open(io.BytesIO(raw))
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGB")
                img.thumbnail((max_px, max_px))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=82, optimize=True)
                raw = buf.getvalue()
                mime = "image/jpeg"
            except Exception:
                pass

        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, filename), "wb") as f:
            f.write(raw)

        save_uploaded_blob(
            filename,
            base64.b64encode(raw).decode("ascii"),
            mime,
            app.config["DATABASE_PATH"],
        )

    def _serve_persisted_file(folder: str, filename: str):
        safe_name = secure_filename(filename)
        local_path = os.path.join(folder, safe_name)
        if os.path.exists(local_path):
            return send_from_directory(folder, safe_name)
        blob = get_uploaded_blob(safe_name, app.config["DATABASE_PATH"])
        if not blob:
            abort(404)
        mime, data_b64 = blob
        return Response(base64.b64decode(data_b64), mimetype=mime)

    @app.route("/gallery/<filename>", methods=["GET"])
    def gallery_image(filename: str):
        return _serve_persisted_file(app.config["GALLERY_FOLDER"], filename)

    @app.route("/logo/<filename>", methods=["GET"])
    def logo_image(filename: str):
        return _serve_persisted_file(app.config["LOGO_FOLDER"], filename)

    @app.route("/waitlist", methods=["POST"])
    def submit_waitlist():
        verify_csrf()
        name = request.form.get("waitlist_name", "").strip()
        phone = request.form.get("waitlist_phone", "").strip()
        desired_date = request.form.get("waitlist_date", "").strip()
        shift = request.form.get("waitlist_shift", "full").strip()
        notes = request.form.get("waitlist_notes", "").strip()
        lang = session.get("lang", "ar")
        if len(name) < 2 or len(phone) < 8 or not desired_date:
            flash("Please complete all waitlist fields." if lang == "en" else "يرجى إكمال بيانات قائمة الانتظار بشكل صحيح.", "error")
            return redirect(url_for("index") + "#waitlist")
        add_waitlist_entry(name, phone, desired_date, shift, notes, app.config["DATABASE_PATH"])
        flash("Added to waitlist! We will contact you if it opens." if lang == "en" else "تم تسجيلك في قائمة الانتظار بنجاح، وسنتواصل معك فور توفر الموعد.", "success")
        return redirect(url_for("index") + "#waitlist")

    @app.route("/reviews", methods=["POST"])
    def submit_review():
        verify_csrf()
        name = request.form.get("review_name", "").strip()
        comment = request.form.get("review_comment", "").strip()
        try:
            rating = int(request.form.get("review_rating", "5"))
        except ValueError:
            rating = 5
        if len(name) < 2 or len(comment) < 4:
            flash("يرجى كتابة اسمك وتقييم واضح.", "error")
        else:
            add_review(name, rating, comment, app.config["DATABASE_PATH"])
            flash("شكراً لك! تم استلام تقييمك وسيظهر بعد مراجعة الإدارة.", "success")
        return redirect(url_for("index") + "#reviews")

    @app.route("/api/preview-price", methods=["POST"])
    def api_preview_price():
        data = request.get_json(silent=True) or {}
        verify_csrf(data.get("csrf_token"))

        if (data.get("website_url") or "").strip():
            return jsonify({"ok": False, "errors": ["تم رفض الطلب."]}), 400

        expected_captcha = session.get("captcha_answer")
        try:
            user_captcha = int(str(data.get("captcha_answer", "")).strip())
        except ValueError:
            user_captcha = None
        if expected_captcha is None or user_captcha != expected_captcha:
            return jsonify({"ok": False, "errors": ["إجابة سؤال التحقق غير صحيحة."]}), 400

        if not data.get("has_receipt"):
            return jsonify({"ok": False, "errors": ["يجب إرفاق صورة وصل العربون (10$) لتأكيد الحجز."]}), 400

        raw_dates_str = data.get("selected_dates", "")
        raw_dates = [d for d in raw_dates_str.split(",") if d.strip()]
        settings = get_pricing_settings(app.config["DATABASE_PATH"])
        seasonal = list_seasonal_rates(app.config["DATABASE_PATH"])

        cleaned, errors = validate_booking_input(
            customer_name=data.get("customer_name", ""),
            phone=data.get("phone", ""),
            raw_dates=raw_dates,
            shift=data.get("shift", "morning"),
            event_type=data.get("event_type", ""),
            raw_guests=str(data.get("guests", "")),
            terms_accepted=bool(data.get("terms_accepted")),
            notes=data.get("notes", ""),
            settings=settings,
            seasonal_rates=seasonal,
        )
        if errors or cleaned is None:
            return jsonify({"ok": False, "errors": errors}), 400

        if has_pending_booking_for_phone(cleaned["phone"], app.config["DATABASE_PATH"]):
            return jsonify({
                "ok": False,
                "errors": ["يوجد لديك حجز قيد المراجعة بالفعل بنفس رقم الهاتف. يرجى انتظار تأكيده أولاً."],
            }), 400

        return jsonify({
            "ok": True,
            "total_price": cleaned["pricing"]["total_price"],
            "deposit_amount": cleaned["pricing"]["deposit_amount"],
            "remaining_amount": cleaned["pricing"]["remaining_amount"],
            "shift_label": cleaned["pricing"]["shift_label"],
            "dates": [d["date"] for d in cleaned["pricing"]["days_breakdown"]],
        })

    @app.route("/book", methods=["POST"])
    def book():
        verify_csrf()
        if request.form.get("website_url", "").strip():
            abort(400)

        expected_captcha = session.get("captcha_answer")
        try:
            user_captcha = int(request.form.get("captcha_answer", "").strip())
        except ValueError:
            user_captcha = None
        if expected_captcha is None or user_captcha != expected_captcha:
            flash("إجابة سؤال التحقق غير صحيحة.", "error")
            return redirect(url_for("index"))

        client_ip = request.remote_addr or "unknown"
        now = time.time()
        booking_rate[client_ip] = [ts for ts in booking_rate[client_ip] if now - ts < 3600]
        if len(booking_rate[client_ip]) >= MAX_BOOKINGS_PER_IP_HOUR:
            flash("تم تجاوز الحد المسموح لطلبات الحجز من نفس الجهاز. حاول لاحقاً.", "error")
            return redirect(url_for("index"))

        raw_dates_str = request.form.get("selected_dates", "")
        raw_dates = [d for d in raw_dates_str.split(",") if d.strip()]
        settings = get_pricing_settings(app.config["DATABASE_PATH"])
        seasonal = list_seasonal_rates(app.config["DATABASE_PATH"])

        cleaned, errors = validate_booking_input(
            customer_name=request.form.get("customer_name", ""),
            phone=request.form.get("phone", ""),
            raw_dates=raw_dates,
            shift=request.form.get("shift", "morning"),
            event_type=request.form.get("event_type", ""),
            raw_guests=request.form.get("guests", ""),
            terms_accepted=(request.form.get("terms_accepted") == "on"),
            notes=request.form.get("notes", ""),
            settings=settings,
            seasonal_rates=seasonal,
        )
        if errors or cleaned is None:
            for err in errors:
                flash(err, "error")
            return redirect(url_for("index"))

        if has_pending_booking_for_phone(cleaned["phone"], app.config["DATABASE_PATH"]):
            flash("يوجد لديك طلب حجز قيد المراجعة بالفعل بنفس رقم الهاتف.", "error")
            return redirect(url_for("index"))

        file_obj = request.files.get("receipt_file")
        if not file_obj or not file_obj.filename:
            flash("لا يمكن تأكيد الحجز بدون إرفاق صورة وصل العربون (10$).", "error")
            return redirect(url_for("index"))
        if not _allowed_ext(file_obj.filename, ALLOWED_RECEIPT_EXTS):
            flash("صيغة ملف الإيصال غير مدعومة (المسموح: PNG, JPG, WEBP, PDF).", "error")
            return redirect(url_for("index"))

        safe_ext = secure_filename(file_obj.filename).rsplit(".", 1)[-1].lower()
        if not _is_valid_receipt_file(file_obj, safe_ext):
            flash("الملف المرفوع تالف أو مزيف، يرجى رفع صورة إيصال حقيقية.", "error")
            return redirect(url_for("index"))
        receipt_filename = f"rcpt_{secrets.token_hex(8)}.{safe_ext}"
        _persist_uploaded_file(file_obj, app.config["UPLOAD_FOLDER"], receipt_filename, max_px=1200)
        try:
            booking = create_booking(
                customer_name=cleaned["customer_name"],
                phone=cleaned["phone"],
                shift=cleaned["shift"],
                event_type=cleaned["event_type"],
                guests=cleaned["guests"],
                pricing=cleaned["pricing"],
                receipt_file=receipt_filename,
                notes=cleaned["notes"],
                db_path=app.config["DATABASE_PATH"],
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        booking_rate[client_ip].append(now)
        session.pop("captcha_answer", None)
        _send_admin_email_notification(booking)
        return render_template("booking_confirmed.html", booking=booking)

    @app.route("/check", methods=["GET", "POST"])
    def check_booking():
        query = ""
        results = None
        if request.method == "POST":
            verify_csrf()
            query = request.form.get("query", "").strip()
            if not query:
                flash("يرجى إدخال رمز الحجز أو رقم الهاتف.", "error")
            else:
                results = find_bookings(query, db_path=app.config["DATABASE_PATH"])
        return render_template("check.html", query=query, results=results)

    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        if session.get("is_admin"):
            return redirect(url_for("admin_dashboard"))

        if request.method == "POST":
            verify_csrf()
            client_ip = request.remote_addr or "unknown"
            now = time.time()
            failed_logins[client_ip] = [
                ts for ts in failed_logins[client_ip] if now - ts < LOGIN_WINDOW_SECONDS
            ]
            if len(failed_logins[client_ip]) >= MAX_LOGIN_ATTEMPTS:
                flash("تم تجاوز الحد المسموح لمحاولات الدخول. يرجى الانتظار 10 دقائق.", "error")
                return render_template("admin_login.html"), 429

            admin_pass = app.config["ADMIN_PASSWORD"]
            if not admin_pass:
                flash("كلمة مرور الإدارة غير مضبوطة على الخادم (ADMIN_PASSWORD).", "error")
                return render_template("admin_login.html"), 500

            entered = request.form.get("password", "")
            if hmac.compare_digest(entered, admin_pass):
                failed_logins.pop(client_ip, None)
                session["is_admin"] = True
                flash("تم تسجيل الدخول بنجاح.", "success")
                return redirect(url_for("admin_dashboard"))

            failed_logins[client_ip].append(now)
            remaining = MAX_LOGIN_ATTEMPTS - len(failed_logins[client_ip])
            flash(f"كلمة المرور غير صحيحة. المحاولات المتبقية: {remaining}", "error")
            return render_template("admin_login.html"), 401

        return render_template("admin_login.html")

    @app.route("/admin", methods=["GET"])
    @admin_required
    def admin_dashboard():
        bookings, stats = get_all_bookings_with_stats(app.config["DATABASE_PATH"])
        pricing_settings = get_pricing_settings(app.config["DATABASE_PATH"])
        site_settings = get_site_settings(app.config["DATABASE_PATH"])
        blocked = list_blocked_dates(app.config["DATABASE_PATH"])
        reviews = list_reviews(approved_only=False, db_path=app.config["DATABASE_PATH"])
        photos = list_gallery_photos(app.config["DATABASE_PATH"])
        seasonal = list_seasonal_rates(app.config["DATABASE_PATH"])
        expenses = list_expenses(app.config["DATABASE_PATH"])
        waitlist = list_waitlist_entries(app.config["DATABASE_PATH"])
        return render_template(
            "admin_dashboard.html",
            bookings=bookings,
            stats=stats,
            settings=pricing_settings,
            site_settings=site_settings,
            blocked_dates=blocked,
            reviews=reviews,
            photos=photos,
            seasonal_rates=seasonal,
            expenses=expenses,
            waitlist=waitlist,
        )

    @app.route("/admin/logo/upload", methods=["POST"])
    @admin_required
    def admin_upload_logo():
        verify_csrf()
        file_obj = request.files.get("logo")
        if not file_obj or not file_obj.filename or not _allowed_ext(file_obj.filename, ALLOWED_PHOTO_EXTS):
            flash("يرجى اختيار صورة شعار صالحة (PNG, JPG, WEBP).", "error")
            return redirect(url_for("admin_dashboard"))
        ext = secure_filename(file_obj.filename).rsplit(".", 1)[-1].lower()
        fname = f"logo_{secrets.token_hex(6)}.{ext}"
        _persist_uploaded_file(file_obj, app.config["LOGO_FOLDER"], fname, max_px=600)
        update_settings({"logo_filename": fname}, app.config["DATABASE_PATH"])
        flash("تم تحديث شعار المزرعة بنجاح.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/logo/delete", methods=["POST"])
    @admin_required
    def admin_delete_logo():
        verify_csrf()
        old = get_site_settings(app.config["DATABASE_PATH"]).get("logo_filename")
        if old:
            path = os.path.join(app.config["LOGO_FOLDER"], secure_filename(old))
            if os.path.exists(path):
                os.remove(path)
        update_settings({"logo_filename": ""}, app.config["DATABASE_PATH"])
        flash("تمت استعادة الشعار الافتراضي.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/seasonal", methods=["POST"])
    @admin_required
    def admin_add_seasonal():
        verify_csrf()
        try:
            add_seasonal_rate(
                request.form.get("season_name", "موسم"),
                request.form.get("start_date", ""),
                request.form.get("end_date", ""),
                int(request.form.get("season_price", "0")),
                app.config["DATABASE_PATH"],
            )
            flash("تمت إضافة سعر الموسم بنجاح.", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/seasonal/delete/<int:rate_id>", methods=["POST"])
    @admin_required
    def admin_delete_seasonal(rate_id: int):
        verify_csrf()
        delete_seasonal_rate(rate_id, app.config["DATABASE_PATH"])
        flash("تم حذف سعر الموسم.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/expenses", methods=["POST"])
    @admin_required
    def admin_add_expense():
        verify_csrf()
        try:
            add_expense(
                request.form.get("expense_title", ""),
                int(request.form.get("expense_amount", "0")),
                request.form.get("expense_date", date.today().isoformat()),
                app.config["DATABASE_PATH"],
            )
            flash("تم تسجيل المصروف بنجاح.", "success")
        except ValueError:
            flash("بيانات المصروف غير صالحة.", "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/expenses/delete/<int:expense_id>", methods=["POST"])
    @admin_required
    def admin_delete_expense(expense_id: int):
        verify_csrf()
        delete_expense(expense_id, app.config["DATABASE_PATH"])
        flash("تم حذف المصروف.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/gallery/upload", methods=["POST"])
    @admin_required
    def admin_upload_photo():
        verify_csrf()
        files = request.files.getlist("photos")
        caption = request.form.get("caption", "").strip()
        uploaded = 0
        for file_obj in files:
            if file_obj and file_obj.filename and _allowed_ext(file_obj.filename, ALLOWED_PHOTO_EXTS):
                ext = secure_filename(file_obj.filename).rsplit(".", 1)[-1].lower()
                fname = f"farm_{secrets.token_hex(8)}.{ext}"
                _persist_uploaded_file(file_obj, app.config["GALLERY_FOLDER"], fname, max_px=1400)
                add_gallery_photo(fname, caption, app.config["DATABASE_PATH"])
                uploaded += 1
        if uploaded:
            flash(f"تم رفع {uploaded} صورة إلى معرض المزرعة.", "success")
        else:
            flash("يرجى اختيار صور صالحة (PNG, JPG, WEBP).", "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/gallery/delete/<int:photo_id>", methods=["POST"])
    @admin_required
    def admin_delete_photo(photo_id: int):
        verify_csrf()
        fname = delete_gallery_photo(photo_id, app.config["DATABASE_PATH"])
        if fname:
            path = os.path.join(app.config["GALLERY_FOLDER"], secure_filename(fname))
            if os.path.exists(path):
                os.remove(path)
            flash("تم حذف الصورة من المعرض.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/receipt/<filename>", methods=["GET"])
    @admin_required
    def admin_view_receipt(filename: str):
        return _serve_persisted_file(app.config["UPLOAD_FOLDER"], filename)
        
    @app.route("/admin/status/<int:booking_id>", methods=["POST"])
    @admin_required
    def admin_update_status(booking_id: int):
        verify_csrf()
        status = request.form.get("status", "")
        try:
            if update_booking_status(booking_id, status, app.config["DATABASE_PATH"]):
                flash("تم تحديث حالة الحجز.", "success")
            else:
                flash("الحجز غير موجود.", "error")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/delete/<int:booking_id>", methods=["POST"])
    @admin_required
    def admin_delete_booking(booking_id: int):
        verify_csrf()
        if delete_booking(booking_id, db_path=app.config["DATABASE_PATH"]):
            flash("تم حذف الحجز بنجاح.", "success")
        else:
            flash("الحجز غير موجود.", "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/block-date", methods=["POST"])
    @admin_required
    def admin_block_date():
        verify_csrf()
        b_date = request.form.get("block_date", "").strip()
        shift = request.form.get("block_shift", "full")
        reason = request.form.get("block_reason", "صيانة").strip()
        try:
            date.fromisoformat(b_date)
            add_blocked_date(b_date, shift, reason, app.config["DATABASE_PATH"])
            flash(f"تم إغلاق التاريخ {b_date} بنجاح.", "success")
        except ValueError as exc:
            flash(str(exc) or "تاريخ غير صالح.", "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/unblock-date/<int:block_id>", methods=["POST"])
    @admin_required
    def admin_unblock_date(block_id: int):
        verify_csrf()
        delete_blocked_date(block_id, app.config["DATABASE_PATH"])
        flash("تم إعادة فتح التاريخ.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/review/approve/<int:review_id>", methods=["POST"])
    @admin_required
    def admin_approve_review(review_id: int):
        verify_csrf()
        approve_review(review_id, app.config["DATABASE_PATH"])
        flash("تم نشر التقييم على الصفحة الرئيسية.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/review/delete/<int:review_id>", methods=["POST"])
    @admin_required
    def admin_delete_review(review_id: int):
        verify_csrf()
        delete_review(review_id, app.config["DATABASE_PATH"])
        flash("تم حذف التقييم.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/settings", methods=["POST"])
    @admin_required
    def admin_save_settings():
        verify_csrf()
        try:
            new_vals = {
                "sun_wed_price": max(0, int(request.form.get("sun_wed_price", 100))),
                "thu_sat_price": max(0, int(request.form.get("thu_sat_price", 120))),
                "full_day_extra": max(0, int(request.form.get("full_day_extra", 50))),
                "party_fee": max(0, int(request.form.get("party_fee", 500))),
                "free_guests_limit": max(0, int(request.form.get("free_guests_limit", 15))),
                "extra_guest_fee": max(0, int(request.form.get("extra_guest_fee", 10))),
                "deposit_amount": max(0, int(request.form.get("deposit_amount", 10))),
            }
            update_settings(new_vals, app.config["DATABASE_PATH"])
            flash("تم حفظ إعدادات الأسعار والعربون بنجاح.", "success")
        except ValueError:
            flash("يرجى إدخال أرقام صحيحة في إعدادات الأسعار.", "error")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/waitlist/delete/<int:entry_id>", methods=["POST"])
    @admin_required
    def admin_delete_waitlist(entry_id: int):
        verify_csrf()
        delete_waitlist_entry(entry_id, app.config["DATABASE_PATH"])
        flash("تم حذف الطلب من قائمة الانتظار.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/site-settings", methods=["POST"])
    @admin_required
    def admin_save_site_settings():
        verify_csrf()
        new_vals = {
            "site_name": request.form.get("site_name", "").strip()[:80] or "The Golden Farm",
            "site_name_en": request.form.get("site_name_en", "").strip()[:80] or "The Golden Farm",
            "hero_badge": request.form.get("hero_badge", "").strip()[:50] or "حجز فوري ومباشر",
            "hero_badge_en": request.form.get("hero_badge_en", "").strip()[:50] or "Instant Direct Booking",
            "place_description": request.form.get("place_description", "").strip()[:500],
            "place_description_en": request.form.get("place_description_en", "").strip()[:500],
            "amenities": request.form.get("amenities", "").strip()[:300],
            "amenities_en": request.form.get("amenities_en", "").strip()[:300],
            "terms_text": request.form.get("terms_text", "").strip()[:300],
            "terms_text_en": request.form.get("terms_text_en", "").strip()[:300],
            "specs_rooms": request.form.get("specs_rooms", "").strip()[:60],
            "specs_rooms_en": request.form.get("specs_rooms_en", "").strip()[:60],
            "specs_pool": request.form.get("specs_pool", "").strip()[:60],
            "specs_pool_en": request.form.get("specs_pool_en", "").strip()[:60],
            "specs_capacity": request.form.get("specs_capacity", "").strip()[:60],
            "specs_capacity_en": request.form.get("specs_capacity_en", "").strip()[:60],
            "specs_parking": request.form.get("specs_parking", "").strip()[:60],
            "specs_parking_en": request.form.get("specs_parking_en", "").strip()[:60],
            "video_url": request.form.get("video_url", "").strip()[:300],
            "maps_embed_url": _extract_embed_from_maps_url(request.form.get("maps_embed_url", "")) or request.form.get("maps_embed_url", "").strip()[:500],
            "faq_text": request.form.get("faq_text", "").strip()[:2000],
            "faq_text_en": request.form.get("faq_text_en", "").strip()[:2000],
            "owner_phone": request.form.get("owner_phone", "").strip()[:25],
            "whatsapp_number": request.form.get("whatsapp_number", "").strip().replace("+", "").replace(" ", "")[:20],
            "instagram_url": request.form.get("instagram_url", "").strip()[:300],
            "cliq_alias": request.form.get("cliq_alias", "").strip()[:40],
            "maps_url": request.form.get("maps_url", "").strip()[:300],
        }
        update_settings(new_vals, app.config["DATABASE_PATH"])
        flash("تم حفظ جميع معلومات المزرعة والإعدادات بنجاح.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/export", methods=["GET"])
    @admin_required
    def admin_export_csv():
        bookings, _ = get_all_bookings_with_stats(app.config["DATABASE_PATH"])
        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)
        writer.writerow(["الرمز", "الاسم", "الهاتف", "الفترة", "المناسبة", "الضيوف", "العربون", "الإجمالي", "الحالة", "التواريخ", "ملاحظات"])
        for b in bookings:
            dates_str = " | ".join(d["booking_date"] for d in b["dates"])
            writer.writerow([
                b["booking_code"],
                b["customer_name"],
                b["phone"],
                SHIFTS.get(b["shift"], b["shift"]),
                EVENT_LABELS_AR.get(b["event_type"], b["event_type"]),
                b["guests"],
                b.get("deposit_amount", 10),
                b["total_price"],
                STATUS_LABELS_AR.get(b["status"], b["status"]),
                dates_str,
                b.get("notes", ""),
            ])
        return Response(
            output.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=golden_farm_bookings.csv"},
        )

    @app.route("/admin/logout", methods=["POST"])
    def admin_logout():
        verify_csrf()
        session.pop("is_admin", None)
        flash("تم تسجيل الخروج.", "success")
        return redirect(url_for("index"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
