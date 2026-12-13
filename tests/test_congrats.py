"""Collecta tests: congratulations for members who paid off dues.

The app never sends anything itself — it prepares a message and
hands it to the treasurer's own apps via WhatsApp / sms / mailto
links. These tests pin the trigger rule, the link building, and
the contact fields those links depend on.
"""
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("COLLECTA_TODAY", "2026-12-12")

import dues
from app import POSTGRES_BOOT_STATEMENTS, create_app, run_postgres_boot_fixes
from models import Member, db


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/test.db",
            "SECRET_KEY": "test",
            "TESTING": True,
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def signup(client):
    return client.post(
        "/signup",
        data={"name": "Test Treasurer", "email": "t@example.org", "password": "secret1"},
    )


def make_association(client, name="Test Ministry"):
    resp = client.post("/associations", data={"name": name, "currency": "USD"})
    return int(resp.headers["Location"].rsplit("/", 1)[1])


def make_year(client, assoc_id):
    resp = client.post(
        f"/associations/{assoc_id}/years",
        data={
            "year": "2026",
            "rhythm": "monthly",
            "monthly_amount": "15",
            "annual_amount": "",
            "upfront_rate": "150",
        },
    )
    return int(resp.headers["Location"].rsplit("/", 1)[1])


def add_member(client, assoc_id, name, phone="", email=""):
    return client.post(
        f"/associations/{assoc_id}/members",
        data={"name": name, "phone": phone, "email": email},
    )


def member_id(app, assoc_id, name):
    with app.app_context():
        return Member.query.filter_by(association_id=assoc_id, name=name).first().id


def pay(client, year_id, mid, amount, when="2026-06-10"):
    return client.post(
        f"/years/{year_id}/members/{mid}/payments/new",
        data={"amount": str(amount), "date": when, "method": "Zelle", "note": ""},
    )


def setup_member(client, app, name="Ama Serwaa", phone="", email=""):
    """Association + 2026 year ($15/mo, $150 upfront) + one member."""
    signup(client)
    assoc_id = make_association(client)
    year_id = make_year(client, assoc_id)
    add_member(client, assoc_id, name, phone=phone, email=email)
    return assoc_id, year_id, member_id(app, assoc_id, name)


# ---------------- the trigger rule ----------------


def test_completing_payment_lands_on_congratulations(client, app):
    _, year_id, mid = setup_member(client, app)
    resp = pay(client, year_id, mid, 165)  # $165 of $180 — not done
    assert resp.headers["Location"].endswith(f"/members/{mid}")
    resp = pay(client, year_id, mid, 15)  # the completing $15
    assert resp.headers["Location"].endswith(f"/members/{mid}/congratulate")


def test_non_completing_payment_uses_the_normal_flow(client, app):
    _, year_id, mid = setup_member(client, app)
    resp = pay(client, year_id, mid, 15)
    assert resp.headers["Location"].endswith(f"/members/{mid}")
    assert "congratulate" not in resp.headers["Location"]


def test_extra_payment_after_payoff_does_not_retrigger(client, app):
    _, year_id, mid = setup_member(client, app)
    resp = pay(client, year_id, mid, 180)
    assert resp.headers["Location"].endswith("/congratulate")
    resp = pay(client, year_id, mid, 10)  # already paid in full
    assert resp.headers["Location"].endswith(f"/members/{mid}")
    assert "congratulate" not in resp.headers["Location"]


def test_upfront_payoff_also_triggers(client, app):
    _, year_id, mid = setup_member(client, app)
    client.post(
        f"/years/{year_id}/members/{mid}/plan", data={"plan": "upfront"}
    )
    resp = pay(client, year_id, mid, 150)
    assert resp.headers["Location"].endswith("/congratulate")


def test_editing_a_payment_to_full_never_triggers(client, app):
    _, year_id, mid = setup_member(client, app)
    pay(client, year_id, mid, 15)
    with app.app_context():
        from models import MemberYear, Payment

        my = MemberYear.query.filter_by(dues_year_id=year_id, member_id=mid).first()
        payment_id = my.payments[0].id
    resp = client.post(
        f"/payments/{payment_id}/edit",
        data={"amount": "180", "date": "2026-06-10", "method": "Zelle", "note": ""},
    )
    assert "congratulate" not in resp.headers["Location"]


# ---------------- the message and the links ----------------


def test_default_message_text():
    message = dues.congrats_message("Ama Serwaa", 2026, "Test Ministry")
    assert message == (
        "Congratulations, Ama Serwaa! 🎉 Your 2026 dues for Test Ministry "
        "are fully paid. Thank you for your faithfulness and support. "
        "God bless you!"
    )
    assert dues.congrats_subject(2026, "Test Ministry") == (
        "Your 2026 dues are paid in full — Test Ministry"
    )


def test_whatsapp_digits_rules():
    assert dues.whatsapp_digits("6125550100") == "16125550100"  # bare US 10
    assert dues.whatsapp_digits("+1 (612) 555-0100") == "16125550100"
    assert dues.whatsapp_digits("233 24 123 4567") == "233241234567"  # Ghana
    assert dues.whatsapp_digits("") is None
    assert dues.whatsapp_digits(None) is None
    assert dues.whatsapp_digits("123") is None


