import os, io, csv, uuid, secrets, tempfile, base64
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, flash, session, send_file, abort
from werkzeug.utils import secure_filename
from supabase import create_client
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from reportlab.lib.pagesizes import A4, landscape, portrait
from reportlab.pdfbase.pdfmetrics import stringWidth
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

def clean(v):
    return (v or "").strip()

def registration_by_token(token):
    res = supabase.table("registrations").select("*").eq("download_token", token).limit(1).execute()
    return res.data[0] if res.data else None

def get_template():
    res = supabase.table("portal_settings").select("*").eq("id", 1).limit(1).execute()
    return res.data[0] if res.data else None

def storage_download(path):
    return supabase.storage.from_(BUCKET).download(path)

def upload_bytes(path, data, content_type):
    return supabase.storage.from_(BUCKET).upload(
        path, data, {"content-type": content_type, "upsert": "true"}
    )

def signed_file_url(path):
    result = supabase.storage.from_(BUCKET).create_signed_url(path, 300)
    return result.get("signedURL") or result.get("signedUrl")

def text_position(settings, field):
    # Positions are measured in points from the bottom-left of the page.
    return settings.get("positions", {}).get(field, [420, 260])

def make_certificate(reg, settings):
    template_bytes = storage_download(settings["template_path"])
    is_pdf = settings["template_type"] == "pdf"
    if is_pdf:
        source = fitz.open(stream=template_bytes, filetype="pdf")
        page = source[0]
        width, height = page.rect.width, page.rect.height
        overlay_buf = io.BytesIO()
        c = canvas.Canvas(overlay_buf, pagesize=(width, height))
        draw_overlay(c, reg, settings, width, height)
        c.save()
        overlay = fitz.open(stream=overlay_buf.getvalue(), filetype="pdf")
        page.show_pdf_page(page.rect, overlay, 0)
        output = source.tobytes()
        source.close()
        overlay.close()
        return output
    else:
        img = Image.open(io.BytesIO(template_bytes)).convert("RGB")
        width_px, height_px = img.size
        # Use A4 landscape as the physical page; scale positions from pixel-based defaults.
        page_size = landscape(A4)
        width, height = page_size
        bg = io.BytesIO()
        img.save(bg, format="PNG")
        bg.seek(0)
        out = io.BytesIO()
        c = canvas.Canvas(out, pagesize=page_size)
        c.drawImage(ImageReader(bg), 0, 0, width=width, height=height)
        draw_overlay(c, reg, settings, width, height)
        c.save()
        return out.getvalue()

