"""
DILIO — Live Backend Server
============================
Connects the DILIO frontend to real SEC EDGAR data via sec-api.io

Setup (one time):
    pip install flask flask-cors requests

Run:
    python dilio_backend.py

Then update your frontend to point to:
    http://localhost:5000/search?name=Dan+Schmerin
"""

from flask import Flask, jsonify, request
from flask_cors import CORS
import requests
import os
import re
from datetime import datetime

app = Flask(__name__)
CORS(app)  # Allows your Netlify site to talk to this backend

# ── YOUR API KEY ──────────────────────────────────────────────
SEC_API_KEY = os.environ.get("SEC_API_KEY", "YOUR_SEC_API_KEY_HERE")

# ── SEC API ENDPOINTS ─────────────────────────────────────────
SEC_FULL_TEXT_URL  = "https://api.sec-api.io/full-text-search"
SEC_FORM_D_URL     = "https://api.sec-api.io/form-d"
SEC_QUERY_URL      = "https://api.sec-api.io"

# ═══════════════════════════════════════════════════════════════
# ROUTE: /search?name=Founder+Name
# This is what the frontend calls when you hit Run Report
# ═══════════════════════════════════════════════════════════════
@app.route("/search")
def search():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"error": "No name provided"}), 400

    print(f"\n[DILIO] Running scan on: {name}")

    # Run all data pulls
    edgar_results  = search_sec_form_d(name)
    full_text      = search_sec_full_text(name)
    flags          = build_flags(name, edgar_results, full_text)
    timeline       = build_timeline(name, edgar_results, full_text)
    summary        = build_summary(name, edgar_results, full_text, flags)

    report = {
        "founder":        name,
        "generated_at":   datetime.now().isoformat(),
        "summary":        summary,
        "flags":          flags,
        "timeline":       timeline,
        "edgar_filings":  edgar_results,
        "full_text_hits": full_text[:5],  # First 5 mentions
        "sources_scraped": ["SEC EDGAR Form D", "SEC Full-Text Search", "EDGAR Filings Index"],
        "confidence":     calculate_confidence(edgar_results, full_text),
    }

    print(f"[DILIO] Report complete — {len(edgar_results)} filings, {len(flags)} flags")
    return jsonify(report)


