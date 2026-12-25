import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Flask, request, jsonify, render_template_string
from dotenv import load_dotenv
import gspread
from google.oauth2.service_account import Credentials
from twilio.rest import Client

load_dotenv()

app = Flask(__name__)

import json

# ---------------- CONFIG ----------------
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "142VJwXQhFM_SYIHgP2b449jKNOtzOCuYmcq7tKP4fJA")
ATTENDANCE_TAB = "Attendance"
STUDENTS_TAB = "Students"
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "30"))
IST = ZoneInfo("Asia/Kolkata")

TWILIO_SID = os.getenv("TWILIO_ACCOUNT_SID", "AC4d8830807fac0bb2e82d60e9b72ba0a1").strip()
TWILIO_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "c1050e1682d961616d14b63bb8ed7e97").strip()
TWILIO_FROM = os.getenv("TWILIO_FROM", "+16562511898").strip()

# Google Sheets Auth (supports local file OR JSON env var)
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
if creds_json:
    creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=SCOPES)
else:
    creds = Credentials.from_service_account_file("credentials.json", scopes=SCOPES)

gc = gspread.authorize(creds)
sh = gc.open_by_key(SPREADSHEET_ID)
att_sheet = sh.worksheet(ATTENDANCE_TAB)
stu_sheet = sh.worksheet(STUDENTS_TAB)

# Twilio Client (only initialize if credentials exist)
twilio_client = Client(TWILIO_SID, TWILIO_TOKEN) if (TWILIO_SID and TWILIO_TOKEN) else None

# Simple in-memory trackers
last_scan_times = {}
students_cache = {"rows": [], "ts": 0.0}

# ---------------- LIVE DASHBOARD STATE ----------------
latest_state = {
    "student": "Waiting...",
    "uid": "--------",
    "gate": "Main_Gate",
    "time": "--:--:--",
    "verdict": "GENUINE",   # "GENUINE" ya "PROXY"
    "reason": "System ready — card scan ka intezaar",
    "sms": "---",
    "gas_ppm": 0,
    "ir_detected": True,
    "temp_c": 0.0,
    "humidity": 0.0,
    "lat": 26.9124,         # Jaipur default (GPS aane par live update hoga)
    "lng": 75.7873,
    "speed_kmh": 0.0,
    "history": []
}


def format_e164(raw_phone: str) -> str:
    digits = re.sub(r"[^\d+]", "", str(raw_phone or "").strip())
    if not digits:
        return ""
    if digits.startswith("+"):
        return digits
    if digits.startswith("00"):
        return "+" + digits[2:]
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    return "+" + digits


def get_students_cached(ttl: int = 60):
    now = time.time()
    if (now - students_cache["ts"]) > ttl or not students_cache["rows"]:
        students_cache["rows"] = stu_sheet.get_all_values()
        students_cache["ts"] = now
    return students_cache["rows"]


def find_student(uid: str):
    rows = get_students_cached()
    # Expected columns: A=UID, B=Name, C=Class, D=Parent_phone
    for row in rows[1:]:
        if len(row) >= 1 and row[0].strip().upper() == uid:
            return {
                "uid": uid,
                "name": row[1].strip() if len(row) > 1 else "Student",
                "student_class": row[2].strip() if len(row) > 2 else "",
                "phone": row[3].strip() if len(row) > 3 else "",
            }
    return None


def send_sms(student: dict, gate: str, date_str: str, time_str: str) -> str:
    if not twilio_client or not TWILIO_FROM:
        return "SMS Config Missing"

    to_phone = format_e164(student["phone"])
    if not to_phone:
        return "No Phone"

    body = (
        f"Raksha Kavach Alert: {student['name']} ({student['student_class']}) "
        f"marked Present at {gate} on {date_str} at {time_str}."
    )
    try:
        msg = twilio_client.messages.create(
            body=body,
            from_=TWILIO_FROM,
            to=to_phone
        )
        return f"SMS Sent ({msg.status})"
    except Exception as e:
        clean_err = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip().splitlines()[0]
        print("Twilio Error:", clean_err)
        return f"SMS Failed ({clean_err[:50]})"


def evaluate_proxy(ir_detected: bool, is_duplicate: bool, gas_ppm: float):
    if is_duplicate:
        return "PROXY", "Cooldown me duplicate / rapid card scan"
    if not ir_detected:
        return "PROXY", "IR sensor ne occupancy detect nahi ki"
    if gas_ppm >= 400:
        return "GENUINE", "Warning: High Gas level detected!"
    return "GENUINE", "RFID + IR verified"


