"""Collecta — dues collection for association treasurers.

Flask + SQLAlchemy, server-rendered. Local dev runs on SQLite;
in production set DATABASE_URL (Render + Postgres) and
COLLECTA_SECRET_KEY. Money is integer cents everywhere.

Social sign-in (Google / Apple) is configured purely by env vars
— see create_app. Each provider lights up only when its variables
exist.
"""
import json
import os
import time
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import wraps

from authlib.integrations.flask_client import OAuth
from authlib.oauth2.rfc6749 import OAuth2Error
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
    UserIdentity,
    db,
)

CURRENCIES = ["USD", "GHS", "EUR", "GBP", "NGN", "KES", "CAD", "AUD"]

# Boot-time fixes for the live Postgres table, which create_all
# never alters once it exists. Every statement is idempotent, and
# there is no Shell on the free plan, so the app runs them itself
# at boot; failures are logged, never fatal.
POSTGRES_BOOT_STATEMENTS = [
    # Social sign-in made password_hash nullable.
    'ALTER TABLE "user" ALTER COLUMN password_hash DROP NOT NULL',
    # Member contact details (phone / email) for congratulations.
    "ALTER TABLE member ADD COLUMN IF NOT EXISTS phone VARCHAR(40)",
    "ALTER TABLE member ADD COLUMN IF NOT EXISTS email VARCHAR(255)",
]


def run_postgres_boot_fixes(engine):
    """Run POSTGRES_BOOT_STATEMENTS against a Postgres engine.

    Returns the statements issued, or [] when the engine is not
    Postgres (SQLite dev/test databases are created fresh by
    create_all and need no fixes)."""
    if engine.dialect.name != "postgresql":
        return []
    with engine.begin() as conn:
        for statement in POSTGRES_BOOT_STATEMENTS:
            conn.execute(db.text(statement))
    return list(POSTGRES_BOOT_STATEMENTS)


APPLE_TOKEN_AUDIENCE = "https://appleid.apple.com"
# Apple allows a client secret to live at most ~6 months; 24h is
# plenty because we mint a fresh one at the start of every flow.
APPLE_SECRET_TTL_SECONDS = 24 * 60 * 60


def mint_apple_client_secret(team_id, key_id, client_id, private_key):
    """Mint the ES256 JWT Apple expects as the client secret.

    private_key is the contents of the .p8 key file. Dashboards
    often store it with literal "\\n" escapes instead of real
    newlines; normalize that here.
    """
    from joserfc import jwt as jose_jwt
    from joserfc.jwk import ECKey

    if "\\n" in private_key and "\n" not in private_key.strip():
        private_key = private_key.replace("\\n", "\n")
    key = ECKey.import_key(private_key)
    now = int(time.time())
    claims = {
        "iss": team_id,
        "iat": now,
        "exp": now + APPLE_SECRET_TTL_SECONDS,
        "aud": APPLE_TOKEN_AUDIENCE,
        "sub": client_id,
    }
    return jose_jwt.encode(
        {"alg": "ES256", "kid": key_id, "typ": "JWT"}, claims, key
    )