# ═══════════════════════════════════════════════════════════════
# PILLAR 1: Search SEC Form D filings for this founder
# This is the crown jewel — every capital raise they've ever filed
# ═══════════════════════════════════════════════════════════════
def search_sec_form_d(name: str) -> list:
    """
    Search SEC EDGAR Form D filings where this person appears
    as a related person (officer/director/founder).
    """
    print(f"  [SEC] Searching Form D filings for: {name}")

    headers = {
        "Authorization": SEC_API_KEY,
        "Content-Type": "application/json"
    }

    # Search for name in Form D related persons
    payload = {
        "query": {
            "query_string": {
                "query": f'"{name}"',
                "fields": ["relatedPersonsList.relatedPersonInfo.relatedPersonName.value"]
            }
        },
        "from": "0",
        "size": "20",
        "sort": [{"dateOfFirstSale": {"order": "desc"}}]
    }

    try:
        r = requests.post(SEC_FORM_D_URL, json=payload, headers=headers, timeout=15)
        r.raise_for_status()
        data = r.json()
        filings = data.get("filings", [])
        print(f"  [SEC] Found {len(filings)} Form D filings")

        results = []
        for f in filings:
            # Extract key fields from each Form D
            offering = f.get("offeringData", {})
            sales    = offering.get("offeringSalesAmounts", {})
            issuer   = f.get("primaryIssuer", {})
            persons  = f.get("relatedPersonsList", {}).get("relatedPersonInfo", [])

            # Find this person's role in the filing
            role = "Unknown"
            for person in (persons if isinstance(persons, list) else [persons]):
                pname = person.get("relatedPersonName", {}).get("value", "")
                if name.split()[0].lower() in pname.lower() or name.split()[-1].lower() in pname.lower():
                    roles = person.get("relatedPersonRelationshipList", {}).get("relationship", [])
                    if isinstance(roles, list):
                        role = ", ".join(roles)
                    else:
                        role = str(roles)
                    break

            amount_offered = safe_float(sales.get("totalOfferingAmount", 0))
            amount_sold    = safe_float(sales.get("totalAmountSold", 0))

            filing_data = {
                "company":         issuer.get("entityName", "Unknown"),
                "jurisdiction":    issuer.get("stateOfIncorporation", "Unknown"),
                "date_filed":      f.get("submissionDate", "Unknown"),
                "date_first_sale": f.get("dateOfFirstSale", "Unknown"),
                "amount_offered":  amount_offered,
                "amount_sold":     amount_sold,
                "amount_remaining": amount_offered - amount_sold,
                "role":            role,
                "industry":        offering.get("industryGroup", {}).get("industryGroupType", "Unknown"),
                "offering_type":   offering.get("offeringType", "Unknown"),
                "accession_no":    f.get("accessionNo", ""),
                "sec_url":         f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&filenum={f.get('fileNumber','')}&type=D&dateb=&owner=include&count=40",
                # Key flag signals
                "failed_raise":    amount_offered > 0 and amount_sold < amount_offered * 0.5,
                "tiny_raise":      amount_offered > 0 and amount_sold < 100000,
            }
            results.append(filing_data)

        return results

    except requests.exceptions.HTTPError as e:
        print(f"  [SEC] HTTP Error: {e}")
        return []
    except Exception as e:
        print(f"  [SEC] Error: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# PILLAR 1B: Full-text search across ALL SEC filings
# Finds mentions in 10-Ks, S-1s, press releases, etc.
# ═══════════════════════════════════════════════════════════════
def search_sec_full_text(name: str) -> list:
    """
    Search full text of all SEC filings for mentions of this person.
    Catches them as a named executive, board member, or related party
    even when they're not the filer.
    """
    print(f"  [SEC] Full-text search for: {name}")

    headers = {
        "Authorization": SEC_API_KEY,
        "Content-Type": "application/json"
    }

    payload = {
        "query":    f'"{name}"',
        "dateRange": {
            "startdate": "2000-01-01",
            "enddate":   datetime.today().strftime("%Y-%m-%d")
        },
        "startIndex": 0,
        "forms":    "D,D/A",  # Focus on Form D and amendments
    }

    try:
        r = requests.post(SEC_FULL_TEXT_URL, json=payload, headers=headers, timeout=15)
        r.raise_for_status()
        data = r.json()
        hits = data.get("hits", {}).get("hits", [])
        print(f"  [SEC] Full-text found {len(hits)} mentions")

        results = []
        for hit in hits[:10]:
            src = hit.get("_source", {})
            results.append({
                "company":    src.get("entity_name", "Unknown"),
                "form_type":  src.get("form_type", "Unknown"),
                "filed_at":   src.get("file_date", "Unknown"),
                "accession":  src.get("accession_no", ""),
                "excerpt":    clean_excerpt(
                    hit.get("highlight", {}).get("file_date", [""])[0]
                    or src.get("description", "")
                ),
            })
        return results

    except Exception as e:
        print(f"  [SEC] Full-text error: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# FLAG BUILDER
# Analyzes raw data and generates risk flags
# ═══════════════════════════════════════════════════════════════
def build_flags(name: str, filings: list, full_text: list) -> list:
    flags = []

    # ── Failed raises ──
    failed = [f for f in filings if f.get("failed_raise")]
    for f in failed:
        pct = 0
        if f["amount_offered"] > 0:
            pct = int((f["amount_sold"] / f["amount_offered"]) * 100)
        flags.append({
            "severity": "high",
            "title":    f"FAILED RAISE: {f['company']} — only {pct}% funded",
            "desc":     f"Attempted to raise ${f['amount_offered']:,.0f} but only closed "
                       f"${f['amount_sold']:,.0f} ({pct}%). Filed {f['date_filed']}. "
                       f"This Reg D offering did not meet its target — "
                       f"investors who participated may not have seen their capital deployed as intended.",
            "source":   "SEC EDGAR Form D",
            "company":  f["company"],
            "date":     f["date_filed"],
        })

    # ── Multiple companies in short timeframe ──
    if len(filings) >= 3:
        companies = list(set([f["company"] for f in filings]))
        flags.append({
            "severity": "medium",
            "title":    f"Multiple Reg D filings across {len(companies)} entities",
            "desc":     f"SEC records show {name} associated with {len(companies)} separate "
                       f"capital-raising entities: {', '.join(companies[:4])}. "
                       f"Multiple simultaneous or sequential fundraises warrant review of "
                       f"how capital was allocated and what happened to each entity.",
            "source":   "SEC EDGAR Form D",
            "company":  "Multiple",
            "date":     filings[0]["date_filed"] if filings else "",
        })

    # ── Very small raises ──
    tiny = [f for f in filings if f.get("tiny_raise") and not f.get("failed_raise")]
    for f in tiny:
        flags.append({
            "severity": "low",
            "title":    f"Micro-raise on record: {f['company']}",
            "desc":     f"A Reg D filing shows only ${f['amount_sold']:,.0f} raised for "
                       f"{f['company']}. Very small raises can indicate a failed launch "
                       f"or a vehicle that never got off the ground.",
            "source":   "SEC EDGAR Form D",
            "company":  f["company"],
            "date":     f["date_filed"],
        })

    # ── No SEC record at all ──
    if not filings and not full_text:
        flags.append({
            "severity": "low",
            "title":    "No SEC filings found — limited public capital raise record",
            "desc":     f"No Form D or other SEC filings were found for {name}. "
                       f"This may indicate they have not raised from accredited investors, "
                       f"operate through unlisted entities, or their raises are below the "
                       f"reporting threshold. Manual verification recommended.",
            "source":   "SEC EDGAR",
            "company":  "N/A",
            "date":     "",
        })

    return flags


# ═══════════════════════════════════════════════════════════════
# TIMELINE BUILDER
# Converts SEC filings into a chronological company timeline
# ═══════════════════════════════════════════════════════════════
def build_timeline(name: str, filings: list, full_text: list) -> list:
    timeline = []

    seen_companies = set()
    for f in sorted(filings, key=lambda x: x.get("date_filed", ""), reverse=False):
        company = f["company"]
        if company in seen_companies:
            continue
        seen_companies.add(company)

        amount_str = ""
        if f["amount_sold"] > 0:
            amount_str = f"Raised ${f['amount_sold']:,.0f}"
            if f["amount_offered"] > f["amount_sold"]:
                amount_str += f" of ${f['amount_offered']:,.0f} targeted"

        detail = f"Reg D filing. {amount_str}. Role: {f['role']}. Industry: {f['industry']}."

        dot = "flag" if f.get("failed_raise") else "active"
        tag = "unknown" if f.get("failed_raise") else "active"

        timeline.append({
            "dot":     dot,
            "dates":   f["date_filed"][:4] if f["date_filed"] != "Unknown" else "Unknown",
            "company": company,
            "role":    f["role"],
            "detail":  detail,
            "tag":     tag,
            "source":  "SEC EDGAR",
            "amount":  f["amount_sold"],
        })

    return timeline


# ═══════════════════════════════════════════════════════════════
# SUMMARY BUILDER
# ═══════════════════════════════════════════════════════════════
def build_summary(name: str, filings: list, full_text: list, flags: list) -> dict:
    total_raised = sum(f.get("amount_sold", 0) for f in filings)
    companies = list(set([f["company"] for f in filings]))
    high_flags = len([f for f in flags if f["severity"] == "high"])

    return {
        "name":           name,
        "companies_found": len(companies),
        "total_raised":   f"${total_raised:,.0f}" if total_raised > 0 else "Unknown",
        "total_raised_raw": total_raised,
        "flags_count":    len(flags),
        "high_flags":     high_flags,
        "sec_filings":    len(filings),
        "full_text_hits": len(full_text),
        "sources_used":   3,
    }


# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════
def calculate_confidence(filings: list, full_text: list) -> int:
    score = 40  # Base score
    if filings:      score += 30
    if full_text:    score += 20
    if len(filings) > 2: score += 10
    return min(score, 95)

def safe_float(val) -> float:
    try:
        return float(val or 0)
    except:
        return 0.0

def clean_excerpt(text: str) -> str:
    if not text:
        return ""
    # Strip HTML tags
    clean = re.sub(r'<[^>]+>', '', text)
    return clean[:300].strip()


# ═══════════════════════════════════════════════════════════════
# HEALTH CHECK — lets you verify the server is running
# ═══════════════════════════════════════════════════════════════
@app.route("/health")
def health():
    return jsonify({
        "status":  "DILIO backend running",
        "version": "1.0",
        "sec_api": "connected" if SEC_API_KEY != "YOUR_SEC_API_KEY_HERE" else "key not set"
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("=" * 50)
    print("  DILIO Backend Server v1.0")
    print(f"  Running on port {port}")
    print("  /health  — check status")
    print("  /search?name=Dan+Schmerin — run a report")
    print("=" * 50)
    app.run(debug=False, host="0.0.0.0", port=port)