def draw_overlay(c, reg, settings, width, height):
    positions = settings.get("positions") or {}
    defaults = {
        "name": [width/2, height*0.53],
        "college": [width/2, height*0.40],
        "category": [width/2, height*0.32],
        "event": [width/2, height*0.25],
        "certificate_id": [width*0.83, height*0.10],
    }
    fields = [
        ("name", reg.get("full_name", "")),
        ("college", reg.get("college", "")),
        ("category", reg.get("certificate_type", reg.get("category", ""))),
        ("event", reg.get("event_name", "")),
        ("certificate_id", reg.get("certificate_id", "")),
    ]
    c.setFillColorRGB(0.08, 0.08, 0.08)
    for key, value in fields:
        x, y = positions.get(key, defaults[key])
        size = int(settings.get("font_sizes", {}).get(key, 18 if key == "name" else 11))
        c.setFont("Helvetica-Bold" if key == "name" else "Helvetica", size)
        c.drawCentredString(float(x), float(y), str(value)[:120])
    verify_base = PUBLIC_BASE_URL or request_host_base()
    verify_url = f"{verify_base}/verify/{reg['certificate_id']}"
    qr = qrcode.QRCode(box_size=3, border=1)
    qr.add_data(verify_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    qbuf = io.BytesIO()
    qr_img.save(qbuf, format="PNG")
    qbuf.seek(0)
    qsize = int(settings.get("qr_size", 48))
    c.drawImage(ImageReader(qbuf), width-qsize-24, 18, width=qsize, height=qsize)

def request_host_base():
    return request.url_root.rstrip("/")

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        data = {
            "full_name": clean(request.form.get("full_name")),
            "email": clean(request.form.get("email")).lower(),
            "college": clean(request.form.get("college")),
            "category": clean(request.form.get("category")) or "Participant",
            "certificate_type": clean(request.form.get("certificate_type")) or "Participation",
            "event_name": clean(request.form.get("event_name")) or "Event",
            "status": "PENDING",
            "download_token": secrets.token_urlsafe(24),
        }
        if not data["full_name"] or not data["email"]:
            flash("Name and email are required.", "error")
        else:
            supabase.table("registrations").insert(data).execute()
            flash("Registration submitted. Your certificate will be available after admin approval and generation.", "success")
            return redirect(url_for("find_certificate"))
    return render_template("register.html")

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
    return render_template("admin.html", rows=rows, counts=counts, settings=get_template())

@app.route("/admin/add", methods=["POST"])
@admin_required
def add_registration():
    data = {
        "full_name": clean(request.form.get("full_name")),
        "email": clean(request.form.get("email")).lower(),
        "college": clean(request.form.get("college")),
        "category": clean(request.form.get("category")),
        "certificate_type": clean(request.form.get("certificate_type")) or clean(request.form.get("category")),
        "event_name": clean(request.form.get("event_name")),
        "status": "PENDING",
        "download_token": secrets.token_urlsafe(24),
    }
    if not data["full_name"] or not data["email"]:
        flash("Name and email are required.", "error")
    else:
        supabase.table("registrations").insert(data).execute()
        flash("Registration added.", "success")
    return redirect(url_for("dashboard"))

@app.route("/admin/import", methods=["POST"])
@admin_required
def import_csv():
    f = request.files.get("csv_file")
    if not f or not f.filename.lower().endswith(".csv"):
        flash("Choose a CSV file.", "error")
        return redirect(url_for("dashboard"))
    stream = io.StringIO(f.stream.read().decode("utf-8-sig"))
    reader = csv.DictReader(stream)
    added = 0
    for row in reader:
        name = clean(row.get("full_name") or row.get("name"))
        email = clean(row.get("email")).lower()
        if not name or not email:
            continue
        item = {
            "full_name": name,
            "email": email,
            "college": clean(row.get("college")),
            "category": clean(row.get("category")) or "Participant",
            "certificate_type": clean(row.get("certificate_type")) or clean(row.get("category")) or "Participation",
            "event_name": clean(row.get("event_name")) or "Event",
            "status": "PENDING",
            "download_token": secrets.token_urlsafe(24),
        }
        supabase.table("registrations").insert(item).execute()
        added += 1
    flash(f"Imported {added} registrations. Review and approve them before generating certificates.", "success")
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

@app.route("/admin/template", methods=["POST"])
@admin_required
def upload_template():
    f = request.files.get("template")
    if not f or not f.filename:
        flash("Select a PDF, PNG or JPG certificate background.", "error")
        return redirect(url_for("dashboard"))
    filename = secure_filename(f.filename)
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext not in ("pdf", "png", "jpg", "jpeg"):
        flash("Only PDF, PNG and JPG templates are supported.", "error")
        return redirect(url_for("dashboard"))
    data = f.read()
    path = f"templates/{uuid.uuid4().hex}_{filename}"
    ctype = "application/pdf" if ext == "pdf" else ("image/png" if ext == "png" else "image/jpeg")
    upload_bytes(path, data, ctype)
    old = get_template()
    settings = {
        "id": 1,
        "template_path": path,
        "template_type": "pdf" if ext == "pdf" else "image",
        "positions": (old or {}).get("positions") or {},
        "font_sizes": (old or {}).get("font_sizes") or {},
        "qr_size": 48,
    }
    supabase.table("portal_settings").upsert(settings).execute()
    flash("Certificate template uploaded. Default text positions are active; adjust them in settings if needed.", "success")
    return redirect(url_for("dashboard"))

@app.route("/admin/positions", methods=["POST"])
@admin_required
def save_positions():
    settings = get_template()
    if not settings:
        flash("Upload a certificate template first.", "error")
        return redirect(url_for("dashboard"))
    positions = {}
    for field in ("name", "college", "category", "event", "certificate_id"):
        try:
            positions[field] = [float(request.form.get(field+"_x")), float(request.form.get(field+"_y"))]
        except (TypeError, ValueError):
            positions[field] = text_position(settings, field)
    settings["positions"] = positions
    supabase.table("portal_settings").upsert(settings).execute()
    flash("Text positions saved.", "success")
    return redirect(url_for("dashboard"))

@app.route("/admin/generate", methods=["POST"])
@admin_required
def generate_all():
    settings = get_template()
    if not settings:
        flash("Upload your certificate template first.", "error")
        return redirect(url_for("dashboard"))
    rows = supabase.table("registrations").select("*").eq("status", "APPROVED").is_("certificate_path", "null").execute().data or []
    made, failed = 0, 0
    for reg in rows:
        try:
            if not reg.get("certificate_id"):
                reg["certificate_id"] = "CERT-" + uuid.uuid4().hex[:10].upper()
            pdf_data = make_certificate(reg, settings)
            path = f"certificates/{reg['certificate_id']}.pdf"
            upload_bytes(path, pdf_data, "application/pdf")
            supabase.table("registrations").update({
                "certificate_id": reg["certificate_id"],
                "certificate_path": path,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "email_status": "NOT_SENT"
            }).eq("id", reg["id"]).execute()
            made += 1
        except Exception as e:
            failed += 1
            print(f"Certificate generation failed for row {reg.get('id')}: {e}")
    flash(f"Generated {made} certificates. Failed: {failed}.", "success" if not failed else "error")
    return redirect(url_for("dashboard"))

@app.route("/admin/send-links", methods=["POST"])
@admin_required
def send_links():
    if not BREVO_API_KEY or not BREVO_SENDER_EMAIL:
        flash("Configure BREVO_API_KEY and BREVO_SENDER_EMAIL in Render Environment first.", "error")
        return redirect(url_for("dashboard"))
    rows = (supabase.table("registrations").select("*")
            .eq("status", "APPROVED").not_.is_("certificate_path", "null")
            .neq("email_status", "SENT").order("id").limit(BREVO_DAILY_BATCH_LIMIT).execute().data or [])
    sent, failed = 0, 0
    for reg in rows:
        try:
            pdf_data = storage_download(reg["certificate_path"])
            attachment_name = f"{reg.get('certificate_id') or 'certificate'}.pdf"
            payload = {
                "sender": {"name": BREVO_SENDER_NAME, "email": BREVO_SENDER_EMAIL},
                "to": [{"email": reg["email"], "name": reg.get("full_name") or "Participant"}],
                "subject": f"Your {reg.get('event_name') or 'event'} certificate",
                "htmlContent": (
                    f"<p>Dear {reg.get('full_name') or 'Participant'},</p>"
                    f"<p>Thank you for participating in {reg.get('event_name') or 'our event'}.</p>"
                    f"<p>Your certificate is attached to this email. You can also retrieve it from "
                    f"<a href=\"{PUBLIC_BASE_URL}/find\">the certificate portal</a>.</p>"
                    f"<p>Certificate ID: <strong>{reg.get('certificate_id') or ''}</strong></p>"
                ),
                "attachment": [{"name": attachment_name, "content": base64.b64encode(pdf_data).decode("ascii")}]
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
    remaining = max(0, len(rows))
    flash(f"Brevo email batch finished. Sent: {sent}; failed: {failed}. This run processes up to {BREVO_DAILY_BATCH_LIMIT} unsent certificates. Check Brevo quota before running another batch.", "success" if failed == 0 else "error")
    return redirect(url_for("dashboard"))

@app.route("/admin/export")
@admin_required
def export_csv():
    rows = supabase.table("registrations").select("*").execute().data or []
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["full_name","email","college","category","event_name","status","certificate_id","certificate_path","email_status"])
    for r in rows:
        writer.writerow([r.get(k,"") for k in ["full_name","email","college","category","event_name","status","certificate_id","certificate_path","email_status"]])
    return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv", as_attachment=True, download_name="certificate_registrations.csv")

@app.route("/download/<token>")
def download(token):
    reg = registration_by_token(token)
    if not reg or reg.get("status") != "APPROVED" or not reg.get("certificate_path"):
        abort(404)
    data = storage_download(reg["certificate_path"])
    return send_file(io.BytesIO(data), mimetype="application/pdf", as_attachment=True,
                     download_name=f"{reg.get('certificate_id','certificate')}.pdf")

@app.route("/verify/<certificate_id>")
def verify(certificate_id):
    res = supabase.table("registrations").select("full_name,college,category,event_name,certificate_id,status").eq("certificate_id", certificate_id).limit(1).execute()
    reg = res.data[0] if res.data else None
    valid = bool(reg and reg.get("status") == "APPROVED")
    return render_template("verify.html", reg=reg, valid=valid)

@app.route("/find", methods=["GET", "POST"])
def find_certificate():
    result = None
    if request.method == "POST":
        email = clean(request.form.get("email")).lower()
        cert_id = clean(request.form.get("certificate_id"))
        query = supabase.table("registrations").select("full_name,email,status,certificate_id,download_token,certificate_path").eq("email", email)
        if cert_id:
            query = query.eq("certificate_id", cert_id)
        rows = query.execute().data or []
        result = next((r for r in rows if r.get("status") == "APPROVED" and r.get("certificate_path")), None)
        if not result:
            flash("No approved certificate found for those details.", "error")
    return render_template("find.html", result=result)

@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
