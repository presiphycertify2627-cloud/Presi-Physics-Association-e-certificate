# Zero-Rupee E-Certificate Portal

A Flask + Supabase certificate portal designed for bulk certificate generation after admin approval.

## Included
- Public registration form
- Admin login
- Add registrations manually or import CSV
- Pending / Approved / Rejected workflow
- Upload PDF, PNG or JPG certificate background
- Bulk-generate PDF certificates for approved registrations
- Unique certificate ID and QR verification page
- Secure participant download links using random tokens
- CSV export of registration and certificate statuses
- Brevo transactional email integration with each participant's PDF attached

## Important email limitation
Brevo Free currently provides up to **300 email sends per day**. This project sends certificates individually through Brevo's HTTPS API, with each recipient's own PDF attached. For 400 recipients, the portal can generate all certificates and send up to 300 that day; the remaining participants can download from `/find` or be emailed after the daily quota resets. Brevo quota and account rules can change, so confirm the current limit in your account.

The sender address must be verified in Brevo and transactional email must be enabled. Use a Brevo API v3 key. Do not paste the key into source files or commit it to GitHub.

## 1. Create Supabase project
1. Create a free project at https://supabase.com.
2. Open SQL Editor and run `supabase_setup.sql`.
3. Open Storage and create a **private** bucket named `certificate-files`.
4. In Project Settings -> API, copy the Project URL and `service_role` key.
5. Never expose the service-role key in frontend code or commit it to GitHub.

Supabase free-plan quotas and inactivity policies can change. Check current plan limits before relying on it for an event.

## 2. Deploy to Render
1. Upload these files to a new GitHub repository.
2. In Render, create a new Web Service from that repository.
3. Use:
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn app:app`
4. Choose the free instance if available.
5. Add environment variables:
   - `SUPABASE_URL`
   - `SUPABASE_SERVICE_ROLE_KEY`
   - `ADMIN_USERNAME` (e.g. admin)
   - `ADMIN_PASSWORD` (strong unique password)
   - `FLASK_SECRET_KEY` (long random secret)
   - `SUPABASE_BUCKET` = `certificate-files`
   - `PUBLIC_BASE_URL` = your Render URL, e.g. `https://your-app.onrender.com`
   - `BREVO_API_KEY` = your Brevo API v3 key
   - `BREVO_SENDER_EMAIL` = sender address verified in Brevo
   - `BREVO_SENDER_NAME` = display name (optional)
   - `BREVO_REPLY_TO` = reply address (optional)

Do not commit `.env` or secrets. Render free services may sleep and their local filesystem is ephemeral; this application stores records and PDFs in Supabase.

## 3. Configure certificate template
1. Visit `https://your-app.onrender.com/login`.
2. Log in using your configured admin username/password.
3. Upload your certificate background as PDF, PNG or JPG.
4. The default text positions are generic. They will probably need adjustment for your design.

### Text position coordinates
Coordinates are in PDF points, measured from the bottom-left corner:
- name
- college
- category
- event
- certificate_id

Default positions are approximate. For precise placement, edit the positions JSON in `portal_settings` using SQL, or ask for a coordinate editor to be added. For PDF templates, the first page is used as the background. PNG/JPG templates are placed on A4 landscape.

## 4. Registration and import
The public form is available at `/register`. Registrations enter the system as PENDING and must be approved by an admin. You can also import existing registrations by CSV.

## 5. Import registrations
Upload a CSV with these column headers:
`full_name,email,college,category,certificate_type,event_name`

Example:
```csv
full_name,email,college,category,certificate_type,event_name
Asha Kumar,asha@example.com,ABC College,Participant,Participation,Fizika'27
Ravi, ravi@example.com,XYZ College,Volunteer,Appreciation,Fizika'27
```
You can also add one registration manually from the admin dashboard.

## 6. Approve and generate
1. Review each row.
2. Change status to APPROVED.
3. Click **Generate all approved certificates**.
4. Each approved registration gets a PDF, unique certificate ID and QR verification code.
5. Participants can visit `/find` and enter their registered email to locate and download the certificate.
6. Once Brevo is configured, click **Send unsent certificates via Brevo**. The app sends up to 300 approved, generated, not-yet-sent certificates per run and marks successful sends as SENT. Failed sends remain eligible for a later retry.

## Security notes
- Keep the Supabase service-role key private.
- Use a strong admin password and secret key.
- Do not make the Storage bucket public.
- The public verification page reveals name, college, category and event; obtain appropriate consent before publishing personal details.
- The current login is a single-admin login. For a production deployment, add rate limiting, CSRF protection, stronger admin account management and audit logging.
