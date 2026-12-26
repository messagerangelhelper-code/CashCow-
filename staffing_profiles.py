"""Staffing types for the CashCow Business staffing connector.

Each type has its job titles (roles), the documents a worker must have current to take a shift in that role,
and the words the pages use ("nurse"/"facility", "officer"/"client site"...). An agency picks one type, and can
add its own job titles and required documents ("custom roles"), which are added on top (or used alone with Custom).
Document names are what agencies in Texas usually ask for; the agency decides what it actually verifies.
"""

import business as B

PROFILES = {
    "nursing": {
        "label": "Nurses (RN, LPN, CNA)", "worker": "nurse", "workers": "nurses", "place": "facility", "places": "facilities",
        "roles": {
            "RN": ["RN license", "CPR / BLS", "TB test"],
            "LPN": ["LPN license", "CPR / BLS", "TB test"],
            "CNA": ["CNA certificate", "CPR / BLS", "TB test"],
        }},
    "security": {
        "label": "Security guards", "worker": "officer", "workers": "officers", "place": "client site", "places": "client sites",
        "roles": {
            "Unarmed officer": ["Security license (Level II)", "Background check"],
            "Armed officer": ["Security license (Level III)", "Background check"],
            "Personal protection officer": ["Personal protection license (Level IV)", "Background check"],
        }},
    "labor": {
        "label": "Warehouse & general labor", "worker": "worker", "workers": "workers", "place": "job site", "places": "job sites",
        "roles": {
            "General laborer": ["Photo ID", "Safety training"],
            "Warehouse associate": ["Photo ID"],
            "Forklift operator": ["Forklift certification", "Photo ID"],
            "Machine operator": ["Photo ID", "Safety training"],
        }},
    "caregivers": {
        "label": "Home care & caregivers", "worker": "caregiver", "workers": "caregivers", "place": "client", "places": "clients",
        "roles": {
            "Caregiver / PCA": ["Caregiver training", "Background check", "TB test"],
            "Companion": ["Background check"],
            "Home health aide": ["HHA certificate", "CPR / BLS", "TB test", "Background check"],
        }},
    "cleaning": {
        "label": "Cleaning & janitorial", "worker": "cleaner", "workers": "cleaners", "place": "client site", "places": "client sites",
        "roles": {
            "Cleaner": ["Background check"],
            "Janitor": ["Background check"],
            "Cleaning supervisor": ["Background check", "Safety training"],
        }},
    "hospitality": {
        "label": "Hotels, events & restaurants", "worker": "worker", "workers": "workers", "place": "venue", "places": "venues",
        "roles": {
            "Server": ["Food handler card", "TABC certification"],
            "Bartender": ["TABC certification", "Food handler card"],
            "Cook": ["Food handler card"],
            "Dishwasher": ["Food handler card"],
            "Housekeeper": ["Background check"],
            "Event staff": [],
        }},
    "construction": {
        "label": "Construction trades", "worker": "worker", "workers": "workers", "place": "job site", "places": "job sites",
        "roles": {
            "Construction laborer": ["OSHA 10"],
            "Carpenter": ["OSHA 10"],
            "Electrician": ["Electrician license", "OSHA 10"],
            "Plumber": ["Plumbing license", "OSHA 10"],
            "HVAC technician": ["HVAC license (ACR)", "OSHA 10"],
            "Site supervisor": ["OSHA 30"],
        }},
    "drivers": {
        "label": "Drivers & delivery", "worker": "driver", "workers": "drivers", "place": "customer", "places": "customers",
        "roles": {
            "Driver (non-CDL)": ["Driver license", "Motor vehicle record"],
            "Delivery driver": ["Driver license", "Auto insurance"],
            "CDL Class A driver": ["CDL Class A", "DOT medical card", "Motor vehicle record", "Drug screen"],
            "CDL Class B driver": ["CDL Class B", "DOT medical card", "Motor vehicle record", "Drug screen"],
        }},
    "schools": {
        "label": "Schools & substitutes", "worker": "staff member", "workers": "staff", "place": "school", "places": "schools",
        "roles": {
            "Substitute teacher": ["Substitute certificate", "Fingerprint background check"],
            "Teacher": ["Teaching certificate", "Fingerprint background check"],
            "Teacher aide": ["Educational aide certificate", "Fingerprint background check"],
            "School bus driver": ["CDL Class B", "School bus certification", "Fingerprint background check"],
        }},
    "custom": {
        "label": "Custom (my own job titles)", "worker": "worker", "workers": "workers", "place": "client", "places": "clients",
        "roles": {}},
}
EXTRA_KINDS = ["Background check", "Drug screen", "Photo ID", "CPR / BLS", "Covid / flu vaccine", "ACLS", "Other"]
MAX_CUSTOM_ROLES = 15
MAX_DOCS_PER_ROLE = 8


def clean_custom(raw) -> dict:
    """{"Role": ["Doc", ...]} from what the agency typed, trimmed to safe sizes."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for role, docs in list(raw.items())[:MAX_CUSTOM_ROLES]:
        role = " ".join(str(role).split())[:40]
        if not role:
            continue
        docs = docs if isinstance(docs, list) else []
        out[role] = [" ".join(str(d).split())[:40] for d in docs if str(d).strip()][:MAX_DOCS_PER_ROLE]
    return out


def build(profile: str, custom: dict) -> dict:
    p = PROFILES.get(profile) or PROFILES["nursing"]
    roles = dict(p["roles"])
    roles.update(clean_custom(custom or {}))
    kinds = []
    for docs in roles.values():
        for d in docs:
            if d not in kinds:
                kinds.append(d)
    for d in EXTRA_KINDS:
        if d not in kinds:
            kinds.append(d)
    return {"profile": profile if profile in PROFILES else "nursing", "label": p["label"], "roles": roles, "kinds": kinds,
            "words": {k: p[k] for k in ("worker", "workers", "place", "places")}, "custom": clean_custom(custom or {})}


async def rules_for(owner: str) -> dict:
    row = (await B._db("GET", f"biz_accounts?owner_id=eq.{owner}&select=staffing_profile,custom_roles")) or [{}]
    return build(row[0].get("staffing_profile") or "nursing", row[0].get("custom_roles") or {})


def choices() -> list:
    return [{"key": k, "label": v["label"]} for k, v in PROFILES.items()]