def test_link_builders_encode_the_message():
    message = "Hi Ama & friends 🎉 dues done!"
    wa = dues.whatsapp_link("612 555 0100", message)
    assert wa.startswith("https://wa.me/16125550100?text=")
    assert "%20" in wa and "%26" in wa and "%F0%9F%8E%89" in wa
    assert " " not in wa

    sms = dues.sms_link("+1 (612) 555-0100", message)
    assert sms.startswith("sms:+16125550100?&body=")
    assert "%20" in sms

    mail = dues.email_link("ama@example.org", "Your 2026 dues — Test", message)
    assert mail.startswith("mailto:ama@example.org?subject=Your%202026%20dues")
    assert "&body=" in mail and "%20" in mail

    assert dues.whatsapp_link("", message) is None
    assert dues.sms_link("", message) is None
    assert dues.email_link("", "s", message) is None


# ---------------- the congratulations screen ----------------


def test_screen_with_contacts_shows_all_send_actions(client, app):
    _, year_id, mid = setup_member(
        client, app, phone="+1 (612) 555-0100", email="ama@example.org"
    )
    pay(client, year_id, mid, 180)
    resp = client.get(f"/years/{year_id}/members/{mid}/congratulate")
    html = resp.get_data(as_text=True)
    assert "Ama Serwaa has paid off their 2026 dues 🎉" in html
    assert "Congratulations, Ama Serwaa! 🎉" in html
    assert "wa.me/16125550100" in html
    assert "sms:+16125550100" in html
    assert "mailto:ama@example.org" in html
    assert "Copy message" in html
    assert "Done" in html


def test_screen_without_contacts_is_copy_only_with_hint(client, app):
    assoc_id, year_id, mid = setup_member(client, app)
    pay(client, year_id, mid, 180)
    resp = client.get(f"/years/{year_id}/members/{mid}/congratulate")
    html = resp.get_data(as_text=True)
    # No send anchors are rendered (the strings inside the page's
    # link-rebuilding script do not count — only real hrefs do).
    assert 'href="https://wa.me/' not in html
    assert 'href="sms:' not in html
    assert 'href="mailto:' not in html
    assert "Copy message" in html
    assert f"/associations/{assoc_id}/members/{mid}/edit" in html


def test_year_page_congratulate_action_only_for_paid_members(client, app):
    signup(client)
    assoc_id = make_association(client)
    year_id = make_year(client, assoc_id)
    add_member(client, assoc_id, "Paid Pam")
    add_member(client, assoc_id, "Owing Olive")
    pay(client, year_id, member_id(app, assoc_id, "Paid Pam"), 180)
    resp = client.get(f"/years/{year_id}")
    html = resp.get_data(as_text=True)
    assert html.count("Congratulate") == 1
    assert f"/members/{member_id(app, assoc_id, 'Paid Pam')}/congratulate" in html


def test_statement_paid_in_full_line(client, app):
    _, year_id, mid = setup_member(client, app)
    resp = client.get(f"/years/{year_id}/members/{mid}/statement")
    assert "Paid in full — thank you!" not in resp.get_data(as_text=True)
    pay(client, year_id, mid, 180)
    resp = client.get(f"/years/{year_id}/members/{mid}/statement")
    assert "Paid in full — thank you!" in resp.get_data(as_text=True)


# ---------------- contact fields ----------------


def test_contact_fields_save_on_add_and_edit(client, app):
    signup(client)
    assoc_id = make_association(client)
    add_member(
        client, assoc_id, "Ama Serwaa",
        phone="612 555 0100", email="AMA@example.org",
    )
    mid = member_id(app, assoc_id, "Ama Serwaa")
    with app.app_context():
        member = db.session.get(Member, mid)
        assert member.phone == "612 555 0100"
        assert member.email == "ama@example.org"  # stored lowercased

    resp = client.get(f"/associations/{assoc_id}/members/{mid}/edit")
    html = resp.get_data(as_text=True)
    assert "612 555 0100" in html and "ama@example.org" in html

    client.post(
        f"/associations/{assoc_id}/members/{mid}/edit",
        data={"name": "Ama Serwaa", "phone": "", "email": "new@example.org"},
    )
    with app.app_context():
        member = db.session.get(Member, mid)
        assert member.phone is None
        assert member.email == "new@example.org"


def test_paste_a_list_leaves_contacts_blank(client, app):
    signup(client)
    assoc_id = make_association(client)
    client.post(
        f"/associations/{assoc_id}/members/paste",
        data={"names": "Pasted Pat\nPasted Paul"},
    )
    with app.app_context():
        for member in Member.query.filter_by(association_id=assoc_id).all():
            assert member.phone is None and member.email is None


# ---------------- the boot-time Postgres fixes ----------------


class _FakeConn:
    def __init__(self):
        self.statements = []

    def execute(self, clause):
        self.statements.append(str(clause))


class _FakeBegin:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *exc):
        return False


class _FakeEngine:
    def __init__(self, dialect_name, conn):
        self.dialect = SimpleNamespace(name=dialect_name)
        self._conn = conn

    def begin(self):
        return _FakeBegin(self._conn)


def test_boot_fixes_issue_member_column_alters_on_postgres(app):
    conn = _FakeConn()
    engine = _FakeEngine("postgresql", conn)
    with app.app_context():
        issued = run_postgres_boot_fixes(engine)
    assert issued == POSTGRES_BOOT_STATEMENTS
    joined = "\n".join(conn.statements)
    assert "ALTER TABLE member ADD COLUMN IF NOT EXISTS phone VARCHAR(40)" in joined
    assert "ALTER TABLE member ADD COLUMN IF NOT EXISTS email VARCHAR(255)" in joined
    assert "password_hash" in joined


def test_boot_fixes_do_nothing_on_sqlite(app):
    conn = _FakeConn()
    engine = _FakeEngine("sqlite", conn)
    with app.app_context():
        assert run_postgres_boot_fixes(engine) == []
    assert conn.statements == []
