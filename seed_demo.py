"""Seed a demo treasurer account with a demo association.

Demo login:  demo@collecta.app / demo1234
All names and payments are invented for demonstration.
Run:  python seed_demo.py
"""
from datetime import date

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

DEMO_EMAIL = "demo@collecta.app"
DEMO_PASSWORD = "demo1234"


def monthly_payments(member_year, year, months, amount=1500, method="Zelle"):
    for month in months:
        db.session.add(
            Payment(
                member_year_id=member_year.id,
                amount_cents=amount,
                date=date(year, month, 10),
                method=method,
                note=f"{date(year, month, 1).strftime('%B')} dues",
            )
        )


def main():
    app = create_app()
    with app.app_context():
        user = User.query.filter_by(email=DEMO_EMAIL).first()
        if user:
            print(f"Demo account already exists: {DEMO_EMAIL} / {DEMO_PASSWORD}")
            return
        user = User(name="Demo Treasurer", email=DEMO_EMAIL)
        user.set_password(DEMO_PASSWORD)
        db.session.add(user)
        db.session.flush()

        assoc = Association(
            user_id=user.id, name="Grace Women's Ministry (Demo)", currency="USD"
        )
        db.session.add(assoc)
        db.session.flush()

        year_num = date.today().year
        dues_year = DuesYear(
            association_id=assoc.id,
            year=year_num,
            rhythm="monthly",
            monthly_amount_cents=1500,
            upfront_rate_cents=15000,
        )
        db.session.add(dues_year)
        db.session.flush()

        names = [
            "Comfort Asante",
            "Beatrice Quarshie",
            "Dorcas Ampofo",
            "Esther Boateng",
            "Felicia Darko",
            "Harriet Osei",
            "Juliana Addo",
            "Mercy Tetteh",
        ]
        member_years = {}
        for name in names:
            member = Member(association_id=assoc.id, name=name)
            db.session.add(member)
            db.session.flush()
            member_year = MemberYear(dues_year_id=dues_year.id, member_id=member.id)
            db.session.add(member_year)
            db.session.flush()
            member_years[name] = member_year

        # Paid the year up front at the $150 rate.
        comfort = member_years["Comfort Asante"]
        comfort.plan = "upfront"
        db.session.add(
            Payment(
                member_year_id=comfort.id,
                amount_cents=15000,
                date=date(year_num, 1, 12),
                method="Cash App",
                note="Full year, upfront rate",
            )
        )

        # Paid in full on the monthly rhythm (12 x $15).
        monthly_payments(member_years["Beatrice Quarshie"], year_num, range(1, 13))

        # Part-paid: eight months in.
        monthly_payments(member_years["Dorcas Ampofo"], year_num, range(1, 9))

        # In arrears: only two months paid.
        monthly_payments(
            member_years["Esther Boateng"], year_num, [1, 2], method="Cash"
        )

        # Felicia Darko: not started (no payments).

        # Custom override: $120 for the year instead of $180, paid in full.
        harriet = member_years["Harriet Osei"]
        harriet.plan = "custom"
        harriet.custom_total_cents = 12000
        db.session.add(
            Payment(
                member_year_id=harriet.id,
                amount_cents=12000,
                date=date(year_num, 2, 3),
                method="Bank transfer",
                note="Custom annual rate, paid in full",
            )
        )

        # Nearly caught up: eleven months paid.
        monthly_payments(member_years["Juliana Addo"], year_num, range(1, 12))

        # Upfront plan, part-paid: $100 of the $150 rate.
        mercy = member_years["Mercy Tetteh"]
        mercy.plan = "upfront"
        db.session.add(
            Payment(
                member_year_id=mercy.id,
                amount_cents=10000,
                date=date(year_num, 3, 15),
                method="Venmo",
                note="Part payment on upfront rate",
            )
        )

        # Budget: four categories; Cloth runs over.
        categories = {}
        for name, planned in [
            ("Events", 60000),
            ("Cloth", 30000),
            ("Supplies", 20000),
            ("Charity & gifts", 25000),
        ]:
            cat = BudgetCategory(
                dues_year_id=dues_year.id, name=name, planned_cents=planned
            )
            db.session.add(cat)
            db.session.flush()
            categories[name] = cat

        db.session.add_all(
            [
                Expense(
                    dues_year_id=dues_year.id,
                    category_id=categories["Cloth"].id,
                    amount_cents=35000,
                    date=date(year_num, 10, 5),
                    paid_to="Ankara fabric supplier",
                    note="Anniversary cloth for members",
                ),
                Expense(
                    dues_year_id=dues_year.id,
                    category_id=categories["Events"].id,
                    amount_cents=25000,
                    date=date(year_num, 11, 14),
                    paid_to="Community hall",
                    note="Hall rental deposit, anniversary service",
                ),
                Expense(
                    dues_year_id=dues_year.id,
                    category_id=categories["Supplies"].id,
                    amount_cents=8500,
                    date=date(year_num, 9, 3),
                    paid_to="Print shop",
                    note="Programs and stationery",
                ),
            ]
        )

        db.session.commit()
        print(f"Seeded demo account: {DEMO_EMAIL} / {DEMO_PASSWORD}")
        print(f"Association: {assoc.name} — dues year {year_num}, 8 members, 4 budget categories.")


if __name__ == "__main__":
    main()
