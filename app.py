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
    # Match the PDF page aspect ratio to the uploaded artwork exactly.
    image_width, image_height = image.size
    page_width = 842.0
    page_height = page_width * image_height / image_width
    background = io.BytesIO()
    image.save(background, format="PNG")
    background.seek(0)

    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(page_width, page_height), pageCompression=1)
    pdf.drawImage(ImageReader(background), 0, 0,
                  width=page_width, height=page_height, preserveAspectRatio=False)
    draw_overlay(pdf, reg, settings, page_width, page_height)
    pdf.save()
    return output.getvalue()


def _fit_font_size(text, font_name, starting_size, max_width, minimum=8):
    """Return the largest font size that keeps the complete text inside its field."""
    text = clean(text)
    if not text:
        return float(starting_size)
    size = float(starting_size)
    while size > minimum and pdfmetrics.stringWidth(text, font_name, size) > max_width:
        size -= 0.25
    # A final proportional reduction handles unusually long text without clipping.
    measured = pdfmetrics.stringWidth(text, font_name, size)
    if measured > max_width and measured:
        size = max(6.0, size * (max_width / measured) * 0.98)
    return size


def draw_overlay(pdf, reg, settings, width, height):
    """Print the three variable fields on the selected certificate artwork.

    All three certificate categories use the same adaptive sizing and alignment
    logic as the participation certificate. Category-specific layout values are
    kept separate so coordination/volunteer artwork can be tuned independently
    without changing the participation layout.
    """
    navy = (0.08, 0.17, 0.36)

    title = clean(reg.get("title"))
    if title not in ("Dr.", "Mr.", "Ms.", "Mrs."):
        title = "Mr."
    # Keep the title regular, render the participant name in bold italic,
    # then print a comma followed by the class/designation in regular type.
    participant_name = clean(reg.get("full_name"))
    participant_class = clean(reg.get("designation"))
    college = clean(reg.get("college"))
    competition = clean(reg.get("competition_name") or reg.get("event_name"))

    # Fractions refer to the blank writing lines in the supplied 2000 x 1414
    # certificate templates. The three layouts intentionally share these
    # measured positions; each category has its own entry for independent tuning.
    layouts = {
        "participant": {
            "name": (0.583, 0.588, 0.585, 22, 13),
            "college": (0.360, 0.637, 0.520, 20, 12),
            "competition": (0.345, 0.686, 0.285, 20, 11),
        },
        "coordinator": {
            "name": (0.583, 0.588, 0.585, 22, 13),
            "college": (0.360, 0.637, 0.520, 20, 12),
            "competition": (0.345, 0.686, 0.285, 20, 11),
        },
        "volunteer": {
            "name": (0.583, 0.588, 0.585, 22, 13),
            "college": (0.360, 0.637, 0.520, 20, 12),
            "competition": (0.345, 0.686, 0.285, 20, 11),
        },
    }
    category = clean(settings.get("category")).lower()
    if category not in layouts:
        category = "participant"
    layout = layouts[category]

    def point(x_fraction, y_fraction):
        return x_fraction * width, height - (y_fraction * height)

    pdf.saveState()
    pdf.setFillColorRGB(*navy)

    # Name field is composed of three styled runs and fitted as one centred line:
    # title (bold) + name (bold italic) + comma/class (bold).
    cx, y_fraction, width_fraction, starting_size, minimum = layout["name"]
    name_x, name_y = point(cx, y_fraction)
    title_run = f"{title} " if title else ""
    name_run = participant_name
    class_run = f", {participant_class}" if participant_class else ""
    name_runs = [
        (title_run, "Times-Bold"),
        (name_run, "Times-BoldItalic"),
        (class_run, "Times-Bold"),
    ]
    name_max_width = width * width_fraction
    name_size = float(starting_size)
    while name_size > minimum:
        total_width = sum(pdfmetrics.stringWidth(value, font, name_size)
                          for value, font in name_runs)
        if total_width <= name_max_width:
            break
        name_size -= 0.25
    total_width = sum(pdfmetrics.stringWidth(value, font, name_size)
                      for value, font in name_runs)
    if total_width > name_max_width and total_width:
        name_size = max(6.0, name_size * (name_max_width / total_width) * 0.98)
    cursor_x = name_x - sum(pdfmetrics.stringWidth(value, font, name_size)
                            for value, font in name_runs) / 2
    for value, font in name_runs:
        pdf.setFont(font, name_size)
        pdf.drawString(cursor_x, name_y, value[:180])
        cursor_x += pdfmetrics.stringWidth(value, font, name_size)

    # College is bold italic; competition is bold.
    # Each field keeps the same adaptive sizing and positioning.
    for text_value, field, font_name in (
        (college, "college", "Times-BoldItalic"),
        (competition, "competition", "Times-Bold"),
    ):
        cx, y_fraction, width_fraction, starting_size, minimum = layout[field]
        x, y = point(cx, y_fraction)
        size = _fit_font_size(text_value, font_name, starting_size,
                              width * width_fraction, minimum)
        pdf.setFont(font_name, size)
        pdf.drawCentredString(x, y, text_value[:180])

    pdf.restoreState()

    # Keep the existing verification QR at the bottom centre.
    certificate_id = reg.get("certificate_id")
    if certificate_id:
        verify_base = PUBLIC_BASE_URL or request_host_base()
        verify_url = f"{verify_base}/verify/{certificate_id}"
        qr = qrcode.QRCode(version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=5, border=2)
        qr.add_data(verify_url)
        qr.make(fit=True)
        qr_image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        qr_buffer = io.BytesIO()
        qr_image.save(qr_buffer, format="PNG")
        qr_buffer.seek(0)
        qr_size = 43
        pdf.drawImage(ImageReader(qr_buffer), (width - qr_size) / 2, 31,
                      width=qr_size, height=qr_size, mask="auto")


