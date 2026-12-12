"""Collecta tests: standing math, web flows, and budget math."""
import os
import re
from datetime import date

import pytest

os.environ.setdefault("COLLECTA_TODAY", "2026-12-12")

import dues
from app import create_app
from models import (
    Association,
    BudgetCategory,
    DuesYear,
    Expense,
    Member,
    MemberYear,
    Payment,
    User,
    db,
)

DEC = date(2026, 12, 12)


# ---------------- fixtures & helpers ----------------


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


def signup(client, email="treasurer@example.org", password="secret1"):
    return client.post(
        "/signup",
        data={"name": "Test Treasurer", "email": email, "password": password},
    )


def make_association(client, name="Test Ministry"):
    resp = client.post(
        "/associations", data={"name": name, "currency": "USD"}
    )
    return int(resp.headers["Location"].rsplit("/", 1)[1])


def make_year(client, assoc_id, **overrides):
    data = {
        "year": "2026",
        "rhythm": "monthly",
        "monthly_amount": "15",
        "annual_amount": "",
        "upfront_rate": "150",
    }
    data.update(overrides)
    resp = client.post(f"/associations/{assoc_id}/years", data=data)
    return int(resp.headers["Location"].rsplit("/", 1)[1])


def add_members(client, assoc_id, names):
    client.post(
        f"/associations/{assoc_id}/members/paste",
        data={"names": "\n".join(names)},
    )


def member_id(app, assoc_id, name):
    with app.app_context():
        member = Member.query.filter_by(association_id=assoc_id, name=name).first()
        return member.id


def pay(client, year_id, member_id_, amount, when="2026-06-10", method="Zelle"):
    return client.post(
        f"/years/{year_id}/members/{member_id_}/payments/new",
        data={"amount": str(amount), "date": when, "method": method, "note": ""},
    )


def monthly_year(monthly=1500, upfront=15000):
    return DuesYear(
        year=2026, rhythm="monthly",
        monthly_amount_cents=monthly, upfront_rate_cents=upfront,
    )


def standard_member_year():
    return MemberYear(plan="standard")


# ---------------- standing math ----------------


def test_monthly_expected_to_date_progression():
    year, my = monthly_year(), standard_member_year()
    assert dues.expected_to_date(my, year, date(2026, 1, 15)) == 1500
    assert dues.expected_to_date(my, year, date(2026, 6, 30)) == 9000
    assert dues.expected_to_date(my, year, date(2026, 12, 1)) == 18000


def test_monthly_expected_before_year_and_after_year():
    year, my = monthly_year(), standard_member_year()
    assert dues.expected_to_date(my, year, date(2025, 12, 31)) == 0
    assert dues.expected_to_date(my, year, date(2027, 2, 1)) == 18000


def test_annual_rhythm_expected_from_year_start():
    year = DuesYear(year=2026, rhythm="annual", annual_amount_cents=18000)
    my = standard_member_year()
    assert dues.expected_to_date(my, year, date(2025, 6, 1)) == 0
    assert dues.expected_to_date(my, year, date(2026, 1, 1)) == 18000
    assert dues.member_total(my, year) == 18000


def test_upfront_member_total_and_status():
    year = monthly_year()
    my = MemberYear(plan="upfront")
    assert dues.member_total(my, year) == 15000
    assert dues.expected_to_date(my, year, date(2026, 3, 1)) == 15000
    s = dues.standing(my, year, 15000, DEC)
    assert s["status"] == "Paid (upfront)"
    assert s["balance"] == 0


def test_custom_override_replaces_total():
    year = monthly_year()
    my = MemberYear(plan="custom", custom_total_cents=12000)
    assert dues.member_total(my, year) == 12000
    assert dues.expected_to_date(my, year, date(2026, 4, 1)) == 12000
    s = dues.standing(my, year, 12000, DEC)
    assert s["status"] == "Paid in full"


def test_partial_payments_accumulate_to_full():
    year, my = monthly_year(), standard_member_year()
    s = dues.standing(my, year, 9000, DEC)
    assert s["status"] == "Part-paid"
    assert s["balance"] == 9000
    s = dues.standing(my, year, 18000, DEC)
    assert s["status"] == "Paid in full"
    assert s["balance"] == 0


def test_overpayment_floors_balance_at_zero():
    year, my = monthly_year(), standard_member_year()
    s = dues.standing(my, year, 25000, DEC)
    assert s["status"] == "Paid in full"
    assert s["balance"] == 0
    assert s["behind"] == 0


def test_arrears_is_expected_to_date_minus_paid():
    year, my = monthly_year(), standard_member_year()
    s = dues.standing(my, year, 3000, DEC)
    assert s["expected_to_date"] == 18000
    assert s["behind"] == 15000
    # Someone fully caught up mid-year is not behind, even with a balance.
    s = dues.standing(my, year, 9000, date(2026, 6, 15))
    assert s["behind"] == 0
    assert s["balance"] == 9000


