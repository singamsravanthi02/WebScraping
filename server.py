"""
server.py — CareerBot Flask API (Session 1 rewrite)

New endpoints vs original:
  GET  /api/db/stats          — cached job count, sources, last refresh
  POST /api/db/refresh        — trigger background full scrape
  POST /api/alerts/subscribe  — store email alert subscription
  POST /api/chat              — CareerBot AI (Claude API)
  POST /api/search/page       — pagination for large result sets
  GET  /api/health            — server + DB status

Original endpoints preserved and improved:
  GET  /                      — serves index.html
  POST /api/search            — DB-first search, live scrape if stale
"""
import os, math, threading, logging
import requests as req
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS

from database import init_db, get_db_stats, add_alert
from scraper  import run_scraper, full_refresh

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "sk-ant-api03-xxxxxxxxxxxxxxxx")
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"

_CACHE    = {}
_NEXT_SID = 1
PAGE_SIZE = 25


# ── Startup ───────────────────────────────────────────────────────────────────
def _startup():
    init_db()
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        sched = BackgroundScheduler()
        sched.add_job(
            lambda: threading.Thread(target=full_refresh, daemon=True).start(),
            "interval", hours=6, id="auto_refresh"
        )
        sched.start()
        logger.info("APScheduler running — auto-refresh every 6 h")
    except Exception as e:
        logger.warning("APScheduler unavailable: %s", e)

_startup()


# ── Static ────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory(".", "index.html")

@app.route("/<path:filename>")
def static_files(filename):
    return send_from_directory(".", filename)


# ── Search ────────────────────────────────────────────────────────────────────
@app.route("/api/search", methods=["POST"])
def search_jobs():
    global _NEXT_SID
    body = request.get_json(force=True)
    raw  = body.get("max_results", 25)
    if str(raw).lower() in ("unlimited","-1","all"):
        max_r = -1
    else:
        try:    max_r = int(raw)
        except: max_r = 25

    filters = {
        "department":              body.get("department","CSE"),
        "opportunity_type":        body.get("opportunity_type","Fresher Jobs"),
        "locations":               body.get("locations",["Hyderabad"]),
        "roles":                   body.get("roles",[]),
        "min_salary_lpa":          body.get("min_salary_lpa"),
        "employment_types":        body.get("employment_types",[]),
        "work_modes":              body.get("work_modes",[]),
        "company_types":           body.get("company_types",[]),
        "include_unpaid":          body.get("include_unpaid",True),
        "salary_not_disclosed_ok": body.get("salary_not_disclosed_ok",True),
    }
    try:
        result = run_scraper(filters, max_r)
        jobs   = result["jobs"]
        stats  = result["stats"]
        sid    = _NEXT_SID; _NEXT_SID += 1
        _CACHE[sid] = jobs
        if len(_CACHE) > 30: del _CACHE[min(_CACHE)]
        total = len(jobs)
        pages = max(1, math.ceil(total / PAGE_SIZE))
        return jsonify({
            "success": True,
            "jobs":    jobs[:PAGE_SIZE],
            "stats":   stats,
            "pagination": {"search_id":sid,"page":1,"page_size":PAGE_SIZE,
                           "total_jobs":total,"total_pages":pages,"has_more":pages>1}
        })
    except Exception as e:
        logger.exception("Search error")
        return jsonify({"success":False,"error":str(e)}), 500


# ── Pagination ────────────────────────────────────────────────────────────────
@app.route("/api/search/page", methods=["POST"])
def search_page():
    body = request.get_json(force=True)
    sid  = body.get("search_id")
    page = int(body.get("page", 2))
    if sid not in _CACHE:
        return jsonify({"success":False,"error":"Session expired — search again."}), 404
    jobs  = _CACHE[sid]
    total = len(jobs); pages = max(1, math.ceil(total/PAGE_SIZE))
    s     = (page-1)*PAGE_SIZE
    return jsonify({"success":True,"jobs":jobs[s:s+PAGE_SIZE],
                    "pagination":{"search_id":sid,"page":page,"page_size":PAGE_SIZE,
                                  "total_jobs":total,"total_pages":pages,"has_more":page<pages}})


