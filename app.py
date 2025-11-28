import base64
import json
import os
import uuid
from datetime import datetime, date, time, timedelta
from io import BytesIO
from pathlib import Path

from flask import Flask, flash, redirect, render_template, request, session, url_for

try:
    import pytesseract
    from PIL import Image
except ImportError:
    pytesseract = None
    Image = None

APP_ROOT = Path(__file__).parent
DATA_FILE = APP_ROOT / "data_store.json"

app = Flask(__name__)
app.secret_key = "supersecretkey"


MED_KNOWLEDGE = {
    # General pain / fever
    "paracetamol": "Pain reliever and fever reducer for headaches, body pain, cold/flu, and mild fevers.",
    "acetaminophen": "Pain reliever and fever reducer; same active ingredient as paracetamol.",
    "dolo": "Brand of paracetamol commonly used to reduce fever and relieve mild to moderate pain such as headache, body ache, and cold/flu symptoms.",
    "dolo 650": "Paracetamol 650 mg tablet used to reduce fever and relieve mild to moderate pain like headache, body ache, and cold/flu symptoms.",
    "calpol": "Paracetamol brand often used in children for fever and pain relief.",
    "crocin": "Paracetamol brand used to relieve fever, headache, and body pain.",

    # Anti-inflammatory / pain
    "ibuprofen": "Non-steroidal anti-inflammatory drug (NSAID) used for pain, inflammation, and fever.",

    # Common chronic-care meds
    "metformin": "Oral medicine used to control high blood sugar in people with type 2 diabetes.",
    "lisinopril": "ACE inhibitor used to treat high blood pressure and heart failure.",
    "amlodipine": "Calcium channel blocker used to treat high blood pressure and chest pain (angina).",
}


# --------- Persistence Helpers ---------
def load_data():
    if not DATA_FILE.exists():
        return {"users": {}, "medications": {}, "dose_logs": []}
    with DATA_FILE.open("r", encoding="utf-8") as source:
        return json.load(source)


def save_data(data):
    DATA_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def get_data():
    return load_data()


def persist_user(user_id, user_payload):
    data = load_data()
    data["users"][user_id] = user_payload
    save_data(data)


def persist_medication(user_id, medication_payload):
    data = load_data()
    meds = data["medications"].setdefault(user_id, [])
    meds.append(medication_payload)
    save_data(data)


def persist_dose_log(log_entry):
    data = load_data()
    data.setdefault("dose_logs", []).append(log_entry)
    save_data(data)


# --------- Utility Logic ---------
def current_user():
    if "user" not in session:
        return None
    data = load_data()
    return data["users"].get(session["user"])


def parse_time_str(value):
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        return None


def scheduled_datetimes(med):
    schedule = []
    times = med.get("times", [])
    days = med.get("days", [])
    freq = med.get("frequency_pattern", "daily")
    span_days = range(-1, 3)  # yesterday to two days ahead
    for offset in span_days:
        day = date.today() + timedelta(days=offset)
        weekday = day.strftime("%A")
        if freq == "specific" and days and weekday not in days:
            continue
        for t in times:
            parsed = parse_time_str(t)
            if not parsed:
                continue
            schedule.append(datetime.combine(day, parsed))
    return sorted(schedule)


def next_doses(med):
    now = datetime.now()
    future = [dt for dt in scheduled_datetimes(med) if dt >= now]
    return future[:3]


def detect_missed_doses(med, history):
    missed = []
    grace_period = timedelta(minutes=60)
    logs_by_slot = {(entry["scheduled_for"], entry["status"]) for entry in history}
    for slot in scheduled_datetimes(med):
        slot_iso = slot.isoformat()
        if slot > datetime.now() - grace_period:
            continue
        if any(
            entry_slot == slot_iso and status == "taken" for entry_slot, status in logs_by_slot
        ):
            continue
        missed.append(slot_iso)
    return missed


def user_medications(user_id):
    data = load_data()
    return data["medications"].get(user_id, [])


def medication_history(user_id, med_id):
    data = load_data()
    logs = data.get("dose_logs", [])
    return [
        entry for entry in logs if entry["user_id"] == user_id and entry["med_id"] == med_id
    ]


def send_caregiver_notification(user, message):
    notification = f"[Caregiver Alert] {user['caregiver']} -> {user['name']}: {message}"
    app.logger.info(notification)


def refill_alerts(user_id):
    alerts = []
    meds = user_medications(user_id)
    for med in meds:
        pill_count = med.get("pill_count", 0)
        threshold = med.get("refill_threshold", 0)
        if threshold and pill_count <= threshold:
            alerts.append(
                f"{med['name']} is below the refill threshold ({pill_count} remaining)."
            )
    return alerts


