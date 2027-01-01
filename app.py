import os, io, csv, uuid, secrets, base64
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, flash, session, send_file, abort
from werkzeug.utils import secure_filename
from supabase import create_client
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.lib.utils import ImageReader
from reportlab.lib.pagesizes import A4, landscape
from PIL import Image
import fitz
import requests
import qrcode

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "CHANGE-THIS-SECRET-KEY")
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
BUCKET = os.environ.get("SUPABASE_BUCKET", "certificate-files")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
BREVO_SENDER_EMAIL = os.environ.get("BREVO_SENDER_EMAIL", "").strip()
BREVO_SENDER_NAME = os.environ.get("BREVO_SENDER_NAME", "Certificate Desk").strip()
BREVO_REPLY_TO = os.environ.get("BREVO_REPLY_TO", "").strip()
BREVO_DAILY_BATCH_LIMIT = 300

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in your hosting environment.")
if not ADMIN_PASSWORD:
    raise RuntimeError("Set a strong ADMIN_PASSWORD in your hosting environment.")

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapped


def clean(value):
    return (value or "").strip()


def request_host_base():
    return request.url_root.rstrip("/")


def registration_by_token(token):
    result = supabase.table("registrations").select("*").eq("download_token", token).limit(1).execute()
    return result.data[0] if result.data else None


def get_template():
    result = supabase.table("portal_settings").select("*").eq("id", 1).limit(1).execute()
    return result.data[0] if result.data else None


def get_event(event_id):
    result = supabase.table("events").select("*").eq("id", event_id).limit(1).execute()
    return result.data[0] if result.data else None


def storage_download(path):
    return supabase.storage.from_(BUCKET).download(path)


def upload_bytes(path, data, content_type):
    return supabase.storage.from_(BUCKET).upload(
        path, data, {"content-type": content_type, "upsert": "true"}
    )


def text_position(settings, field, default):
    return (settings.get("positions") or {}).get(field, default)


def make_certificate(reg, settings):
    """Create a one-page A4 landscape certificate using the approved layout."""
    template_bytes = storage_download(settings["template_path"])
    page_width, page_height = landscape(A4)

    if settings.get("template_type") == "pdf":
        source = fitz.open(stream=template_bytes, filetype="pdf")
        output_doc = fitz.open()
        page = output_doc.new_page(width=page_width, height=page_height)
        page.show_pdf_page(page.rect, source, 0, keep_proportion=False)
        source.close()
        background_pdf = output_doc.tobytes()
        output_doc.close()
        base = fitz.open(stream=background_pdf, filetype="pdf")
        overlay_buffer = io.BytesIO()
        pdf = canvas.Canvas(overlay_buffer, pagesize=(page_width, page_height))
        draw_overlay(pdf, reg, settings, page_width, page_height)
        pdf.save()
        overlay = fitz.open(stream=overlay_buffer.getvalue(), filetype="pdf")
        base[0].show_pdf_page(base[0].rect, overlay, 0)
        result = base.tobytes()
        base.close()
        overlay.close()
        return result

    image = Image.open(io.BytesIO(template_bytes)).convert("RGB")
    background = io.BytesIO()
    image.save(background, format="PNG")
    background.seek(0)

    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(page_width, page_height), pageCompression=1)
    # Fill the full A4 landscape page to avoid printer scaling or white margins.
    pdf.drawImage(ImageReader(background), 0, 0,
                  width=page_width, height=page_height, preserveAspectRatio=False)
    draw_overlay(pdf, reg, settings, page_width, page_height)
    pdf.save()
    return output.getvalue()


def _fit_font_size(text, font_name, starting_size, max_width, minimum=10):
    size = float(starting_size)
    while size > minimum and pdfmetrics.stringWidth(text, font_name, size) > max_width:
        size -= 0.5
    return size