def active_options(table_name, column_name):
    result = (supabase.table(table_name).select("*")
              .eq("active", True).order(column_name).execute())
    return result.data or []


@app.route("/")
def index():
    return render_template("index.html")

def current_public_event():
    cfg = supabase.table("portal_config").select("*").eq("id", 1).limit(1).execute().data
    if not cfg or not cfg[0].get("registration_open") or not cfg[0].get("published_event_id"):
        return None
    return get_event(cfg[0]["published_event_id"])

def category_template(event, category):
    key = clean(category).lower()
    cols = {"participant": ("participant_template_path", "participant_template_type"),
            "volunteer": ("volunteer_template_path", "volunteer_template_type"),
            "coordinator": ("coordinator_template_path", "coordinator_template_type")}
    if key not in cols: return None
    p, t = cols[key]
    path, typ = event.get(p), event.get(t)
    if not path and key == "participant": path, typ = event.get("template_path"), event.get("template_type")
    return {"template_path":path,"template_type":typ,"category":key,"positions":{},"font_sizes":{}} if path else None

def send_certificate_email(reg, pdf_data):
    if not BREVO_API_KEY or not BREVO_SENDER_EMAIL:
        raise RuntimeError("Brevo API key or sender email is not configured")
    payload = {"sender":{"name":BREVO_SENDER_NAME,"email":BREVO_SENDER_EMAIL},
      "to":[{"email":reg["email"],"name":reg.get("full_name") or "Participant"}],
      "subject":f"Your {reg.get('event_name') or 'FIZIKA’27'} certificate",
      "htmlContent":f"<p>Dear {reg.get('full_name') or 'Participant'},</p><p>Your certificate for <b>{reg.get('event_name') or 'the event'}</b> is attached.</p><p>Certificate ID: <b>{reg.get('certificate_id')}</b></p>",
      "attachment":[{"name":f"{reg.get('certificate_id')}.pdf","content":base64.b64encode(pdf_data).decode("ascii")}]}
    if BREVO_REPLY_TO: payload["replyTo"]={"email":BREVO_REPLY_TO}
    response=requests.post("https://api.brevo.com/v3/smtp/email",headers={"api-key":BREVO_API_KEY,"accept":"application/json","content-type":"application/json"},json=payload,timeout=30)
    if not response.ok: raise RuntimeError(f"Brevo {response.status_code}: {response.text[:300]}")