# ── DB stats + refresh ────────────────────────────────────────────────────────
@app.route("/api/db/stats", methods=["GET"])
def db_stats():
    try:    return jsonify({"success":True, **get_db_stats()})
    except Exception as e: return jsonify({"success":False,"error":str(e)}), 500

@app.route("/api/db/refresh", methods=["POST"])
def db_refresh():
    body  = request.get_json(force=True) or {}
    threading.Thread(
        target=full_refresh,
        kwargs={"roles":body.get("roles"), "locations":body.get("locations")},
        daemon=True
    ).start()
    return jsonify({"success":True,"message":"Background refresh started."})


# ── Alert subscription ────────────────────────────────────────────────────────
@app.route("/api/alerts/subscribe", methods=["POST"])
def subscribe():
    body  = request.get_json(force=True)
    email = (body.get("email") or "").strip()
    roles = body.get("roles",[])
    locs  = body.get("locations",[])
    msal  = body.get("min_salary_lpa")
    if not email or "@" not in email:
        return jsonify({"success":False,"error":"Valid email required."}), 400
    if not roles:
        return jsonify({"success":False,"error":"Select at least one role."}), 400
    try:
        aid = add_alert(email, roles, locs, msal)
        return jsonify({"success":True,"alert_id":aid,
                        "message":f"Alert saved! You'll be notified at {email} when new jobs match."})
    except Exception as e:
        return jsonify({"success":False,"error":str(e)}), 500


# ── Chat ──────────────────────────────────────────────────────────────────────
@app.route("/api/chat", methods=["POST"])
def chat():
    body    = request.get_json(force=True)
    msgs    = body.get("messages",[])
    system  = body.get("system_prompt","You are a helpful career assistant.")
    if not msgs: return jsonify({"success":False,"error":"No messages."}), 400
    if not ANTHROPIC_API_KEY or ANTHROPIC_API_KEY == "YOUR_API_KEY_HERE":
        return jsonify({"success":False,
                        "error":"Set ANTHROPIC_API_KEY in server.py or as an env var."}), 400
    try:
        r = req.post(ANTHROPIC_API_URL,
            json={"model":"claude-sonnet-4-6","max_tokens":1024,"system":system,"messages":msgs},
            headers={"x-api-key":ANTHROPIC_API_KEY,"anthropic-version":"2023-06-01",
                     "content-type":"application/json"}, timeout=30)
        r.raise_for_status()
        return jsonify({"success":True,"reply":r.json()["content"][0]["text"]})
    except req.exceptions.HTTPError as e:
        try:    msg = e.response.json().get("error",{}).get("message",str(e))
        except: msg = str(e)
        return jsonify({"success":False,"error":msg}), 500
    except Exception as e:
        return jsonify({"success":False,"error":str(e)}), 500


# ── Health ────────────────────────────────────────────────────────────────────
@app.route("/api/health", methods=["GET"])
def health():
    try:
        s = get_db_stats()
        return jsonify({"status":"ok","db_jobs":s["total_active_jobs"],"last_scraped":s["last_scraped"]})
    except:
        return jsonify({"status":"ok"})


if __name__ == "__main__":
    print("\n✅  CareerBot — Session 1 build")
    print("   http://localhost:5000")
    print("   /api/search              POST — search (DB-first, scrapes if needed)")
    print("   /api/search/page         POST — pagination")
    print("   /api/db/stats            GET  — cached job counts by source")
    print("   /api/db/refresh          POST — trigger background refresh now")
    print("   /api/alerts/subscribe    POST — save email alert")
    print("   /api/chat                POST — CareerBot AI (needs ANTHROPIC_API_KEY)")
    print("   /api/health              GET  — server + DB health\n")
    app.run(debug=True, port=5000)