def draw_overlay(pdf, reg, settings, width, height):
    # Fixed layout calibrated to the user's approved sample image.
    # Coordinates are A4-landscape points measured from the bottom-left.
    navy = (0.08, 0.17, 0.36)

    # Reprint the title choices so only the selected title is bold.
    # The white patch covers the pre-printed title text in the background.
    pdf.setFillColorRGB(1, 1, 1)
    pdf.rect(121, 262, 145, 39, stroke=0, fill=1)
    pdf.setFillColorRGB(*navy)
    selected_title = clean(reg.get("title"))
    if selected_title not in ("Dr.", "Mr.", "Mrs.", "Ms."):
        selected_title = "Mr."
    title_parts = ["Dr.", "/", "Mr.", "/", "Ms."]
    title_x = 124
    for title_part in title_parts:
        title_font = "Times-BoldItalic" if title_part == selected_title else "Times-Italic"
        pdf.setFont(title_font, 28.5)
        pdf.drawString(title_x, 267, title_part)
        title_x += pdfmetrics.stringWidth(title_part, title_font, 28.5)

    # Name and designation/class share the first writing line.
    name = clean(reg.get("full_name"))
    designation = clean(reg.get("designation"))
    first_line = name if not designation else f"{name}, {designation}"
    name_font = "Times-Italic"
    designation_font = "Times-Roman"
    name_size = 27
    designation_size = 27
    name_width = pdfmetrics.stringWidth(name, name_font, name_size)
    designation_text = f", {designation}" if designation else ""
    designation_width = pdfmetrics.stringWidth(designation_text, designation_font, designation_size)
    total_width = name_width + designation_width
    if total_width > 390:
        factor = 390 / total_width
        name_size *= factor
        designation_size *= factor
        name_width = pdfmetrics.stringWidth(name, name_font, name_size)
        designation_width = pdfmetrics.stringWidth(designation_text, designation_font, designation_size)
    cursor_x = 466 - (name_width + designation_width) / 2
    pdf.setFont(name_font, name_size)
    pdf.drawString(cursor_x, 276, name[:120])
    pdf.setFont(designation_font, designation_size)
    pdf.drawString(cursor_x + name_width, 276, designation_text[:80])

    # College is centered on the second writing line.
    college = clean(reg.get("college"))
    college_font = "Times-Italic"
    college_size = _fit_font_size(college, college_font, 26, 475, 14)
    pdf.setFont(college_font, college_size)
    pdf.drawString(128, 239, "of")
    pdf.drawCentredString(397, 232, college[:180])

    # Selected competition name on the third writing line.
    event_name = clean(reg.get("event_name"))
    event_font = "Times-Italic"
    event_size = _fit_font_size(event_name, event_font, 26, 470, 14)
    pdf.setFont(event_font, event_size)
    pdf.drawCentredString(397, 195, event_name[:180])

    # Unique QR verification code in the lower-right corner.
    certificate_id = reg.get("certificate_id")
    if certificate_id:
        verify_base = PUBLIC_BASE_URL or request_host_base()
        verify_url = f"{verify_base}/verify/{certificate_id}"
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=5,
            border=2,
        )
        qr.add_data(verify_url)
        qr.make(fit=True)
        qr_image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        qr_buffer = io.BytesIO()
        qr_image.save(qr_buffer, format="PNG")
        qr_buffer.seek(0)
        qr_size = 47
        # Keep the QR code fully inside the lower-right golden frame.
        pdf.drawImage(ImageReader(qr_buffer), width - qr_size - 35, 25,
                      width=qr_size, height=qr_size, mask="auto")