def approve_registration(reg_id):
    rows=supabase.table("registrations").select("*").eq("id",reg_id).limit(1).execute().data
    if not rows: raise RuntimeError("Registration not found")
    reg=rows[0]
    if reg.get("status")=="REJECTED": raise RuntimeError("Rejected registration cannot be approved automatically; change its status to Processing first")
    if reg.get("certificate_path") and reg.get("email_status")=="SENT": return "Certificate already generated and email already sent."
    event_id=reg.get("main_event_id")
    event=get_event(event_id) if event_id else None
    if not event: raise RuntimeError("Main event is missing for this registration")
    settings=category_template(event,reg.get("category"))
    if not settings: raise RuntimeError(f"{reg.get('category')} template is not uploaded for {event.get('event_name')}")
    reg["status"]="APPROVED"
    certificate_path=reg.get("certificate_path")
    certificate_id=reg.get("certificate_id") or ("CERT-"+uuid.uuid4().hex[:10].upper())
    if not certificate_path:
        reg["certificate_id"]=certificate_id
        pdf_data=make_certificate(reg,settings)
        certificate_path=f"certificates/{certificate_id}.pdf"
        upload_bytes(certificate_path,pdf_data,"application/pdf")
        supabase.table("registrations").update({"status":"APPROVED","certificate_id":certificate_id,"certificate_path":certificate_path,"generated_at":datetime.now(timezone.utc).isoformat(),"email_status":"NOT_SENT","processing_error":None}).eq("id",reg_id).execute()
    else:
        pdf_data=storage_download(certificate_path)
        supabase.table("registrations").update({"status":"APPROVED"}).eq("id",reg_id).execute()
    try:
        if reg.get("email_status")!="SENT":
            send_certificate_email(reg,pdf_data)
            supabase.table("registrations").update({"email_status":"SENT","email_sent_at":datetime.now(timezone.utc).isoformat(),"processing_error":None}).eq("id",reg_id).execute()
        return "Approved; certificate generated and email sent."
    except Exception as exc:
        supabase.table("registrations").update({"email_status":"FAILED","processing_error":str(exc)[:900]}).eq("id",reg_id).execute()
        raise RuntimeError(f"Certificate generated, but email failed: {exc}")

@app.route("/register",methods=["GET","POST"])
def register():
    event=current_public_event()
    colleges=active_options("colleges","college_name"); designations=active_options("designations","designation_name")
    competitions=[]
    if event:
        competitions=supabase.table("competitions").select("*").eq("event_id",event["id"]).eq("active",True).eq("registration_visible",True).order("competition_name").execute().data or []
    if request.method=="POST":
        def err(msg): flash(msg,"error"); return render_template("register.html",event=event,competitions=competitions,colleges=colleges,designations=designations)
        if not event: return err("Registration is currently closed.")
        name=clean(request.form.get("full_name")); email=clean(request.form.get("email")).lower(); college=clean(request.form.get("college")); designation=clean(request.form.get("designation")); title=clean(request.form.get("title")); category=clean(request.form.get("category")); ids=list(dict.fromkeys(request.form.getlist("competition_ids")))
        if not all([name,email,college,designation,category]) or not ids: return err("Complete all required fields and select at least one competition.")
        if category not in ("Participant","Volunteer","Coordinator"): return err("Invalid category.")
        if college not in {x["college_name"] for x in colleges}: return err("Select a valid college.")
        if designation not in {x["designation_name"] for x in designations}: return err("Select a valid class/designation.")
        if category=="Volunteer" and "b.sc" not in designation.lower(): return err("Volunteer registration is only for B.Sc. students.")
        if category=="Coordinator" and "m.sc" not in designation.lower(): return err("Coordinator registration is only for M.Sc. students.")
        cmap={str(x["id"]):x for x in competitions}
        if any(i not in cmap for i in ids): return err("A selected competition is no longer available. Refresh the page.")
        added=0
        for cid in ids:
            c=cmap[cid]
            old=supabase.table("registrations").select("id").eq("email",email).eq("competition_id",c["id"]).eq("main_event_id",event["id"]).neq("status","REJECTED").limit(1).execute().data or []
            if old: continue
            supabase.table("registrations").insert({"full_name":name,"email":email,"title":title,"college":college,"designation":designation,"category":category,"certificate_type":"Participation","main_event_id":event["id"],"main_event_name":event["event_name"],"competition_id":c["id"],"event_name":c["competition_name"],"status":"PROCESSING","email_status":"NOT_SENT","download_token":secrets.token_urlsafe(24)}).execute(); added+=1
        if added: flash(f"Registration submitted for {added} competition(s). Status: Processing.","success"); return redirect(url_for("find_certificate"))
        return err("You are already registered for all selected competitions.")
    return render_template("register.html",event=event,competitions=competitions,colleges=colleges,designations=designations)

@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        if clean(request.form.get("username"))==ADMIN_USERNAME and request.form.get("password","")==ADMIN_PASSWORD: session["admin"]=True; return redirect(url_for("dashboard"))
        flash("Invalid username or password.","error")
    return render_template("login.html")
@app.route("/logout")
def logout(): session.clear(); return redirect(url_for("index"))