def test_not_started_status():
    year, my = monthly_year(), standard_member_year()
    assert dues.standing(my, year, 0, DEC)["status"] == "Not started"


# ---------------- budget math (unit) ----------------


def test_budget_rows_math_and_over_budget():
    year = monthly_year()
    cloth = BudgetCategory(id=1, name="Cloth", planned_cents=30000)
    events = BudgetCategory(id=2, name="Events", planned_cents=60000)
    year.categories = [cloth, events]
    year.expenses = [
        Expense(category_id=1, amount_cents=35000),
        Expense(category_id=2, amount_cents=25000),
        Expense(category_id=2, amount_cents=5000),
    ]
    rows = {r["name"]: r for r in dues.budget_rows(year)}
    assert rows["Cloth"]["spent"] == 35000
    assert rows["Cloth"]["remaining"] == -5000
    assert rows["Cloth"]["over"] is True
    assert rows["Events"]["spent"] == 30000
    assert rows["Events"]["remaining"] == 30000
    assert rows["Events"]["over"] is False


def test_fund_summary_collected_minus_spent():
    year = monthly_year()
    my = standard_member_year()
    my.payments = [Payment(amount_cents=15000), Payment(amount_cents=12000)]
    year.member_years = [my]
    year.expenses = [Expense(amount_cents=8500), Expense(amount_cents=35000)]
    fund = dues.fund_summary(year)
    assert fund == {"collected": 27000, "spent": 43500, "on_hand": -16500}


# ---------------- web flows ----------------


def test_login_required_when_logged_out(client):
    for path in ["/dashboard", "/years/1", "/years/1/budget", "/associations/1"]:
        resp = client.get(path)
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]


def test_signup_login_logout(client):
    resp = signup(client)
    assert resp.status_code == 302
    assert client.get("/dashboard").status_code == 200
    client.get("/logout")
    assert client.get("/dashboard").status_code == 302
    resp = client.post(
        "/login", data={"email": "treasurer@example.org", "password": "secret1"}
    )
    assert resp.status_code == 302
    assert client.get("/dashboard").status_code == 200
    resp = client.post(
        "/login", data={"email": "treasurer@example.org", "password": "wrong"}
    )
    assert b"not recognized" in resp.data


def test_full_dues_flow_and_statement(app, client):
    signup(client)
    assoc_id = make_association(client)
    add_members(client, assoc_id, ["Ama Test", "Kofi Test"])
    year_id = make_year(client, assoc_id)
    ama = member_id(app, assoc_id, "Ama Test")
    pay(client, year_id, ama, "15")
    pay(client, year_id, ama, "15", when="2026-07-10")

    page = client.get(f"/years/{year_id}").data.decode()
    assert "$30.00" in page  # collected so far
    assert "$360.00" in page  # target: 2 members x $180
    assert "Part-paid" in page

    statement = client.get(
        f"/years/{year_id}/members/{ama}/statement"
    ).data.decode()
    assert "Ama Test" in statement
    assert "$15.00 per month" in statement
    assert "$30.00" in statement
    assert statement.count("Zelle") == 2


def test_payment_edit_and_delete_adjust_standing(app, client):
    signup(client)
    assoc_id = make_association(client)
    add_members(client, assoc_id, ["Ama Test"])
    year_id = make_year(client, assoc_id)
    ama = member_id(app, assoc_id, "Ama Test")
    pay(client, year_id, ama, "15")

    page = client.get(f"/years/{year_id}/members/{ama}").data.decode()
    assert "$165.00" in page  # balance after one $15 payment

    with app.app_context():
        payment = Payment.query.first()
        payment_id = payment.id
    client.post(
        f"/payments/{payment_id}/edit",
        data={"amount": "180", "date": "2026-06-10", "method": "Cash", "note": ""},
    )
    page = client.get(f"/years/{year_id}/members/{ama}").data.decode()
    assert "Paid in full" in page

    client.post(f"/payments/{payment_id}/delete")
    page = client.get(f"/years/{year_id}/members/{ama}").data.decode()
    assert "Not started" in page
    assert "$180.00" in page


def test_arrears_list_on_year_page(app, client):
    signup(client)
    assoc_id = make_association(client)
    add_members(client, assoc_id, ["Behind Member", "Current Member"])
    year_id = make_year(client, assoc_id)
    behind = member_id(app, assoc_id, "Behind Member")
    current = member_id(app, assoc_id, "Current Member")
    pay(client, year_id, behind, "30", when="2026-02-10")
    for month in range(1, 13):
        pay(client, year_id, current, "15", when=f"2026-{month:02d}-10")

    page = client.get(f"/years/{year_id}").data.decode()
    arrears_section = page.split("Behind on dues")[1].split("Members")[0]
    assert "Behind Member" in arrears_section
    assert "$150.00 behind" in arrears_section
    assert "Current Member" not in arrears_section