def create_app(config=None):
    app = Flask(__name__)
    database_url = os.environ.get("DATABASE_URL", "sqlite:///collecta.db")
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    app.config.update(
        SECRET_KEY=os.environ.get("COLLECTA_SECRET_KEY", "collecta-dev-secret"),
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        # Social sign-in: a provider is enabled only when ALL of
        # its variables are set (env in production, config in tests).
        GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_CLIENT_ID"),
        GOOGLE_CLIENT_SECRET=os.environ.get("GOOGLE_CLIENT_SECRET"),
        APPLE_CLIENT_ID=os.environ.get("APPLE_CLIENT_ID"),
        APPLE_TEAM_ID=os.environ.get("APPLE_TEAM_ID"),
        APPLE_KEY_ID=os.environ.get("APPLE_KEY_ID"),
        APPLE_PRIVATE_KEY=os.environ.get("APPLE_PRIVATE_KEY"),
    )
    if config:
        app.config.update(config)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        try:
            run_postgres_boot_fixes(db.engine)
        except Exception:
            app.logger.exception("Postgres boot fixes failed")

    app.jinja_env.filters["money"] = dues.fmt_cents

    # ---------------- social sign-in setup ----------------

    oauth = OAuth(app)
    social_clients = {}

    if app.config.get("GOOGLE_CLIENT_ID") and app.config.get(
        "GOOGLE_CLIENT_SECRET"
    ):
        google_kwargs = {
            "client_id": app.config["GOOGLE_CLIENT_ID"],
            "client_secret": app.config["GOOGLE_CLIENT_SECRET"],
        }
        social_clients["google"] = oauth.register(
            name="google",
            **google_kwargs,
            server_metadata_url=(
                "https://accounts.google.com/.well-known/openid-configuration"
            ),
            client_kwargs={"scope": "openid email profile"},
        )

    if all(
        app.config.get(key)
        for key in (
            "APPLE_CLIENT_ID",
            "APPLE_TEAM_ID",
            "APPLE_KEY_ID",
            "APPLE_PRIVATE_KEY",
        )
    ):
        apple_kwargs = {
            "client_id": app.config["APPLE_CLIENT_ID"],
            # Placeholder only: a fresh ES256 secret is minted and
            # assigned before every flow (see refresh_apple_secret).
            "client_secret": "placeholder",
        }
        social_clients["apple"] = oauth.register(
            name="apple",
            **apple_kwargs,
            server_metadata_url=(
                "https://appleid.apple.com/.well-known/openid-configuration"
            ),
            client_kwargs={
                "scope": "openid email name",
                # Apple takes the secret in the POST body, not Basic auth.
                "token_endpoint_auth_method": "client_secret_post",
            },
        )

    providers = [name for name in ("google", "apple") if name in social_clients]
    app.oauth = oauth
    app.social_providers = providers

    def refresh_apple_secret():
        """Mint a fresh Apple client secret and hand it to the client.

        Authlib rebuilds its underlying client from client_secret
        on every call, so assigning here is enough. Raises on a
        malformed key; callers turn that into a friendly error.
        """
        fresh_jwt = mint_apple_client_secret(
            team_id=app.config["APPLE_TEAM_ID"],
            key_id=app.config["APPLE_KEY_ID"],
            client_id=app.config["APPLE_CLIENT_ID"],
            private_key=app.config["APPLE_PRIVATE_KEY"],
        )
        setattr(social_clients["apple"], "client_secret", fresh_jwt)

    # ---------------- helpers ----------------

    def current_user():
        uid = session.get("user_id")
        return db.session.get(User, uid) if uid else None

    @app.context_processor
    def inject_user():
        return {"current_user": current_user(), "providers": providers}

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

    # ---------------- social sign-in ----------------

    def social_fail(provider, detail=None):
        """Back to login with a plain message; detail stays server-side."""
        if detail is not None:
            app.logger.warning("Social sign-in via %s failed: %s", provider, detail)
        flash(
            f"We couldn't finish signing you in with {provider.capitalize()}. "
            "Please try again, or use your email and password."
        )
        return redirect(url_for("login"))

    def finish_social_login(provider, subject, email, email_verified, name):
        """Resolve a verified provider identity to a Collecta account.

        1. A known (provider, subject) identity logs its user in.
        2. Otherwise, a verified email matching an existing account
           links the identity to that account (one account, both
           login methods).
        3. Otherwise a new account is created with the provider
           email. An email the provider explicitly marks unverified
           never matches or creates an account.
        """
        identity = UserIdentity.query.filter_by(
            provider=provider, subject=subject
        ).first()
        if identity is not None:
            session["user_id"] = identity.user_id
            return redirect(url_for("dashboard"))

        email = (email or "").strip().lower() or None
        if email is None:
            return social_fail(provider, "provider returned no email")
        if email_verified is False:
            return social_fail(provider, "provider email not verified")

        user = User.query.filter_by(email=email).first()
        created = False
        if user is None:
            user = User(name=(name or "").strip() or email.split("@")[0], email=email)
            db.session.add(user)
            db.session.flush()
            created = True
        db.session.add(
            UserIdentity(user_id=user.id, provider=provider, subject=subject)
        )
        db.session.commit()
        session["user_id"] = user.id
        if created:
            flash(f"Welcome to Collecta, {user.name.split()[0]}.")
        return redirect(url_for("dashboard"))

    def provider_email_verified(userinfo):
        """id_token emails count as verified unless the provider
        explicitly says otherwise (claim present and false)."""
        value = userinfo.get("email_verified")
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().lower() != "false"
        return bool(value)

    @app.route("/auth/google")
    def google_login():
        client = social_clients.get("google")
        if client is None:
            abort(404)
        return client.authorize_redirect(url_for("google_callback", _external=True))

    @app.route("/auth/google/callback")
    def google_callback():
        client = social_clients.get("google")
        if client is None:
            abort(404)
        try:
            token = client.authorize_access_token()
        except OAuth2Error as exc:
            return social_fail("google", exc)
        except Exception as exc:  # network, state mismatch, bad code…
            return social_fail("google", exc)
        userinfo = token.get("userinfo") or {}
        subject = userinfo.get("sub")
        if not subject:
            return social_fail("google", "id_token had no subject")
        return finish_social_login(
            "google",
            subject,
            userinfo.get("email"),
            provider_email_verified(userinfo),
            userinfo.get("name"),
        )

    @app.route("/auth/apple")
    def apple_login():
        client = social_clients.get("apple")
        if client is None:
            abort(404)
        try:
            refresh_apple_secret()
        except Exception as exc:
            return social_fail("apple", exc)
        # Apple returns the result as a POST to the callback.
        return client.authorize_redirect(
            url_for("apple_callback", _external=True),
            response_mode="form_post",
        )

    @app.route("/auth/apple/callback", methods=["POST"])
    def apple_callback():
        client = social_clients.get("apple")
        if client is None:
            abort(404)
        try:
            refresh_apple_secret()
            token = client.authorize_access_token()
        except OAuth2Error as exc:
            return social_fail("apple", exc)
        except Exception as exc:  # network, state mismatch, bad code…
            return social_fail("apple", exc)
        userinfo = token.get("userinfo") or {}
        subject = userinfo.get("sub")
        if not subject:
            return social_fail("apple", "id_token had no subject")
        # Apple sends the name ONLY on the first authorization, as a
        # separate `user` form field (JSON) — never in the id_token,
        # and never again. Take it when it's there; never require it.
        name = None
        raw_user = request.form.get("user")
        if raw_user:
            try:
                name_parts = (json.loads(raw_user).get("name") or {})
                name = " ".join(
                    part
                    for part in (
                        name_parts.get("firstName"),
                        name_parts.get("lastName"),
                    )
                    if part
                ).strip() or None
            except (ValueError, AttributeError):
                name = None
        # Apple may return a private-relay address instead of the
        # real email; whatever it returns IS the account email.
        return finish_social_login(
            "apple",
            subject,
            userinfo.get("email"),
            provider_email_verified(userinfo),
            name,
        )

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
            db.session.add(
                Member(
                    association_id=assoc.id,
                    name=name,
                    phone=request.form.get("phone", "").strip() or None,
                    email=request.form.get("email", "").strip().lower() or None,
                )
            )
            db.session.commit()
            for year in assoc.dues_years:
                enroll_all(year)
            flash(f"Added {name}.")
        return redirect(url_for("association_detail", association_id=assoc.id))

    @app.route(
        "/associations/<int:association_id>/members/<int:member_id>/edit",
        methods=["GET", "POST"],
    )
    @login_required
    def edit_member(association_id, member_id):
        assoc = owned_association(association_id)
        member = db.session.get(Member, member_id)
        if member is None or member.association_id != assoc.id:
            abort(404)
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            if not name:
                flash("Give the member a name.")
            else:
                member.name = name
                member.phone = request.form.get("phone", "").strip() or None
                member.email = (
                    request.form.get("email", "").strip().lower() or None
                )
                db.session.commit()
                flash(f"{name}'s details updated.")
                return redirect(
                    url_for("association_detail", association_id=assoc.id)
                )
        return render_template("member_form.html", assoc=assoc, member=member)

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
                before = dues.standing(
                    member_year,
                    year,
                    dues.paid_total(member_year),
                    dues.current_today(),
                )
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
                after = dues.standing(
                    member_year,
                    year,
                    dues.paid_total(member_year),
                    dues.current_today(),
                )
                flash(f"Recorded {dues.fmt_cents(amount, year.association.currency)} from {member.name}.")
                # The celebration moment: this payment is the one
                # that paid the dues off (balance was open before,
                # is 0 now). Land on the congratulations screen
                # instead of the plain member page. Editing or
                # deleting a payment never comes through here, so
                # corrections never re-trigger it.
                if after["balance"] == 0 and before["balance"] > 0:
                    return redirect(
                        url_for(
                            "congratulate", year_id=year.id, member_id=member.id
                        )
                    )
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

    @app.route("/years/<int:year_id>/members/<int:member_id>/congratulate")
    @login_required
    def congratulate(year_id, member_id):
        """The congratulations screen: a prepared message the
        treasurer can edit, plus one-tap send links that open HER
        WhatsApp / Messages / Mail with it prefilled. Collecta
        sends nothing itself. Reached right after a completing
        payment, or any time from a paid-up member's row on the
        dues-year page."""
        year = owned_year(year_id)
        member, member_year = member_year_for(year, member_id)
        s = dues.standing(
            member_year, year, dues.paid_total(member_year), dues.current_today()
        )
        message = dues.congrats_message(member.name, year.year, year.association.name)
        subject = dues.congrats_subject(year.year, year.association.name)
        links = {
            "whatsapp": dues.whatsapp_link(member.phone, message),
            "sms": dues.sms_link(member.phone, message),
            "email": dues.email_link(member.email, subject, message),
        }
        # Raw pieces so the page's script can rebuild the send
        # links from the message as edited in the textarea —
        # what she edits is what gets sent.
        send_data = {
            "whatsapp": dues.whatsapp_digits(member.phone),
            "sms": dues.sms_target(member.phone),
            "email": (member.email or "").strip() or None,
            "subject": subject,
        }
        return render_template(
            "congratulations.html",
            year=year,
            assoc=year.association,
            member=member,
            standing=s,
            message=message,
            subject=subject,
            links=links,
            send_data=send_data,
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