def active_options(table_name, column_name):
    result = (supabase.table(table_name).select("*")
              .eq("active", True).order(column_name).execute())
    return result.data or []


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    colleges = active_options("colleges", "college_name")
    designations = active_options("designations", "designation_name")
    events = active_options("events", "event_name")

    if request.method == "POST":
        full_name = clean(request.form.get("full_name"))
        email = clean(request.form.get("email")).lower()
        college = clean(request.form.get("college"))
        designation = clean(request.form.get("designation"))
        title = clean(request.form.get("title"))
        category = clean(request.form.get("category"))
        certificate_type = clean(request.form.get("certificate_type")) or "Participation"
        selected_ids = list(dict.fromkeys(request.form.getlist("event_ids")))

        def show_form_error(message):
            flash(message, "error")
            return render_template("register.html", colleges=colleges,
                                   designations=designations, events=events)

        if not full_name or not email or not college or not designation or not category:
            return show_form_error("Please complete all required fields.")
        if not selected_ids:
            return show_form_error("Select at least one competition.")
        if category not in ("Participant", "Volunteer", "Coordinator"):
            return show_form_error("Please select a valid registration category.")

        valid_colleges = {str(x["college_name"]) for x in colleges}
        valid_designations = {str(x["designation_name"]) for x in designations}
        valid_events = {str(x["id"]): x for x in events}

        if college not in valid_colleges:
            return show_form_error("Please select a valid college from the list.")
        if designation not in valid_designations:
            return show_form_error("Please select a valid class/designation.")
        degree_text = designation.lower()
        if category == "Volunteer" and "b.sc" not in degree_text:
            return show_form_error("Volunteer registration is only for B.Sc. students. Select your B.Sc. class.")
        if category == "Coordinator" and "m.sc" not in degree_text:
            return show_form_error("Coordinator registration is only for M.Sc. students. Select your M.Sc. class.")

        invalid_ids = [event_id for event_id in selected_ids if event_id not in valid_events]
        if invalid_ids:
            return show_form_error("One or more selected competitions are no longer available. Please refresh and select again.")

        added, duplicates = 0, 0
        for event_id in selected_ids:
            event = valid_events[event_id]
            # Avoid creating the same person's registration for the same competition twice.
            existing = (supabase.table("registrations").select("id")
                        .eq("email", email).eq("event_id", event["id"])
                        .neq("status", "REJECTED").limit(1).execute().data or [])
            if existing:
                duplicates += 1
                continue

            row = {
                "full_name": full_name,
                "email": email,
                "title": title,
                "college": college,
                "designation": designation,
                "category": category,
                "certificate_type": certificate_type,
                "event_id": event["id"],
                "event_name": event["event_name"],
                "status": "PENDING",
                "download_token": secrets.token_urlsafe(24),
            }
            supabase.table("registrations").insert(row).execute()
            added += 1

        if added:
            message = f"Registration submitted for {added} competition(s). Each competition will receive a separate certificate after approval."
            if duplicates:
                message += f" {duplicates} duplicate selection(s) were skipped."
            flash(message, "success")
            return redirect(url_for("find_certificate"))
        return show_form_error("You are already registered for all the selected competitions.")

    return render_template("register.html", colleges=colleges,
                           designations=designations, events=events)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if clean(request.form.get("username")) == ADMIN_USERNAME and request.form.get("password", "") == ADMIN_PASSWORD:
            session["admin"] = True
            return redirect(url_for("dashboard"))
        flash("Invalid username or password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def dashboard():
    rows = supabase.table("registrations").select("*").order("created_at", desc=True).execute().data or []
    counts = {
        "total": len(rows),
        "pending": sum(r.get("status") == "PENDING" for r in rows),
        "approved": sum(r.get("status") == "APPROVED" for r in rows),
        "rejected": sum(r.get("status") == "REJECTED" for r in rows),
        "generated": sum(bool(r.get("certificate_path")) for r in rows),
        "sent": sum(r.get("email_status") == "SENT" for r in rows),
    }
    return render_template(
        "admin.html", rows=rows, counts=counts, settings=get_template(),
        events=active_options("events", "event_name"),
        colleges=active_options("colleges", "college_name"),
        designations=active_options("designations", "designation_name")
    )


@app.route("/admin/add", methods=["POST"])
@admin_required
def add_registration():
    event_id = clean(request.form.get("event_id"))
    event = get_event(event_id) if event_id.isdigit() else None
    data = {
        "full_name": clean(request.form.get("full_name")),
        "email": clean(request.form.get("email")).lower(),
        "title": clean(request.form.get("title")),
        "college": clean(request.form.get("college")),
        "designation": clean(request.form.get("designation")),
        "category": clean(request.form.get("category")) or "Participant",
        "certificate_type": clean(request.form.get("certificate_type")) or "Participation",
        "event_id": event["id"] if event else None,
        "event_name": event["event_name"] if event else clean(request.form.get("event_name")),
        "status": "PENDING",
        "download_token": secrets.token_urlsafe(24),
    }
    if not data["full_name"] or not data["email"] or not data["event_name"]:
        flash("Name, email and event are required.", "error")
    else:
        supabase.table("registrations").insert(data).execute()
        flash("Registration added.", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/import", methods=["POST"])
@admin_required
def import_csv():
    uploaded = request.files.get("csv_file")
    if not uploaded or not uploaded.filename.lower().endswith(".csv"):
        flash("Choose a CSV file.", "error")
        return redirect(url_for("dashboard"))

    reader = csv.DictReader(io.StringIO(uploaded.stream.read().decode("utf-8-sig")))
    events = active_options("events", "event_name")
    event_map = {e["event_name"].strip().lower(): e for e in events}
    added = 0

    for row in reader:
        name = clean(row.get("full_name") or row.get("name"))
        email = clean(row.get("email")).lower()
        event_name = clean(row.get("event_name"))
        if not name or not email or not event_name:
            continue
        event = event_map.get(event_name.lower())
        if not event:
            continue
        item = {
            "full_name": name,
            "email": email,
            "title": clean(row.get("title")),
            "college": clean(row.get("college")),
            "designation": clean(row.get("designation")),
            "category": clean(row.get("category")) or "Participant",
            "certificate_type": clean(row.get("certificate_type")) or "Participation",
            "event_id": event["id"],
            "event_name": event["event_name"],
            "status": "PENDING",
            "download_token": secrets.token_urlsafe(24),
        }
        supabase.table("registrations").insert(item).execute()
        added += 1

    flash(f"Imported {added} event-specific registrations. Event names must match an active event.", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/status/<int:record_id>", methods=["POST"])
@admin_required
def update_status(record_id):
    status = clean(request.form.get("status")).upper()
    if status not in ("PENDING", "APPROVED", "REJECTED"):
        abort(400)
    supabase.table("registrations").update({"status": status}).eq("id", record_id).execute()
    flash("Status updated.", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/event", methods=["POST"])
@admin_required
def add_event():
    name = clean(request.form.get("event_name"))
    if not name:
        flash("Enter an event name.", "error")
    else:
        try:
            supabase.table("events").insert({"event_name": name, "active": True}).execute()
            flash("Event added. Upload its template next.", "success")
        except Exception as exc:
            flash(f"Could not add event: {exc}", "error")
    return redirect(url_for("dashboard"))


@app.route("/admin/registration-event", methods=["POST"])
@admin_required
def publish_registration_event():
    event_id = clean(request.form.get("event_id"))
    if not event_id:
        # Clear publication to close public registration.
        supabase.table("events").update({"registration_visible": False}).eq("registration_visible", True).execute()
        flash("Public registration has been closed.", "success")
        return redirect(url_for("dashboard"))

    event = get_event(event_id) if event_id.isdigit() else None
    if not event or not event.get("active"):
        flash("Select an active event.", "error")
        return redirect(url_for("dashboard"))

    # Clear previous selection, then publish only the selected active event.
    supabase.table("events").update({"registration_visible": False}).eq("registration_visible", True).execute()
    supabase.table("events").update({"registration_visible": True}).eq("id", event["id"]).execute()
    flash(f"{event['event_name']} is now the only event shown on the public registration page.", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/event/<int:event_id>/template", methods=["POST"])
@admin_required
def upload_event_template(event_id):
    event = get_event(event_id)
    if not event:
        flash("Event not found.", "error")
        return redirect(url_for("dashboard"))

    category_fields = {
        "participant": ("participant_template_path", "participant_template_type"),
        "volunteer": ("volunteer_template_path", "volunteer_template_type"),
        "coordinator": ("coordinator_template_path", "coordinator_template_type"),
    }
    saved, errors = 0, []

    for category, (path_column, type_column) in category_fields.items():
        uploaded = request.files.get(f"{category}_template")
        if not uploaded or not uploaded.filename:
            continue
        filename = secure_filename(uploaded.filename)
        extension = filename.rsplit(".", 1)[-1].lower()
        if extension not in ("pdf", "png", "jpg", "jpeg"):
            errors.append(f"{category.title()}: only PDF, PNG and JPG are supported")
            continue
        path = f"templates/events/{event_id}/{category}/{uuid.uuid4().hex}_{filename}"
        content_type = "application/pdf" if extension == "pdf" else ("image/png" if extension == "png" else "image/jpeg")
        upload_bytes(path, uploaded.read(), content_type)
        supabase.table("events").update({
            path_column: path,
            type_column: "pdf" if extension == "pdf" else "image"
        }).eq("id", event_id).execute()
        saved += 1

    if saved:
        flash(f"Saved {saved} template(s) for {event['event_name']}. Existing generated certificates are unchanged.", "success")
    if errors:
        flash("; ".join(errors), "error")
    if not saved and not errors:
        flash("Choose at least one category template to upload.", "error")
    return redirect(url_for("dashboard"))


@app.route("/admin/college", methods=["POST"])
@admin_required
def add_college():
    name = clean(request.form.get("college_name"))
    if not name:
        flash("Enter a college name.", "error")
    else:
        try:
            supabase.table("colleges").insert({"college_name": name, "active": True}).execute()
            flash("College added to the registration list.", "success")
        except Exception as exc:
            flash(f"Could not add college: {exc}", "error")
    return redirect(url_for("dashboard"))


@app.route("/admin/designation", methods=["POST"])
@admin_required
def add_designation():
    name = clean(request.form.get("designation_name"))
    if not name:
        flash("Enter a designation or class.", "error")
    else:
        try:
            supabase.table("designations").insert({"designation_name": name, "active": True}).execute()
            flash("Designation/class added.", "success")
        except Exception as exc:
            flash(f"Could not add designation/class: {exc}", "error")
    return redirect(url_for("dashboard"))


@app.route("/admin/option/<table_name>/<int:item_id>/toggle", methods=["POST"])
@admin_required
def toggle_option(table_name, item_id):
    config = {
        "events": ("events", "event_name"),
        "colleges": ("colleges", "college_name"),
        "designations": ("designations", "designation_name"),
    }
    if table_name not in config:
        abort(404)
    table, _ = config[table_name]
    item = supabase.table(table).select("active").eq("id", item_id).limit(1).execute().data
    if item:
        supabase.table(table).update({"active": not bool(item[0].get("active"))}).eq("id", item_id).execute()
        flash("Option status updated. Existing registrations and certificates are retained.", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/generate", methods=["POST"])
@admin_required
def generate_all():
    rows = (supabase.table("registrations").select("*")
            .eq("status", "APPROVED").is_("certificate_path", "null")
            .order("id").execute().data or [])
    made, failed, no_template = 0, 0, 0

    for reg in rows:
        try:
            settings = None
            if reg.get("event_id"):
                event = get_event(reg["event_id"])
                if event:
                    category_key = clean(reg.get("category")).lower()
                    template_columns = {
                        "participant": ("participant_template_path", "participant_template_type"),
                        "volunteer": ("volunteer_template_path", "volunteer_template_type"),
                        "coordinator": ("coordinator_template_path", "coordinator_template_type"),
                    }
                    path_column, type_column = template_columns.get(
                        category_key, ("participant_template_path", "participant_template_type")
                    )
                    selected_path = event.get(path_column)
                    selected_type = event.get(type_column)
                    # Existing single-template events remain usable for Participants.
                    if not selected_path and category_key == "participant":
                        selected_path = event.get("template_path")
                        selected_type = event.get("template_type")
                    if selected_path:
                        settings = {
                            "template_path": selected_path,
                            "template_type": selected_type,
                            "positions": {},
                            "font_sizes": {},
                            "qr_size": 48,
                        }
            # Use the global legacy template only for old registrations that have
            # no event_id. Never silently use the wrong category template.
            if not settings and not reg.get("event_id"):
                settings = get_template()
            if not settings or not settings.get("template_path"):
                no_template += 1
                continue

            certificate_id = reg.get("certificate_id") or ("CERT-" + uuid.uuid4().hex[:10].upper())
            reg["certificate_id"] = certificate_id
            pdf_data = make_certificate(reg, settings)
            path = f"certificates/{certificate_id}.pdf"
            upload_bytes(path, pdf_data, "application/pdf")
            supabase.table("registrations").update({
                "certificate_id": certificate_id,
                "certificate_path": path,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "email_status": "NOT_SENT",
            }).eq("id", reg["id"]).execute()
            made += 1
        except Exception as exc:
            failed += 1
            print(f"Certificate generation failed for registration {reg.get('id')}: {exc}")

    flash(f"Generated {made} certificates. Failed: {failed}. Waiting for event template: {no_template}.", "success" if not failed else "error")
    return redirect(url_for("dashboard"))


@app.route("/admin/send-links", methods=["POST"])
@admin_required
def send_links():
    if not BREVO_API_KEY or not BREVO_SENDER_EMAIL:
        flash("Configure BREVO_API_KEY and BREVO_SENDER_EMAIL in Render Environment first.", "error")
        return redirect(url_for("dashboard"))

    rows = (supabase.table("registrations").select("*")
            .eq("status", "APPROVED").not_.is_("certificate_path", "null")
            .neq("email_status", "SENT").order("id")
            .limit(BREVO_DAILY_BATCH_LIMIT).execute().data or [])
    sent, failed = 0, 0

    for reg in rows:
        try:
            pdf_data = storage_download(reg["certificate_path"])
            attachment_name = f"{reg.get('event_name') or 'event'}_{reg.get('certificate_id') or 'certificate'}.pdf"
            payload = {
                "sender": {"name": BREVO_SENDER_NAME, "email": BREVO_SENDER_EMAIL},
                "to": [{"email": reg["email"], "name": reg.get("full_name") or "Participant"}],
                "subject": f"Your {reg.get('event_name') or 'event'} certificate",
                "htmlContent": (
                    f"<p>Dear {reg.get('full_name') or 'Participant'},</p>"
                    f"<p>Thank you for participating in {reg.get('event_name') or 'our event'}.</p>"
                    "<p>Your certificate for this event is attached as a separate PDF.</p>"
                    f"<p>Certificate ID: <strong>{reg.get('certificate_id') or ''}</strong></p>"
                ),
                "attachment": [{"name": attachment_name, "content": base64.b64encode(pdf_data).decode("ascii")}],
            }
            if BREVO_REPLY_TO:
                payload["replyTo"] = {"email": BREVO_REPLY_TO}
            response = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": BREVO_API_KEY, "accept": "application/json", "content-type": "application/json"},
                json=payload, timeout=30
            )
            if response.ok:
                supabase.table("registrations").update({"email_status": "SENT"}).eq("id", reg["id"]).execute()
                sent += 1
            else:
                failed += 1
                print(f"Brevo send failed for registration {reg.get('id')}: {response.status_code} {response.text[:500]}")
        except Exception as exc:
            failed += 1
            print(f"Email failed for registration {reg.get('id')}: {exc}")

    flash(f"Email batch finished. Sent: {sent}; failed: {failed}. Maximum {BREVO_DAILY_BATCH_LIMIT} certificates processed in this run.", "success" if failed == 0 else "error")
    return redirect(url_for("dashboard"))


@app.route("/admin/export")
@admin_required
def export_csv():
    rows = supabase.table("registrations").select("*").order("id").execute().data or []
    output = io.StringIO()
    writer = csv.writer(output)
    columns = ["full_name", "title", "email", "college", "designation", "category",
               "certificate_type", "event_name", "status", "certificate_id",
               "certificate_path", "email_status"]
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row.get(column, "") for column in columns])
    return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")),
                     mimetype="text/csv", as_attachment=True,
                     download_name="certificate_registrations.csv")


@app.route("/download/<token>")
def download(token):
    reg = registration_by_token(token)
    if not reg or reg.get("status") != "APPROVED" or not reg.get("certificate_path"):
        abort(404)
    data = storage_download(reg["certificate_path"])
    return send_file(io.BytesIO(data), mimetype="application/pdf", as_attachment=True,
                     download_name=f"{reg.get('event_name', 'event')}_{reg.get('certificate_id', 'certificate')}.pdf")


@app.route("/verify/<certificate_id>")
def verify(certificate_id):
    result = (supabase.table("registrations")
              .select("full_name,title,college,designation,category,event_name,certificate_id,status")
              .eq("certificate_id", certificate_id).limit(1).execute())
    reg = result.data[0] if result.data else None
    valid = bool(reg and reg.get("status") == "APPROVED")
    return render_template("verify.html", reg=reg, valid=valid)


@app.route("/find", methods=["GET", "POST"])
def find_certificate():
    results = []
    if request.method == "POST":
        email = clean(request.form.get("email")).lower()
        rows = (supabase.table("registrations")
                .select("full_name,email,status,event_name,certificate_id,download_token,certificate_path")
                .eq("email", email).order("id").execute().data or [])
        results = [row for row in rows if row.get("status") == "APPROVED" and row.get("certificate_path")]
        if not results:
            flash("No approved certificates found for that email address.", "error")
    return render_template("find.html", results=results)


@app.errorhandler(404)
def not_found(error):
    return render_template("404.html"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