def build_voice_payload(meds):
    reminders = []
    for med in meds:
        upcoming = next_doses(med)
        if not upcoming:
            continue
        reminders.append(
            {
                "medication": med["name"],
                "dose": med["dose"],
                "time": upcoming[0].strftime("%A %I:%M %p"),
            }
        )
    return reminders


def log_medication_status(user_id, medication, status, scheduled_for=None, note=""):
    if scheduled_for is None:
        scheduled_for = datetime.now().isoformat()

    log_entry = {
        "log_id": str(uuid.uuid4()),
        "user_id": user_id,
        "med_id": medication["id"],
        "status": status,
        "scheduled_for": scheduled_for,
        "timestamp": datetime.now().isoformat(),
        "note": note,
    }
    persist_dose_log(log_entry)

    data = load_data()
    med_list = data["medications"].get(user_id, [])
    for idx, med in enumerate(med_list):
        if med["id"] == medication["id"]:
            if status == "taken" and med.get("pill_count", 0) > 0:
                data["medications"][user_id][idx]["pill_count"] -= 1
                save_data(data)
            break

    user = data["users"][user_id]
    message = f"{medication['name']} dose marked as {status}."
    if status == "missed":
        message = f"{medication['name']} dose was missed."
    send_caregiver_notification(user, message)