@app.route("/admin")
@admin_required
def dashboard():
    query=supabase.table("registrations").select("*")
    filters={"main_event_id":clean(request.args.get("event")),"competition_id":clean(request.args.get("competition")),"category":clean(request.args.get("category")),"status":clean(request.args.get("status")).upper(),"q":clean(request.args.get("q"))}
    if filters["main_event_id"].isdigit(): query=query.eq("main_event_id",int(filters["main_event_id"]))
    if filters["competition_id"].isdigit(): query=query.eq("competition_id",int(filters["competition_id"]))
    if filters["category"]: query=query.eq("category",filters["category"])
    if filters["status"]: query=query.eq("status",filters["status"])
    rows=query.order("created_at",desc=True).limit(2000).execute().data or []
    if filters["q"]:
        q=filters["q"].lower(); rows=[r for r in rows if q in " ".join(str(r.get(k) or "") for k in ("full_name","email","college")).lower()]
    allrows=supabase.table("registrations").select("status,certificate_path,email_status").execute().data or []
    counts={"total":len(allrows),"processing":sum(r.get("status")=="PROCESSING" for r in allrows),"approved":sum(r.get("status")=="APPROVED" for r in allrows),"rejected":sum(r.get("status")=="REJECTED" for r in allrows),"generated":sum(bool(r.get("certificate_path")) for r in allrows),"sent":sum(r.get("email_status")=="SENT" for r in allrows)}
    events=supabase.table("events").select("*").order("event_name").execute().data or []
    competitions=supabase.table("competitions").select("*").order("competition_name").execute().data or []
    config=supabase.table("portal_config").select("*").eq("id",1).limit(1).execute().data
    return render_template("admin.html",rows=rows,counts=counts,events=events,competitions=competitions,config=config[0] if config else {},colleges=active_options("colleges","college_name"),designations=active_options("designations","designation_name"),filters=filters)

@app.route("/admin/event",methods=["POST"])
@admin_required
def add_event():
    name=clean(request.form.get("event_name"))
    if name:
        try: supabase.table("events").insert({"event_name":name,"active":True}).execute(); flash("Main event added.","success")
        except Exception as e: flash(f"Could not add main event: {e}","error")
    else: flash("Enter a main event name.","error")
    return redirect(url_for("dashboard"))
@app.route("/admin/competition",methods=["POST"])
@admin_required
def add_competition():
    name=clean(request.form.get("competition_name")); eid=clean(request.form.get("event_id"))
    if name and eid.isdigit():
        try: supabase.table("competitions").insert({"event_id":int(eid),"competition_name":name,"active":True,"registration_visible":True}).execute(); flash("Competition added.","success")
        except Exception as e: flash(f"Could not add competition: {e}","error")
    else: flash("Select a main event and enter competition name.","error")
    return redirect(url_for("dashboard"))
@app.route("/admin/publish",methods=["POST"])
@admin_required
def publish():
    eid=clean(request.form.get("event_id")); opened=bool(request.form.get("registration_open"))
    supabase.table("portal_config").upsert({"id":1,"published_event_id":int(eid) if eid.isdigit() else None,"registration_open":opened and eid.isdigit()}).execute()
    flash("Public registration settings updated.","success"); return redirect(url_for("dashboard"))
@app.route("/admin/event/<int:eid>/template",methods=["POST"])
@admin_required
def upload_template(eid):
    event=get_event(eid)
    if not event: abort(404)
    for cat in ("participant","volunteer","coordinator"):
        f=request.files.get(cat+"_template")
        if not f or not f.filename: continue
        ext=secure_filename(f.filename).rsplit(".",1)[-1].lower()
        if ext not in ("pdf","png","jpg","jpeg"): flash(f"Invalid {cat} template format.","error"); continue
        path=f"templates/main_events/{eid}/{cat}/{uuid.uuid4().hex}.{ext}"; typ="pdf" if ext=="pdf" else "image"
        upload_bytes(path,f.read(),"application/pdf" if typ=="pdf" else ("image/png" if ext=="png" else "image/jpeg"))
        supabase.table("events").update({cat+"_template_path":path,cat+"_template_type":typ}).eq("id",eid).execute()
    flash("Template uploads processed. Check each category status above.","success"); return redirect(url_for("dashboard"))
@app.route("/admin/toggle/<table>/<int:item_id>",methods=["POST"])
@admin_required
def toggle(table,item_id):
    if table not in ("events","competitions","colleges","designations"): abort(404)
    row=supabase.table(table).select("active").eq("id",item_id).limit(1).execute().data
    if row: supabase.table(table).update({"active":not bool(row[0].get("active"))}).eq("id",item_id).execute()
    return redirect(url_for("dashboard"))