def test_plan_override_via_ui(app, client):
    signup(client)
    assoc_id = make_association(client)
    add_members(client, assoc_id, ["Ama Test"])
    year_id = make_year(client, assoc_id)
    ama = member_id(app, assoc_id, "Ama Test")
    client.post(
        f"/years/{year_id}/members/{ama}/plan",
        data={"plan": "custom", "custom_amount": "120"},
    )
    pay(client, year_id, ama, "120", when="2026-02-03")
    page = client.get(f"/years/{year_id}/members/{ama}").data.decode()
    assert "Paid in full" in page
    assert "$120.00 custom rate" in page

    client.post(
        f"/years/{year_id}/members/{ama}/plan", data={"plan": "upfront"}
    )
    page = client.get(f"/years/{year_id}/members/{ama}").data.decode()
    assert "$150.00 upfront rate" in page


def test_budget_flow_and_fund_balance(app, client):
    signup(client)
    assoc_id = make_association(client)
    add_members(client, assoc_id, ["Ama Test"])
    year_id = make_year(client, assoc_id)
    ama = member_id(app, assoc_id, "Ama Test")
    pay(client, year_id, ama, "150", when="2026-01-12")  # collected $150

    client.post(
        f"/years/{year_id}/budget/categories",
        data={"name": "Cloth", "planned": "300"},
    )
    client.post(
        f"/years/{year_id}/budget/categories",
        data={"name": "Events", "planned": "600"},
    )
    with app.app_context():
        cloth = BudgetCategory.query.filter_by(name="Cloth").first()
        cloth_id = cloth.id
    client.post(
        f"/years/{year_id}/expenses/new",
        data={
            "category_id": str(cloth_id), "amount": "350",
            "date": "2026-10-05", "paid_to": "Fabric supplier", "note": "Cloth",
        },
    )
    page = client.get(f"/years/{year_id}/budget").data.decode()
    assert "$150.00" in page  # dues collected
    assert "$350.00" in page  # spent
    assert "-$200.00" in page  # balance on hand = 150 - 350
    assert "Over budget" in page  # Cloth: 350 spent of 300 planned
    assert "$50.00 over budget" in page

    with app.app_context():
        expense = Expense.query.first()
        expense_id = expense.id
    client.post(
        f"/expenses/{expense_id}/edit",
        data={
            "category_id": str(cloth_id), "amount": "250",
            "date": "2026-10-05", "paid_to": "Fabric supplier", "note": "Cloth",
        },
    )
    page = client.get(f"/years/{year_id}/budget").data.decode()
    assert "Over budget" not in page
    assert "-$100.00" in page  # on hand = 150 - 250

    client.post(f"/expenses/{expense_id}/delete")
    page = client.get(f"/years/{year_id}/budget").data.decode()
    assert "$0.00" in page  # nothing spent now
    fund_line = page.split("Balance on hand")[0]
    assert "$150.00" in fund_line


def test_category_delete_keeps_expenses_as_uncategorized(app, client):
    signup(client)
    assoc_id = make_association(client)
    year_id = make_year(client, assoc_id)
    client.post(
        f"/years/{year_id}/budget/categories",
        data={"name": "Supplies", "planned": "200"},
    )
    with app.app_context():
        cat_id = BudgetCategory.query.first().id
    client.post(
        f"/years/{year_id}/expenses/new",
        data={
            "category_id": str(cat_id), "amount": "85",
            "date": "2026-09-03", "paid_to": "Print shop", "note": "",
        },
    )
    client.post(f"/categories/{cat_id}/delete")
    page = client.get(f"/years/{year_id}/budget").data.decode()
    assert "Uncategorized" in page
    assert "$85.00" in page  # the spending record survived


def test_all_pages_render_for_logged_in_treasurer(app, client):
    signup(client)
    assoc_id = make_association(client)
    add_members(client, assoc_id, ["Ama Test"])
    year_id = make_year(client, assoc_id)
    ama = member_id(app, assoc_id, "Ama Test")
    pay(client, year_id, ama, "15")
    client.post(
        f"/years/{year_id}/budget/categories",
        data={"name": "Events", "planned": "600"},
    )
    with app.app_context():
        payment_id = Payment.query.first().id
        cat_id = BudgetCategory.query.first().id
    paths = [
        "/dashboard",
        f"/associations/{assoc_id}",
        f"/years/{year_id}",
        f"/years/{year_id}/members/{ama}",
        f"/years/{year_id}/members/{ama}/payments/new",
        f"/payments/{payment_id}/edit",
        f"/years/{year_id}/members/{ama}/statement",
        f"/years/{year_id}/budget",
        f"/years/{year_id}/expenses/new",
        f"/categories/{cat_id}/edit",
    ]
    for path in paths:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} -> {resp.status_code}"


def test_treasurer_cannot_see_another_treasurers_association(app, client):
    signup(client)
    assoc_id = make_association(client)
    client.get("/logout")
    signup(client, email="other@example.org")
    assert client.get(f"/associations/{assoc_id}").status_code == 404
    assert client.get("/dashboard").status_code == 200