# --------- Routes ---------
@app.route("/")
def index():
    if "user" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        data = load_data()
        user_id = request.form["email"].lower().strip()
        if user_id in data["users"]:
            flash("Account already exists. Please login.", "warning")
            return redirect(url_for("login"))

        user_payload = {
            "name": request.form["name"],
            "email": user_id,
            "dob": request.form["dob"],
            "gender": request.form["gender"],
            "health_conditions": [
                item.strip()
                for item in request.form.get("health_conditions", "").split(",")
                if item.strip()
            ],
            "caregiver": request.form.get("caregiver"),
            "caregiver_phone": request.form.get("caregiver_phone"),
            "reminder_type": request.form.get("reminder_type", "voice"),
        }
        persist_user(user_id, user_payload)
        session["user"] = user_id
        flash("Welcome! Let's set up your medications.", "success")
        return redirect(url_for("dashboard"))
    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user_id = request.form["email"].lower().strip()
        data = load_data()
        if user_id in data["users"]:
            session["user"] = user_id
            flash("Logged in successfully.", "success")
            return redirect(url_for("dashboard"))
        flash("User not found. Please sign up first.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("user", None)
    flash("Logged out.", "info")
    return redirect(url_for("login"))


@app.route("/dashboard", methods=["GET", "POST"])
def dashboard():
    if "user" not in session:
        return redirect(url_for("login"))

    user_id = session["user"]
    data = load_data()
    user = data["users"][user_id]
    meds = data["medications"].get(user_id, [])
    now = datetime.now()

    checklist = []
    missed_alerts = []
    for med in meds:
        history = medication_history(user_id, med["id"])
        schedule = scheduled_datetimes(med)
        current_slot = None
        for slot in reversed(schedule):
            if slot <= now:
                current_slot = slot
                break
        if not current_slot and schedule:
            current_slot = schedule[0]
        next_slot = next((slot for slot in schedule if slot >= now), None)

        checklist.append(
            {
                "med": med,
                "current_slot": current_slot.isoformat() if current_slot else "",
                "current_slot_display": current_slot.strftime("%A %I:%M %p") if current_slot else "Not scheduled",
                "next_slot": next_slot.strftime("%A %I:%M %p") if next_slot else "No upcoming dose",
            }
        )

        missed = detect_missed_doses(med, history)
        if missed:
            missed_alerts.append(f"{med['name']} has {len(missed)} missed dose(s).")

    alerts = refill_alerts(user_id)

    return render_template(
        "dashboard.html",
        user=user,
        meds=meds,
        missed_alerts=missed_alerts,
        refill_alerts=alerts,
    )


@app.route("/checklist", methods=["GET", "POST"])
def checklist():
    if "user" not in session:
        return redirect(url_for("login"))

    user_id = session["user"]
    data = load_data()
    meds = data["medications"].get(user_id, [])
    now = datetime.now()

    if request.method == "POST":
        taken_ids = set(request.form.getlist("taken_ids"))
        for med in meds:
            if med["id"] in taken_ids:
                slot_value = request.form.get(f"slot_{med['id']}")
                if not slot_value and med.get("time"):
                    parsed = parse_time_str(med["time"])
                    if parsed:
                        slot_value = datetime.combine(date.today(), parsed).isoformat()
                if not slot_value:
                    slot_value = datetime.now().isoformat()
                log_medication_status(user_id, med, "taken", slot_value)
        flash("Medication checklist updated.", "success")
        return redirect(url_for("checklist"))

    checklist = []
    missed_alerts = []
    for med in meds:
        history = medication_history(user_id, med["id"])
        schedule = scheduled_datetimes(med)
        current_slot = None
        for slot in reversed(schedule):
            if slot <= now:
                current_slot = slot
                break
        if not current_slot and schedule:
            current_slot = schedule[0]
        next_slot = next((slot for slot in schedule if slot >= now), None)

        checklist.append(
            {
                "med": med,
                "current_slot": current_slot.isoformat() if current_slot else "",
                "current_slot_display": current_slot.strftime("%A %I:%M %p") if current_slot else "Not scheduled",
                "next_slot": next_slot.strftime("%A %I:%M %p") if next_slot else "No upcoming dose",
            }
        )

        missed = detect_missed_doses(med, history)
        if missed:
            missed_alerts.append(f"{med['name']} has {len(missed)} missed dose(s).")

    return render_template(
        "checklist.html",
        checklist=checklist,
        missed_alerts=missed_alerts,
    )


@app.route("/add_medication", methods=["GET", "POST"])
def add_medication():
    if "user" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":
        dose_time = request.form.get("time")
        pill_count = int(request.form.get("pill_count") or 0)
        refill_threshold = int(request.form.get("refill_threshold") or 0)
        med_payload = {
            "id": str(uuid.uuid4()),
            "name": request.form["name"],
            "aliases": [],
            "dose": request.form["dose"],
            "frequency": request.form.get("frequency"),
            "frequency_pattern": "custom",
            "days": [],
            "times": [dose_time] if dose_time else [],
            "time": dose_time,
            "start_date": None,
            "end_date": None,
            "pill_count": pill_count,
            "refill_threshold": refill_threshold,
            "instructions": None,
        }
        med_payload["times"] = [t for t in med_payload["times"] if t]

        persist_medication(session["user"], med_payload)
        flash("Medication saved.", "success")
        return redirect(url_for("dashboard"))
    return render_template("add_medication.html")


@app.route("/edit_medication/<med_id>", methods=["GET", "POST"])
def edit_medication(med_id):
    if "user" not in session:
        return redirect(url_for("login"))

    user_id = session["user"]
    data = load_data()
    meds = data["medications"].get(user_id, [])
    medication = next((item for item in meds if item["id"] == med_id), None)
    
    if not medication:
        flash("Medication not found.", "danger")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        dose_time = request.form.get("time")
        pill_count = int(request.form.get("pill_count") or 0)
        refill_threshold = int(request.form.get("refill_threshold") or 0)
        
        # Update medication in the list
        for idx, med in enumerate(meds):
            if med["id"] == med_id:
                data["medications"][user_id][idx]["name"] = request.form["name"]
                data["medications"][user_id][idx]["dose"] = request.form["dose"]
                data["medications"][user_id][idx]["frequency"] = request.form.get("frequency")
                data["medications"][user_id][idx]["time"] = dose_time
                data["medications"][user_id][idx]["times"] = [dose_time] if dose_time else []
                data["medications"][user_id][idx]["pill_count"] = pill_count
                data["medications"][user_id][idx]["refill_threshold"] = refill_threshold
                break
        
        save_data(data)
        flash("Medication updated successfully.", "success")
        return redirect(url_for("dashboard"))
    
    return render_template("edit_medication.html", medication=medication)


@app.route("/medication/<med_id>/log", methods=["POST"])
def log_dose(med_id):
    if "user" not in session:
        return redirect(url_for("login"))

    user_id = session["user"]
    meds = user_medications(user_id)
    medication = next((item for item in meds if item["id"] == med_id), None)
    if not medication:
        flash("Medication not found.", "danger")
        return redirect(url_for("dashboard"))

    status = request.form.get("status", "taken")
    scheduled_for = request.form.get("scheduled_for") or datetime.now().isoformat()
    note = request.form.get("note", "")

    log_medication_status(user_id, medication, status, scheduled_for, note)

    flash("Dose log updated.", "success")
    return redirect(url_for("dashboard"))


@app.route("/scan_prescription", methods=["GET", "POST"])
def scan_prescription():
    if "user" not in session:
        return redirect(url_for("login"))

    parsed_result = None
    medicine_info = None
    ocr_text = None
    if request.method == "POST":
        # 1) If an image was captured, try to read text from it using OCR (if available)
        captured_image = request.form.get("captured_image")
        if captured_image:
            if pytesseract and Image:
                try:
                    # strip data URL header
                    if "," in captured_image:
                        _, encoded = captured_image.split(",", 1)
                    else:
                        encoded = captured_image
                    img_bytes = base64.b64decode(encoded)
                    image = Image.open(BytesIO(img_bytes))
                    ocr_text = pytesseract.image_to_string(image)
                    # try to detect a known medicine name in the OCR text
                    lower_text = ocr_text.lower()
                    matched_name = None
                    for known in MED_KNOWLEDGE:
                        if known in lower_text:
                            matched_name = known
                            break
                    if matched_name:
                        medicine_info = {
                            "input": "From picture",
                            "name": matched_name.title(),
                            "use": MED_KNOWLEDGE[matched_name],
                        }
                        flash("Medicine identified from picture.", "success")
                    else:
                        flash(
                            "Could not confidently read a known medicine name from the picture. "
                            "You can also type the name below.",
                            "warning",
                        )
                except Exception:
                    flash(
                        "There was a problem reading the picture. "
                        "Please try again or type the name manually.",
                        "danger",
                    )
            else:
                flash(
                    "Image captured, but OCR is not enabled on the server. "
                    "Ask your developer to install 'pytesseract' and 'Pillow' for automatic reading, "
                    "or type the medicine name below.",
                    "info",
                )

        # 2) Direct text-based prescription parsing (existing behavior)
        parsed_text = request.form.get("parsed_text", "")
        if parsed_text.strip():
            line_items = [line.strip() for line in parsed_text.splitlines() if line.strip()]
            parsed_result = []
            for line in line_items:
                parts = line.split("-")
                entry = {
                    "name": parts[0].strip() if parts else line,
                    "dose": parts[1].strip() if len(parts) > 1 else "",
                }
                parsed_result.append(entry)
            flash("Prescription parsed. Review before saving.", "info")

        # 3) Name-based lookup from user entry (after reading label / OCR)
        unknown_name = request.form.get("medicine_name")
        if unknown_name:
            key = unknown_name.strip().lower()
            matched_name = None
            for known in MED_KNOWLEDGE:
                if key in known or known in key:
                    matched_name = known
                    break
            if matched_name:
                medicine_info = {
                    "input": unknown_name,
                    "name": matched_name.title(),
                    "use": MED_KNOWLEDGE[matched_name],
                }
                flash("Medicine identified from scan/entry.", "success")
            else:
                flash("Medicine not found in knowledge base. Please double-check the name.", "warning")

    return render_template(
        "scan_prescription.html",
        parsed_result=parsed_result,
        medicine_info=medicine_info,
        ocr_text=ocr_text,
    )


@app.route("/refill/<med_id>", methods=["POST"])
def request_refill(med_id):
    if "user" not in session:
        return redirect(url_for("login"))

    user_id = session["user"]
    meds = user_medications(user_id)
    medication = next((item for item in meds if item["id"] == med_id), None)
    if not medication:
        flash("Medication not found.", "danger")
        return redirect(url_for("dashboard"))

    user = current_user()
    send_caregiver_notification(
        user, f"Refill requested for {medication['name']} (current count {medication['pill_count']})."
    )
    flash("Refill request sent to caregiver/pharmacy.", "success")
    return redirect(url_for("dashboard"))


@app.route("/profile")
def profile():
    if "user" not in session:
        return redirect(url_for("login"))
    
    user = current_user()
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("login"))
    
    return render_template("profile.html", user=user)


@app.route("/edit_profile", methods=["GET", "POST"])
def edit_profile():
    if "user" not in session:
        return redirect(url_for("login"))
    
    user_id = session["user"]
    data = load_data()
    user = data["users"].get(user_id)
    
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("login"))
    
    if request.method == "POST":
        # Update user information
        user["name"] = request.form["name"]
        user["dob"] = request.form["dob"]
        user["gender"] = request.form.get("gender", "")
        # Email change requires special handling - for now, keep original email
        # user["email"] = request.form["email"]  # Could add email change logic later
        user["health_conditions"] = [
            item.strip()
            for item in request.form.get("health_conditions", "").split(",")
            if item.strip()
        ]
        user["caregiver"] = request.form.get("caregiver", "")
        user["caregiver_phone"] = request.form.get("caregiver_phone", "")
        user["reminder_type"] = request.form.get("reminder_type", "voice")
        
        persist_user(user_id, user)
        flash("Profile updated successfully.", "success")
        return redirect(url_for("profile"))
    
    return render_template("edit_profile.html", user=user)


if __name__ == "__main__":
    app.run(debug=True)