@app.route("/admin/competition/<int:cid>/visibility",methods=["POST"])
@admin_required
def competition_visibility(cid):
    row=supabase.table("competitions").select("registration_visible").eq("id",cid).limit(1).execute().data
    if row: supabase.table("competitions").update({"registration_visible":not bool(row[0].get("registration_visible"))}).eq("id",cid).execute()
    return redirect(url_for("dashboard"))
@app.route("/admin/college",methods=["POST"])
@admin_required
def add_college():
    name=clean(request.form.get("college_name"))
    if name:
        old=supabase.table("colleges").select("id").eq("college_name",name).limit(1).execute().data
        if old: supabase.table("colleges").update({"active":True}).eq("id",old[0]["id"]).execute()
        else: supabase.table("colleges").insert({"college_name":name,"active":True}).execute()
    return redirect(url_for("dashboard"))
@app.route("/admin/designation",methods=["POST"])
@admin_required
def add_designation():
    name=clean(request.form.get("designation_name"))
    if name:
        old=supabase.table("designations").select("id").eq("designation_name",name).limit(1).execute().data
        if old: supabase.table("designations").update({"active":True}).eq("id",old[0]["id"]).execute()
        else: supabase.table("designations").insert({"designation_name":name,"active":True}).execute()
    return redirect(url_for("dashboard"))
@app.route("/admin/status/<int:rid>/<action>",methods=["POST"])
@admin_required
def status_action(rid,action):
    if action=="reject":
        supabase.table("registrations").update({"status":"REJECTED","processing_error":None}).eq("id",rid).execute(); flash("Registration rejected.","success")
    elif action=="approve":
        try: flash(approve_registration(rid),"success")
        except Exception as e: flash(str(e),"error")
    else: abort(400)
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/admin/delete/<int:rid>", methods=["POST"])
@admin_required
def delete_registration(rid):
    try:
        result = (
            supabase.table("registrations")
            .select("id,certificate_path")
            .eq("id", rid)
            .limit(1)
            .execute()
        )
        if not result.data:
            flash("Registration not found.", "error")
            return redirect(request.referrer or url_for("dashboard"))

        registration = result.data[0]
        certificate_path = registration.get("certificate_path")

        # Remove the stored PDF first. If this fails, retain the database row.
        if certificate_path:
            supabase.storage.from_(BUCKET).remove([certificate_path])

        supabase.table("registrations").delete().eq("id", rid).execute()
        flash("Registration and its certificate were permanently deleted.", "success")

    except Exception as exc:
        flash(f"Could not delete registration: {exc}", "error")

    return redirect(request.referrer or url_for("dashboard"))

@app.route("/admin/export")
@admin_required
def export_csv():
    rows=supabase.table("registrations").select("*").order("id").execute().data or []; out=io.StringIO(); w=csv.writer(out)
    cols=["full_name","title","email","college","designation","category","main_event_name","event_name","status","certificate_id","certificate_path","email_status","processing_error"]; w.writerow(cols)
    for r in rows: w.writerow([r.get(c,"") for c in cols])
    return send_file(io.BytesIO(out.getvalue().encode("utf-8-sig")),mimetype="text/csv",as_attachment=True,download_name="fizika27_registrations.csv")
@app.route("/download/<token>")
def download(token):
    reg=registration_by_token(token)
    if not reg or reg.get("status")!="APPROVED" or not reg.get("certificate_path"): abort(404)
    return send_file(io.BytesIO(storage_download(reg["certificate_path"])),mimetype="application/pdf",as_attachment=True,download_name=f"{reg.get('certificate_id')}.pdf")
@app.route("/verify/<certificate_id>")
def verify(certificate_id):
    row=supabase.table("registrations").select("full_name,title,college,designation,category,event_name,certificate_id,status").eq("certificate_id",certificate_id).limit(1).execute().data
    reg=row[0] if row else None; return render_template("verify.html",reg=reg,valid=bool(reg and reg.get("status")=="APPROVED"))
@app.route("/find",methods=["GET","POST"])
def find_certificate():
    results=[]
    if request.method=="POST":
        email=clean(request.form.get("email")).lower(); results=supabase.table("registrations").select("full_name,email,status,event_name,certificate_id,download_token,certificate_path,email_status").eq("email",email).order("id").execute().data or []
    return render_template("find.html",results=results)
@app.errorhandler(404)
def not_found(error): return render_template("404.html"),404
if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.environ.get("PORT",5000)))