# ---------------- DASHBOARD HTML ----------------
DASHBOARD_HTML = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Raksha Kavach / Smart Saarthi — Live Command GUI</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <style>
    :root{
      --bg:#090d16; --card:#111827; --card2:#172033; --text:#f8fafc; --muted:#94a3b8;
      --ok:#10b981; --bad:#ef4444; --warn:#f59e0b; --cyan:#06b6d4; --violet:#8b5cf6;
    }
    *{box-sizing:border-box;margin:0;padding:0;font-family:Inter,Segoe UI,system-ui,sans-serif}
    body{background:radial-gradient(circle at 15% 10%,#1e1b4b 0%,var(--bg) 45%);color:var(--text);min-height:100vh;padding:18px}
    .top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px}
    .brand{display:flex;align-items:center;gap:12px}
    .badge{background:linear-gradient(135deg,var(--cyan),var(--violet));padding:10px 14px;border-radius:14px;font-weight:800;letter-spacing:.5px}
    .pill{background:rgba(16,185,129,.15);border:1px solid rgba(16,185,129,.4);color:#6ee7b7;padding:6px 12px;border-radius:999px;font-size:13px;font-weight:600}
    .grid{display:grid;grid-template-columns:1.35fr 1fr;gap:16px}
    @media(max-width:980px){.grid{grid-template-columns:1fr}}
    .card{background:linear-gradient(180deg,var(--card2),var(--card));border:1px solid rgba(255,255,255,.08);border-radius:20px;padding:18px;box-shadow:0 18px 40px rgba(0,0,0,.35)}
    .hero{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
    .uid-big{font-size:clamp(34px,5.5vw,64px);font-weight:900;letter-spacing:2px;line-height:1.05;background:linear-gradient(90deg,#fff,#67e8f9,#c4b5fd);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
    .meta{color:var(--muted);margin-top:8px;font-size:14px}
    .verdict{min-width:210px;text-align:center;padding:16px 22px;border-radius:18px;font-weight:900;font-size:28px;display:flex;align-items:center;justify-content:center;gap:10px}
    .verdict.genuine{background:rgba(16,185,129,.16);border:2px solid var(--ok);color:#34d399;box-shadow:0 0 28px rgba(16,185,129,.22)}
    .verdict.proxy{background:rgba(239,68,68,.18);border:2px solid var(--bad);color:#f87171;box-shadow:0 0 32px rgba(239,68,68,.32)}
    .sensors{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:16px}
    @media(max-width:640px){.sensors{grid-template-columns:1fr}}
    .sbox{border-radius:16px;padding:14px;border:1px solid rgba(255,255,255,.08)}
    .sbox.gas{background:linear-gradient(135deg,rgba(245,158,11,.18),rgba(239,68,68,.08))}
    .sbox.ir{background:linear-gradient(135deg,rgba(6,182,212,.18),rgba(59,130,246,.08))}
    .sbox.dht{background:linear-gradient(135deg,rgba(139,92,246,.2),rgba(236,72,153,.08))}
    .slabel{font-size:12px;text-transform:uppercase;letter-spacing:1px;color:var(--muted)}
    .sval{font-size:28px;font-weight:800;margin-top:6px}
    #map{height:380px;border-radius:16px;overflow:hidden;border:1px solid rgba(255,255,255,.1)}
    .table-wrap{margin-top:16px;overflow:auto}
    table{width:100%;border-collapse:collapse;font-size:14px}
    th,td{padding:10px 12px;border-bottom:1px solid rgba(255,255,255,.07);text-align:left}
    th{color:var(--muted);font-size:12px;text-transform:uppercase}
    .tag-ok{color:#34d399;font-weight:800}
    .tag-x{color:#f87171;font-weight:900}
    .controls{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
    button{background:#1e293b;color:#fff;border:1px solid rgba(255,255,255,.15);padding:8px 12px;border-radius:10px;cursor:pointer;font-weight:600}
    button:hover{background:#334155}
  </style>
</head>
<body>
  <div class="top">
    <div class="brand">
      <div class="badge">SMART SAARTHI GUI</div>
      <div>
        <h2 style="font-size:20px">Raksha Kavach — Live Telemetry Command Center</h2>
        <div style="color:var(--muted);font-size:13px" id="subinfo">Waiting for telemetry...</div>
      </div>
    </div>
    <div class="pill" id="netpill">● LIVE LAN</div>
  </div>

  <div class="grid">
    <div class="card">
      <div class="hero">
        <div>
          <div style="color:var(--muted);font-size:13px;text-transform:uppercase;letter-spacing:1px">Latest RFID Scan</div>
          <div class="uid-big" id="uid">--------</div>
          <div class="meta"><b id="student">---</b> • Gate: <span id="gate">---</span> • <span id="time">--:--:--</span> • SMS: <span id="sms">---</span></div>
          <div class="meta" id="reason" style="color:#cbd5e1"></div>
        </div>
        <div class="verdict genuine" id="verdict">✓ GENUINE</div>
      </div>

      <div class="sensors">
        <div class="sbox gas">
          <div class="slabel">MQ-6 Gas</div>
          <div class="sval" id="gas">--- ppm</div>
        </div>
        <div class="sbox ir">
          <div class="slabel">IR Occupancy</div>
          <div class="sval" id="ir">---</div>
        </div>
        <div class="sbox dht">
          <div class="slabel">DHT22 Temp / RH</div>
          <div class="sval" id="dht">--°C / --%</div>
        </div>
      </div>

      <div class="controls">
        <button onclick="simScan('GENUINE')">Simulate Genuine Scan</button>
        <button onclick="simScan('PROXY')">Simulate Proxy (✕)</button>
      </div>

      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th>UID</th><th>Student</th><th>Status</th><th>SMS</th></tr></thead>
          <tbody id="hist"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
        <h3 style="font-size:16px">Live Bus GPS Map</h3>
        <span style="color:var(--muted);font-size:13px" id="speed">0 km/h</span>
      </div>
      <div id="map"></div>
    </div>
  </div>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const map = L.map('map').setView([26.9124, 75.7873], 13);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19 }).addTo(map);
    const marker = L.marker([26.9124, 75.7873]).addTo(map).bindPopup('School Bus Live');

    async function refresh() {
      try {
        const r = await fetch('/api/state');
        const d = await r.json();
        document.getElementById('uid').textContent = d.uid || '--------';
        document.getElementById('student').textContent = d.student || 'Unknown';
        document.getElementById('gate').textContent = d.gate || 'Gate';
        document.getElementById('time').textContent = d.time || '--:--:--';
        document.getElementById('sms').textContent = d.sms || '---';
        document.getElementById('reason').textContent = 'Check: ' + (d.reason || '');
        document.getElementById('gas').textContent = (d.gas_ppm ?? '--') + ' ppm';
        document.getElementById('ir').textContent = d.ir_detected ? 'DETECTED' : 'NO PERSON';
        document.getElementById('dht').textContent = `${d.temp_c ?? '--'}°C / ${d.humidity ?? '--'}%`;
        document.getElementById('speed').textContent = (d.speed_kmh ?? 0) + ' km/h';
        document.getElementById('subinfo').textContent = `Coords: ${Number(d.lat).toFixed(4)}, ${Number(d.lng).toFixed(4)}`;

        const v = document.getElementById('verdict');
        if (d.verdict === 'PROXY') {
          v.className = 'verdict proxy';
          v.textContent = '✕ PROXY';
        } else {
          v.className = 'verdict genuine';
          v.textContent = '✓ GENUINE';
        }

        marker.setLatLng([d.lat, d.lng]);
        map.panTo([d.lat, d.lng]);

        const tbody = document.getElementById('hist');
        tbody.innerHTML = (d.history || []).slice(0, 8).map(row => `
          <tr>
            <td>${row.time}</td>
            <td><b>${row.uid}</b></td>
            <td>${row.student}</td>
            <td class="${row.verdict === 'PROXY' ? 'tag-x' : 'tag-ok'}">${row.verdict === 'PROXY' ? '✕ PROXY' : '✓ GENUINE'}</td>
            <td>${row.sms}</td>
          </tr>
        `).join('');
      } catch (e) {}
    }

    async function simScan(mode) {
      await fetch('/api/sim-scan', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ mode })
      });
      refresh();
    }

    refresh();
    setInterval(refresh, 2000);
  </script>
</body>
</html>
"""


# ---------------- ROUTES ----------------
@app.route("/", methods=["GET"])
def dashboard():
    return render_template_string(DASHBOARD_HTML)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "Raksha Kavach Flask API"})


@app.route("/api/state", methods=["GET"])
def api_state():
    return jsonify(latest_state)


@app.route("/api/telemetry", methods=["POST"])
def api_telemetry():
    data = request.get_json(silent=True) or {}
    for k in ["gas_ppm", "ir_detected", "temp_c", "humidity", "lat", "lng", "speed_kmh"]:
        if k in data:
            latest_state[k] = data[k]
    return jsonify({"status": "ok"}), 200


@app.route("/api/sim-scan", methods=["POST"])
def api_sim_scan():
    mode = (request.get_json(silent=True) or {}).get("mode", "GENUINE")
    ir_ok = mode != "PROXY"
    verdict = "PROXY" if mode == "PROXY" else "GENUINE"
    reason = "Simulated proxy (card without IR match)" if mode == "PROXY" else "Simulated genuine RFID + IR match"
    now_str = datetime.now(IST).strftime("%H:%M:%S")
    entry = {
        "time": now_str,
        "uid": "C3DBF705",
        "student": "Demo Student",
        "verdict": verdict,
        "sms": "SMS Sent" if verdict == "GENUINE" else "Blocked (Proxy)"
    }
    latest_state.update({
        "uid": entry["uid"],
        "student": entry["student"],
        "time": now_str,
        "verdict": verdict,
        "reason": reason,
        "sms": entry["sms"],
        "ir_detected": ir_ok,
    })
    latest_state["history"].insert(0, entry)
    return jsonify({"status": "ok", "verdict": verdict}), 200


@app.route("/api/attendance", methods=["POST"])
def mark_attendance():
    data = request.get_json(silent=True) or {}
    uid = str(data.get("uid", "")).strip().upper()
    gate = str(data.get("gate", "Main_Gate")).strip()

    if not uid:
        return jsonify({"status": "error", "message": "Missing UID"}), 400

    # Optional telemetry sent along with RFID scan
    gas_ppm = data.get("gas_ppm", latest_state["gas_ppm"])
    ir_detected = bool(data.get("ir_detected", True))
    temp_c = data.get("temp_c", latest_state["temp_c"])
    humidity = data.get("humidity", latest_state["humidity"])
    lat = data.get("lat", latest_state["lat"])
    lng = data.get("lng", latest_state["lng"])
    speed_kmh = data.get("speed_kmh", latest_state["speed_kmh"])

    now = datetime.now(IST)
    date_str = now.strftime("%d-%m-%Y")
    time_str = now.strftime("%H:%M:%S")

    # Cooldown / duplicate check
    now_ts = time.time()
    prev_ts = last_scan_times.get(uid, 0)
    is_duplicate = (now_ts - prev_ts) < COOLDOWN_SECONDS
    if is_duplicate:
        latest_state.update({
            "uid": uid,
            "gate": gate,
            "time": time_str,
            "verdict": "PROXY",
            "reason": "Duplicate scan within cooldown window",
            "sms": "Skipped (Cooldown)",
            "gas_ppm": gas_ppm,
            "ir_detected": ir_detected,
            "temp_c": temp_c,
            "humidity": humidity,
            "lat": lat,
            "lng": lng,
            "speed_kmh": speed_kmh,
        })
        latest_state["history"].insert(0, {
            "time": time_str,
            "uid": uid,
            "student": latest_state["student"],
            "verdict": "PROXY",
            "sms": "Skipped (Cooldown)"
        })
        return jsonify({"status": "cooldown", "uid": uid, "gate": gate, "verdict": "PROXY"}), 200
    last_scan_times[uid] = now_ts

    verdict, reason = evaluate_proxy(ir_detected, False, float(gas_ppm or 0))

    student = find_student(uid)
    if not student:
        att_sheet.append_row([date_str, time_str, "Unknown", "", uid, f"Unregistered ({gate})", "SMS Skipped"])
        latest_state.update({
            "uid": uid,
            "student": "Unknown Card",
            "gate": gate,
            "time": time_str,
            "verdict": "PROXY",
            "reason": "Unregistered RFID card",
            "sms": "SMS Skipped",
            "gas_ppm": gas_ppm,
            "ir_detected": ir_detected,
            "temp_c": temp_c,
            "humidity": humidity,
            "lat": lat,
            "lng": lng,
            "speed_kmh": speed_kmh,
        })
        latest_state["history"].insert(0, {
            "time": time_str,
            "uid": uid,
            "student": "Unknown Card",
            "verdict": "PROXY",
            "sms": "SMS Skipped"
        })
        return jsonify({"status": "unknown", "uid": uid, "gate": gate, "verdict": "PROXY"}), 200

    sms_status = send_sms(student, gate, date_str, time_str)

    # Columns: A=Date, B=Time, C=Name, D=Class, E=UID, F=Status, G=SMS Status
    att_sheet.append_row([
        date_str,
        time_str,
        student["name"],
        student["student_class"],
        uid,
        f"Present ({gate}) [{verdict}]",
        sms_status
    ])

    latest_state.update({
        "uid": uid,
        "student": student["name"],
        "gate": gate,
        "time": time_str,
        "verdict": verdict,
        "reason": reason,
        "sms": sms_status,
        "gas_ppm": gas_ppm,
        "ir_detected": ir_detected,
        "temp_c": temp_c,
        "humidity": humidity,
        "lat": lat,
        "lng": lng,
        "speed_kmh": speed_kmh,
    })
    latest_state["history"].insert(0, {
        "time": time_str,
        "uid": uid,
        "student": student["name"],
        "verdict": verdict,
        "sms": sms_status
    })

    return jsonify({
        "status": "ok",
        "uid": uid,
        "student": student["name"],
        "gate": gate,
        "verdict": verdict,
        "sms": sms_status
    }), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
