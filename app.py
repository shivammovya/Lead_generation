"""
app.py — Web frontend/API layer for the existing lead scraper.

This file is purely additive: it imports and calls the scraper and Excel
export exactly as lead_scraper_playwright.py already does, and does not
modify any scraping or lead-scoring logic. Its only job is to:
  1. Run search_leads() / export_leads_to_excel() in a background thread
     per request (they're long-running/blocking).
  2. Expose that as JSON endpoints a browser frontend can poll.
  3. Serve the generated .xlsx for download.
  4. Compute presentation-only extras (Hot/Warm/Cold classification, parsed
     review count) from data the scraper already returns — none of this is
     written back into the Excel file.

Run with:
    venv\\Scripts\\python.exe app.py
"""

import io
import re
import threading
import uuid
from contextlib import redirect_stdout

from flask import Flask, jsonify, render_template, request, send_file

from lead_scraper import (
    AreaNotFoundError,
    NoPolygonForAreaError,
    SOCIAL_PLATFORMS,
    _classify_lead,
    _parse_rating_value,
    export_leads_to_excel,
    search_leads,
)

app = Flask(__name__)

# In-memory job store. This is a single-user local tool (same as the CLI
# script it wraps), so a process-lifetime dict is enough — no DB needed.
_jobs = {}
_jobs_lock = threading.Lock()

MAX_LOG_LINES = 500


class _JobLogStream(io.TextIOBase):
    """Captures the scraper's existing print() progress output per job so
    the frontend can show real progress without the scraper needing to know
    anything about the web layer."""

    def __init__(self, job_id):
        self.job_id = job_id

    def write(self, text):
        if not text or not text.strip():
            return len(text)
        with _jobs_lock:
            job = _jobs.get(self.job_id)
            if job is not None:
                for line in text.splitlines():
                    if line.strip():
                        job["log"].append(line.strip())
                job["log"] = job["log"][-MAX_LOG_LINES:]
        return len(text)


def _parse_review_count(rating_text):
    if not rating_text:
        return None
    match = re.search(r"\(([\d,]+)\)", rating_text) or re.search(
        r"([\d,]+)\s*review", rating_text, re.IGNORECASE
    )
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None


_VALID_URL_RE = re.compile(r"^https?://[^\s\"'<>]+$")


def _clean_social_url(url):
    """
    Presentation-only sanity check: the scraper's raw-HTML regex fallback for
    social links (lead_scraper.py's Method 3) occasionally grabs a chunk of a
    site's minified JS instead of a real URL when a social domain string shows
    up inside inline script data. That's a pre-existing data-quality quirk of
    the scrape itself (also visible in the Excel export today) — this just
    keeps obviously-broken values out of the dashboard rather than "fixing"
    the scraper's extraction.
    """
    if not url or not _VALID_URL_RE.match(url) or len(url) > 300:
        return ""
    return url


def _serialize_lead(lead):
    score = lead.get("lead_score") or 0
    return {
        "title": lead.get("title") or "",
        "phone": lead.get("phone") or "",
        "website": lead.get("website") or "",
        "email": lead.get("email") or "",
        "address": lead.get("address") or "",
        "category": lead.get("category") or "",
        "rating": _parse_rating_value(lead.get("rating_text")),
        "reviews": lead.get("review_count") if lead.get("review_count") is not None else _parse_review_count(lead.get("rating_text")),
        "lead_score": score,
        "lead_class": _classify_lead(score),
        "source": lead.get("source") or "",
        "socials": {
            name: _clean_social_url(lead.get(name)) for name, _domains in SOCIAL_PLATFORMS
        },
        "lat": lead.get("lat"),
        "lng": lead.get("lng"),
        "distance_km": lead.get("_distance_from_centroid_km"),
        "maps_url": lead.get("url") or "",
    }


def _run_job(job_id, params):
    stream = _JobLogStream(job_id)
    try:
        with redirect_stdout(stream):
            leads = search_leads(
                category=params["category"],
                keyword=params["keyword"],
                area=params["area"],
                city=params["city"],
                state=params["state"],
                country=params["country"],
                target_count=params["target_count"],
            )
            excel_path = export_leads_to_excel(
                leads, params["category"], params["keyword"], params["area"], params["city"]
            )
        with _jobs_lock:
            job = _jobs[job_id]
            job["status"] = "done"
            job["leads"] = [_serialize_lead(l) for l in leads]
            job["excel_path"] = str(excel_path)
            job["excel_filename"] = excel_path.name
    except (AreaNotFoundError, NoPolygonForAreaError) as e:
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = str(e)
    except Exception as e:  # keep the job store consistent for any failure
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = f"Unexpected error: {e}"


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/generate", methods=["POST"])
def api_generate():
    data = request.get_json(silent=True) or {}

    category = (data.get("category") or "").strip()
    area = (data.get("area") or "").strip()
    city = (data.get("city") or "").strip()
    if not category or not area or not city:
        return jsonify({"error": "Category, Area, and City are required."}), 400

    try:
        target_count = int(data.get("target_count") or 50)
    except (TypeError, ValueError):
        return jsonify({"error": "Number of leads must be a whole number."}), 400
    target_count = max(1, min(target_count, 500))

    params = {
        "category": category,
        "keyword": (data.get("keyword") or "").strip(),
        "area": area,
        "city": city,
        "state": (data.get("state") or "").strip(),
        "country": (data.get("country") or "").strip() or "India",
        "target_count": target_count,
    }

    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "running",
            "log": [],
            "leads": None,
            "error": None,
            "excel_path": None,
            "excel_filename": None,
            "params": params,
        }

    thread = threading.Thread(target=_run_job, args=(job_id, params), daemon=True)
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def api_status(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return jsonify({"error": "Unknown job id."}), 404
        response = {
            "status": job["status"],
            "log": job["log"][-50:],
            "error": job["error"],
        }
        if job["status"] == "done":
            response["leads"] = job["leads"]
            response["excel_filename"] = job["excel_filename"]
    return jsonify(response)


@app.route("/api/download/<job_id>")
def api_download(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job["status"] != "done":
            return jsonify({"error": "Excel file not ready for this job."}), 404
        excel_path = job["excel_path"]
        excel_filename = job["excel_filename"]

    return send_file(excel_path, as_attachment=True, download_name=excel_filename)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True)
