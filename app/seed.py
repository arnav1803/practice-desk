"""Demo seed: two independent firms, four client workspaces, role-separated users, and the fixtures.

Idempotent: does nothing if the demo owner already exists. Run with PD_SEED_DEMO=1 (the Docker image
does this) or `python -m app.seed`. All accounts share PD_DEMO_PASSWORD (default: demo-pass-2026).
"""
from __future__ import annotations

from pathlib import Path

from .config import get_settings
from .db import connect, new_id, now, transaction
from .security import hash_password

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

FIRMS = {
    "Ledgerline Associates": {
        "users": [
            ("owner@ledgerline.demo", "Lina Owner", "owner", []),
            ("asha@ledgerline.demo", "Asha Accountant", "accountant", ["Juniper Transit", "Meridian Venue Works", "OCR Lab"]),
            ("ravi@ledgerline.demo", "Ravi Accountant", "accountant", ["Meridian Venue Works"]),
            ("dev@ledgerline.demo", "Dev Unassigned", "accountant", []),
            ("client@junipertransit.demo", "Juniper Client User", "client", ["Juniper Transit"]),
        ],
        "clients": {
            "Juniper Transit": ["01_Juniper_Transit/01_steel_tax_invoice.pdf", "01_Juniper_Transit/02_timber_handwritten_scan.pdf", "01_Juniper_Transit/03_safety_footwear_invoice.pdf"],
            "Meridian Venue Works": [
                "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
                "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf",
                "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf",
                "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf",
            ],
            "OCR Lab": ["04_OCR_And_Recovery/01_text_invoice.pdf", "04_OCR_And_Recovery/03_scanned_invoice.png"],
        },
    },
    "Northstar Tax Co": {
        "users": [
            ("owner@northstar.demo", "Nora Owner", "owner", []),
            ("mei@northstar.demo", "Mei Accountant", "accountant", ["Cedar Fulfilment"]),
        ],
        "clients": {
            "Cedar Fulfilment": [
                "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf",
                "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf",
                "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf",
            ],
        },
    },
}


def seed_demo(upload_fixtures: bool = True) -> dict:
    from .api.documents import ingest_file

    password = get_settings().demo_password
    ids: dict = {"firms": {}, "clients": {}, "users": {}}
    with connect() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email='owner@ledgerline.demo'").fetchone():
            for r in conn.execute("SELECT id, name FROM firms"):
                ids["firms"][r["name"]] = r["id"]
            for r in conn.execute("SELECT id, name FROM clients"):
                ids["clients"][r["name"]] = r["id"]
            for r in conn.execute("SELECT id, email FROM users"):
                ids["users"][r["email"]] = r["id"]
            return ids
        pw_hash = hash_password(password)
        with transaction(conn):
            for firm_name, spec in FIRMS.items():
                firm_id = new_id("frm")
                ids["firms"][firm_name] = firm_id
                conn.execute("INSERT INTO firms (id, name, created_at) VALUES (?,?,?)", (firm_id, firm_name, now()))
                for client_name in spec["clients"]:
                    cid = new_id("cli")
                    ids["clients"][client_name] = cid
                    conn.execute("INSERT INTO clients (id, firm_id, name, created_at) VALUES (?,?,?,?)", (cid, firm_id, client_name, now()))
                    conn.execute("INSERT INTO client_index_state (client_id, version, updated_at) VALUES (?,0,?)", (cid, now()))
                for email, name, role, assigned in spec["users"]:
                    uid = new_id("usr")
                    ids["users"][email] = uid
                    conn.execute("INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?,?,?,?,?)", (uid, email, name, pw_hash, now()))
                    conn.execute("INSERT INTO memberships (firm_id, user_id, role, created_at) VALUES (?,?,?,?)", (firm_id, uid, role, now()))
                    for client_name in assigned:
                        conn.execute("INSERT INTO assignments (client_id, user_id, created_at) VALUES (?,?,?)", (ids["clients"][client_name], uid, now()))
        if upload_fixtures:
            for firm_name, spec in FIRMS.items():
                for client_name, files in spec["clients"].items():
                    for rel in files:
                        p = FIXTURES / rel
                        if p.exists():
                            ingest_file(conn, ids["firms"][firm_name], ids["clients"][client_name], p.name, p.read_bytes(), "bat_seed")
    return ids


if __name__ == "__main__":
    from .db import init_db

    init_db()
    print(seed_demo())
