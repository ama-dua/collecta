"""Collecta — dues collection for association treasurers.

Flask + SQLAlchemy, server-rendered. Local dev runs on SQLite;
in production set DATABASE_URL (Render + Postgres) and
COLLECTA_SECRET_KEY. Money is integer cents everywhere.
"""
import os
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import wraps

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

import dues
from models import (
    PAYMENT_METHODS,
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

CURRENCIES = ["USD", "GHS", "EUR", "GBP", "NGN", "KES", "CAD", "AUD"]


def create_app(config=None):
    app = Flask(__name__)
    database_url = os.environ.get("DATABASE_URL", "sqlite:///collecta.db")
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    app.config.update(
        SECRET_KEY=os.environ.get("COLLECTA_SECRET_KEY", "collecta-dev-secret"),
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
    )
    if config:
        app.config.update(config)
    db.init_app(app)
    with app.app_context():
        db.create_all()

    app.jinja_env.filters["money"] = dues.fmt_cents

    # ---------------- helpers ----------------

    def current_user():
        uid = session.get("user_id")
        return db.session.get(User, uid) if uid else None

    @app.context_processor
    def inject_user():
        return {"current_user": current_user()}

    def login_required(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get("user_id"):
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapper

    def owned_association(association_id):
        assoc = db.session.get(Association, association_id)
        if assoc is None or assoc.user_id != session.get("user_id"):
            abort(404)
        return assoc

    def owned_year(year_id):
        year = db.session.get(DuesYear, year_id)
        if year is None or year.association.user_id != session.get("user_id"):
            abort(404)
        return year

    def member_year_for(year, member_id):
        member = db.session.get(Member, member_id)
        if member is None or member.association_id != year.association_id:
            abort(404)
        member_year = MemberYear.query.filter_by(
            dues_year_id=year.id, member_id=member.id
        ).first()
        if member_year is None:
            member_year = MemberYear(dues_year_id=year.id, member_id=member.id)
            db.session.add(member_year)
            db.session.commit()
        return member, member_year

    def owned_payment(payment_id):
        payment = db.session.get(Payment, payment_id)
        if payment is None:
            abort(404)
        year = payment.member_year.dues_year
        if year.association.user_id != session.get("user_id"):
            abort(404)
        return payment

    def owned_expense(expense_id):
        expense = db.session.get(Expense, expense_id)
        if expense is None or expense.dues_year.association.user_id != session.get(
            "user_id"
        ):
            abort(404)
        return expense

    def owned_category(category_id):
        category = db.session.get(BudgetCategory, category_id)
        if category is None or category.dues_year.association.user_id != session.get(
            "user_id"
        ):
            abort(404)
        return category

    def parse_money(raw, allow_zero=False):
        """Dollars string -> integer cents, or None if invalid."""
        try:
            cents = int(
                (Decimal(str(raw).strip()) * 100).to_integral_value(
                    rounding=ROUND_HALF_UP
                )
            )
        except (InvalidOperation, ValueError, AttributeError):
            return None
        if cents < 0 or (cents == 0 and not allow_zero):
            return None
        return cents

    def parse_date(raw, fallback=None):
        try:
            return date.fromisoformat(raw)
        except (ValueError, TypeError):
            return fallback

    def enroll_all(year):
        """Make sure every roster member has a MemberYear row."""
        existing = {my.member_id for my in year.member_years}
        for member in year.association.members:
            if member.id not in existing:
                db.session.add(
                    MemberYear(dues_year_id=year.id, member_id=member.id)
                )
        db.session.commit()

    # ---------------- auth ----------------

    @app.route("/")
    def index():
        if session.get("user_id"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("login"))

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            if not name or not email or len(password) < 6:
                flash("Give your name, an email, and a password of 6+ characters.")
            elif User.query.filter_by(email=email).first():
                flash("That email already has an account. Log in instead.")
            else:
                user = User(name=name, email=email)
                user.set_password(password)
                db.session.add(user)
                db.session.commit()
                session["user_id"] = user.id
                flash(f"Welcome to Collecta, {name.split()[0]}.")
                return redirect(url_for("dashboard"))
        return render_template("signup.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            user = User.query.filter_by(email=email).first()
            if user and user.check_password(request.form.get("password", "")):
                session["user_id"] = user.id
                return redirect(request.args.get("next") or url_for("dashboard"))
            flash("Email or password not recognized.")
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---------------- associations ----------------

    @app.route("/dashboard")
    @login_required
    def dashboard():
        user = current_user()
        return render_template(
            "dashboard.html", associations=user.associations, currencies=CURRENCIES
        )

    @app.route("/associations", methods=["POST"])
    @login_required
    def create_association():
        name = request.form.get("name", "").strip()
        currency = request.form.get("currency", "USD")
        if currency not in CURRENCIES:
            currency = "USD"
        if not name:
            flash("Give the association a name.")
            return redirect(url_for("dashboard"))
        assoc = Association(user_id=session["user_id"], name=name, currency=currency)
        db.session.add(assoc)
        db.session.commit()
        flash(f"Created {name}. Add your members next.")
        return redirect(url_for("association_detail", association_id=assoc.id))

    @app.route("/associations/<int:association_id>")
    @login_required
    def association_detail(association_id):
        assoc = owned_association(association_id)
        return render_template("association.html", assoc=assoc)

    @app.route("/associations/<int:association_id>/members", methods=["POST"])
    @login_required
    def add_member(association_id):
        assoc = owned_association(association_id)
        name = request.form.get("name", "").strip()
        if name:
            db.session.add(Member(association_id=assoc.id, name=name))
            db.session.commit()
            for year in assoc.dues_years:
                enroll_all(year)
            flash(f"Added {name}.")
        return redirect(url_for("association_detail", association_id=assoc.id))

    @app.route("/associations/<int:association_id>/members/paste", methods=["POST"])
    @login_required
    def paste_members(association_id):
        assoc = owned_association(association_id)
        names = [
            line.strip()
            for line in request.form.get("names", "").splitlines()
            if line.strip()
        ]
        existing = {m.name.lower() for m in assoc.members}
        added = 0
        for name in names:
            if name.lower() not in existing:
                db.session.add(Member(association_id=assoc.id, name=name))
                existing.add(name.lower())
                added += 1
        db.session.commit()
        for year in assoc.dues_years:
            enroll_all(year)
        flash(f"Added {added} member{'s' if added != 1 else ''}.")
        return redirect(url_for("association_detail", association_id=assoc.id))

    # ---------------- dues years ----------------

    @app.route("/associations/<int:association_id>/years", methods=["POST"])
    @login_required
    def create_year(association_id):
        assoc = owned_association(association_id)
        try:
            year_num = int(request.form.get("year", ""))
        except ValueError:
            flash("Enter a year, e.g. 2026.")
            return redirect(url_for("association_detail", association_id=assoc.id))
        rhythm = request.form.get("rhythm", "monthly")
        monthly = annual = upfront = None
        if rhythm == "monthly":
            monthly = parse_money(request.form.get("monthly_amount", ""))
            if monthly is None:
                flash("Enter the monthly amount, e.g. 15.")
                return redirect(url_for("association_detail", association_id=assoc.id))
        else:
            rhythm = "annual"
            annual = parse_money(request.form.get("annual_amount", ""))
            if annual is None:
                flash("Enter the annual amount, e.g. 180.")
                return redirect(url_for("association_detail", association_id=assoc.id))
        upfront_raw = request.form.get("upfront_rate", "").strip()
        if upfront_raw:
            upfront = parse_money(upfront_raw)
            if upfront is None:
                flash("The upfront rate doesn't look like an amount.")
                return redirect(url_for("association_detail", association_id=assoc.id))
        if DuesYear.query.filter_by(association_id=assoc.id, year=year_num).first():
            flash(f"A {year_num} dues year already exists.")
            return redirect(url_for("association_detail", association_id=assoc.id))
        year = DuesYear(
            association_id=assoc.id,
            year=year_num,
            rhythm=rhythm,
            monthly_amount_cents=monthly,
            annual_amount_cents=annual,
            upfront_rate_cents=upfront,
        )
        db.session.add(year)
        db.session.commit()
        enroll_all(year)
        flash(f"Opened the {year_num} dues year.")
        return redirect(url_for("year_detail", year_id=year.id))

    @app.route("/years/<int:year_id>")
    @login_required
    def year_detail(year_id):
        year = owned_year(year_id)
        enroll_all(year)
        on = dues.current_today()
        rows = []
        for member_year in year.member_years:
            s = dues.standing(
                member_year, year, dues.paid_total(member_year), on
            )
            rows.append({"member": member_year.member, "member_year": member_year, **s})
        rows.sort(key=lambda r: r["member"].name.lower())
        totals = {
            "target": sum(r["total_expected"] for r in rows),
            "collected": sum(r["paid"] for r in rows),
            "outstanding": sum(r["balance"] for r in rows),
        }
        arrears = sorted(
            (r for r in rows if r["behind"] > 0), key=lambda r: -r["behind"]
        )
        return render_template(
            "year.html",
            year=year,
            assoc=year.association,
            rows=rows,
            totals=totals,
            arrears=arrears,
            today=on,
        )

    # ---------------- member year / payments ----------------

    @app.route("/years/<int:year_id>/members/<int:member_id>")
    @login_required
    def member_year_detail(year_id, member_id):
        year = owned_year(year_id)
        member, member_year = member_year_for(year, member_id)
        s = dues.standing(
            member_year, year, dues.paid_total(member_year), dues.current_today()
        )
        return render_template(
            "member_year.html",
            year=year,
            assoc=year.association,
            member=member,
            member_year=member_year,
            standing=s,
            rate_text=dues.rate_description(member_year, year, year.association.currency),
        )

    @app.route("/years/<int:year_id>/members/<int:member_id>/plan", methods=["POST"])
    @login_required
    def set_plan(year_id, member_id):
        year = owned_year(year_id)
        member, member_year = member_year_for(year, member_id)
        plan = request.form.get("plan", "standard")
        if plan == "upfront" and year.upfront_rate_cents is None:
            flash("This dues year has no upfront rate set.")
        elif plan == "custom":
            custom = parse_money(request.form.get("custom_amount", ""))
            if custom is None:
                flash("Enter the member's custom total for the year.")
            else:
                member_year.plan = "custom"
                member_year.custom_total_cents = custom
                db.session.commit()
                flash(f"{member.name} is now on a custom rate.")
        elif plan in ("standard", "upfront"):
            member_year.plan = plan
            member_year.custom_total_cents = None
            db.session.commit()
            flash(f"{member.name}'s rate updated.")
        return redirect(
            url_for("member_year_detail", year_id=year.id, member_id=member.id)
        )

    @app.route(
        "/years/<int:year_id>/members/<int:member_id>/payments/new",
        methods=["GET", "POST"],
    )
    @login_required
    def new_payment(year_id, member_id):
        year = owned_year(year_id)
        member, member_year = member_year_for(year, member_id)
        if request.method == "POST":
            amount = parse_money(request.form.get("amount", ""))
            if amount is None:
                flash("Enter the payment amount, e.g. 15 or 150.")
            else:
                payment = Payment(
                    member_year_id=member_year.id,
                    amount_cents=amount,
                    date=parse_date(
                        request.form.get("date", ""), dues.current_today()
                    ),
                    method=request.form.get("method", "Cash")
                    if request.form.get("method") in PAYMENT_METHODS
                    else "Other",
                    note=request.form.get("note", "").strip() or None,
                )
                db.session.add(payment)
                db.session.commit()
                flash(f"Recorded {dues.fmt_cents(amount, year.association.currency)} from {member.name}.")
                return redirect(
                    url_for("member_year_detail", year_id=year.id, member_id=member.id)
                )
        return render_template(
            "payment_form.html",
            year=year,
            assoc=year.association,
            member=member,
            payment=None,
            methods=PAYMENT_METHODS,
            today=dues.current_today(),
        )

    @app.route("/payments/<int:payment_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_payment(payment_id):
        payment = owned_payment(payment_id)
        member_year = payment.member_year
        year = member_year.dues_year
        member = member_year.member
        if request.method == "POST":
            amount = parse_money(request.form.get("amount", ""))
            if amount is None:
                flash("Enter the payment amount, e.g. 15 or 150.")
            else:
                payment.amount_cents = amount
                payment.date = parse_date(
                    request.form.get("date", ""), payment.date
                )
                method = request.form.get("method", "Cash")
                payment.method = method if method in PAYMENT_METHODS else "Other"
                payment.note = request.form.get("note", "").strip() or None
                db.session.commit()
                flash("Payment updated.")
                return redirect(
                    url_for("member_year_detail", year_id=year.id, member_id=member.id)
                )
        return render_template(
            "payment_form.html",
            year=year,
            assoc=year.association,
            member=member,
            payment=payment,
            methods=PAYMENT_METHODS,
            today=dues.current_today(),
        )

    @app.route("/payments/<int:payment_id>/delete", methods=["POST"])
    @login_required
    def delete_payment(payment_id):
        payment = owned_payment(payment_id)
        year_id = payment.member_year.dues_year_id
        member_id = payment.member_year.member_id
        db.session.delete(payment)
        db.session.commit()
        flash("Payment deleted.")
        return redirect(
            url_for("member_year_detail", year_id=year_id, member_id=member_id)
        )

    @app.route("/years/<int:year_id>/members/<int:member_id>/statement")
    @login_required
    def statement(year_id, member_id):
        year = owned_year(year_id)
        member, member_year = member_year_for(year, member_id)
        s = dues.standing(
            member_year, year, dues.paid_total(member_year), dues.current_today()
        )
        return render_template(
            "statement.html",
            year=year,
            assoc=year.association,
            member=member,
            member_year=member_year,
            standing=s,
            rate_text=dues.rate_description(member_year, year, year.association.currency),
            today=dues.current_today(),
        )

    # ---------------- budget ----------------

    @app.route("/years/<int:year_id>/budget")
    @login_required
    def budget(year_id):
        year = owned_year(year_id)
        rows = dues.budget_rows(year)
        fund = dues.fund_summary(year)
        totals = {
            "planned": sum(r["planned"] for r in rows),
            "spent": sum(r["spent"] for r in rows),
        }
        totals["remaining"] = totals["planned"] - totals["spent"]
        recent = sorted(year.expenses, key=lambda e: (e.date, e.id), reverse=True)
        return render_template(
            "budget.html",
            year=year,
            assoc=year.association,
            rows=rows,
            fund=fund,
            totals=totals,
            expenses=recent,
        )

    @app.route("/years/<int:year_id>/budget/categories", methods=["POST"])
    @login_required
    def add_category(year_id):
        year = owned_year(year_id)
        name = request.form.get("name", "").strip()
        planned = parse_money(request.form.get("planned", ""), allow_zero=True)
        if not name or planned is None:
            flash("Give the category a name and a planned amount.")
        else:
            db.session.add(
                BudgetCategory(dues_year_id=year.id, name=name, planned_cents=planned)
            )
            db.session.commit()
            flash(f"Added the {name} category.")
        return redirect(url_for("budget", year_id=year.id))

    @app.route("/categories/<int:category_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_category(category_id):
        category = owned_category(category_id)
        year = category.dues_year
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            planned = parse_money(request.form.get("planned", ""), allow_zero=True)
            if not name or planned is None:
                flash("Give the category a name and a planned amount.")
            else:
                category.name = name
                category.planned_cents = planned
                db.session.commit()
                flash("Category updated.")
                return redirect(url_for("budget", year_id=year.id))
        return render_template(
            "category_form.html", year=year, assoc=year.association, category=category
        )

    @app.route("/categories/<int:category_id>/delete", methods=["POST"])
    @login_required
    def delete_category(category_id):
        category = owned_category(category_id)
        year_id = category.dues_year_id
        # Keep the spending record: its expenses become Uncategorized.
        for expense in Expense.query.filter_by(category_id=category.id).all():
            expense.category_id = None
        db.session.delete(category)
        db.session.commit()
        flash("Category deleted. Its expenses are now Uncategorized.")
        return redirect(url_for("budget", year_id=year_id))

    @app.route("/years/<int:year_id>/expenses/new", methods=["GET", "POST"])
    @login_required
    def new_expense(year_id):
        year = owned_year(year_id)
        if request.method == "POST":
            amount = parse_money(request.form.get("amount", ""))
            category_id = request.form.get("category_id", "")
            category = None
            if category_id:
                category = db.session.get(BudgetCategory, int(category_id))
                if category is None or category.dues_year_id != year.id:
                    category = None
            if amount is None:
                flash("Enter the expense amount.")
            else:
                expense = Expense(
                    dues_year_id=year.id,
                    category_id=category.id if category else None,
                    amount_cents=amount,
                    date=parse_date(
                        request.form.get("date", ""), dues.current_today()
                    ),
                    paid_to=request.form.get("paid_to", "").strip() or None,
                    note=request.form.get("note", "").strip() or None,
                )
                db.session.add(expense)
                db.session.commit()
                flash("Expense recorded.")
                return redirect(url_for("budget", year_id=year.id))
        return render_template(
            "expense_form.html",
            year=year,
            assoc=year.association,
            expense=None,
            today=dues.current_today(),
        )

    @app.route("/expenses/<int:expense_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_expense(expense_id):
        expense = owned_expense(expense_id)
        year = expense.dues_year
        if request.method == "POST":
            amount = parse_money(request.form.get("amount", ""))
            if amount is None:
                flash("Enter the expense amount.")
            else:
                category_id = request.form.get("category_id", "")
                category = None
                if category_id:
                    candidate = db.session.get(BudgetCategory, int(category_id))
                    if candidate is not None and candidate.dues_year_id == year.id:
                        category = candidate
                expense.category_id = category.id if category else None
                expense.amount_cents = amount
                expense.date = parse_date(request.form.get("date", ""), expense.date)
                expense.paid_to = request.form.get("paid_to", "").strip() or None
                expense.note = request.form.get("note", "").strip() or None
                db.session.commit()
                flash("Expense updated.")
                return redirect(url_for("budget", year_id=year.id))
        return render_template(
            "expense_form.html",
            year=year,
            assoc=year.association,
            expense=expense,
            today=dues.current_today(),
        )

    @app.route("/expenses/<int:expense_id>/delete", methods=["POST"])
    @login_required
    def delete_expense(expense_id):
        expense = owned_expense(expense_id)
        year_id = expense.dues_year_id
        db.session.delete(expense)
        db.session.commit()
        flash("Expense deleted.")
        return redirect(url_for("budget", year_id=year_id))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=True)
