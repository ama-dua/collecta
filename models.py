"""Collecta data models.

Money is always integer cents. Members are records kept by the
treasurer (no member logins in v1). A MemberYear is one member's
enrollment in one dues year: it carries their rate plan
(standard / upfront / custom) and their payments.
"""
from datetime import datetime

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()

PAYMENT_METHODS = ["Cash", "Zelle", "Cash App", "Venmo", "Bank transfer", "Other"]
RHYTHMS = ["monthly", "annual"]
PLANS = ["standard", "upfront", "custom"]


class User(db.Model):
    """A treasurer account.

    password_hash is nullable: an account created through Google
    or Apple sign-in has no password until (unless) one is set.
    Social identities live in UserIdentity; an account can carry
    both a password and linked social identities.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    associations = db.relationship(
        "Association", backref="treasurer", cascade="all, delete-orphan"
    )
    identities = db.relationship(
        "UserIdentity", backref="user", cascade="all, delete-orphan"
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)


class UserIdentity(db.Model):
    """One social sign-in identity (Google or Apple) for a user.

    (provider, subject) is unique: a provider account maps to
    exactly one Collecta account, forever. Email is NOT stored
    here — it lives on the user, because a provider may return a
    different (e.g. relay) email than the account's.
    """

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    provider = db.Column(db.String(20), nullable=False)  # "google" | "apple"
    subject = db.Column(db.String(255), nullable=False)  # the provider's sub
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("provider", "subject", name="uq_provider_subject"),
    )


class Association(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    name = db.Column(db.String(160), nullable=False)
    currency = db.Column(db.String(3), nullable=False, default="USD")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    members = db.relationship(
        "Member", backref="association", cascade="all, delete-orphan",
        order_by="Member.name",
    )
    dues_years = db.relationship(
        "DuesYear", backref="association", cascade="all, delete-orphan",
        order_by="DuesYear.year",
    )


class Member(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    association_id = db.Column(
        db.Integer, db.ForeignKey("association.id"), nullable=False
    )
    name = db.Column(db.String(160), nullable=False)
    # Optional contact details, kept by the treasurer so a
    # congratulations (or any message) can be handed to her own
    # WhatsApp / Messages / Mail app with one tap. Collecta never
    # sends anything itself and holds no messaging credentials.
    phone = db.Column(db.String(40), nullable=True)
    email = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class DuesYear(db.Model):
    """One dues year for an association.

    rhythm 'monthly': monthly_amount_cents is charged per month,
    standard total = monthly x 12.
    rhythm 'annual': annual_amount_cents is the standard total,
    due from the start of the year.
    upfront_rate_cents (optional): a single amount a member can be
    switched to instead, due in full from the start of the year.
    """

    id = db.Column(db.Integer, primary_key=True)
    association_id = db.Column(
        db.Integer, db.ForeignKey("association.id"), nullable=False
    )
    year = db.Column(db.Integer, nullable=False)
    rhythm = db.Column(db.String(10), nullable=False, default="monthly")
    monthly_amount_cents = db.Column(db.Integer, nullable=True)
    annual_amount_cents = db.Column(db.Integer, nullable=True)
    upfront_rate_cents = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    member_years = db.relationship(
        "MemberYear", backref="dues_year", cascade="all, delete-orphan"
    )
    categories = db.relationship(
        "BudgetCategory", backref="dues_year", cascade="all, delete-orphan",
        order_by="BudgetCategory.name",
    )
    expenses = db.relationship(
        "Expense", backref="dues_year", cascade="all, delete-orphan"
    )

    __table_args__ = (
        db.UniqueConstraint("association_id", "year", name="uq_assoc_year"),
    )


class MemberYear(db.Model):
    """A member's enrollment in a dues year, with their rate plan.

    plan 'standard': follows the year's rhythm and standard rate.
    plan 'upfront': the year's upfront rate, due in full from Jan 1.
    plan 'custom': custom_total_cents, due in full from Jan 1
    (per-member override — e.g. a $150 arrangement instead of $180).
    """

    id = db.Column(db.Integer, primary_key=True)
    dues_year_id = db.Column(
        db.Integer, db.ForeignKey("dues_year.id"), nullable=False
    )
    member_id = db.Column(db.Integer, db.ForeignKey("member.id"), nullable=False)
    plan = db.Column(db.String(10), nullable=False, default="standard")
    custom_total_cents = db.Column(db.Integer, nullable=True)

    member = db.relationship("Member")
    payments = db.relationship(
        "Payment", backref="member_year", cascade="all, delete-orphan",
        order_by="Payment.date",
    )

    __table_args__ = (
        db.UniqueConstraint("dues_year_id", "member_id", name="uq_year_member"),
    )


class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    member_year_id = db.Column(
        db.Integer, db.ForeignKey("member_year.id"), nullable=False
    )
    amount_cents = db.Column(db.Integer, nullable=False)
    date = db.Column(db.Date, nullable=False)
    method = db.Column(db.String(30), nullable=False, default="Cash")
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class BudgetCategory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    dues_year_id = db.Column(
        db.Integer, db.ForeignKey("dues_year.id"), nullable=False
    )
    name = db.Column(db.String(120), nullable=False)
    planned_cents = db.Column(db.Integer, nullable=False, default=0)


class Expense(db.Model):
    """Money the association spent. category_id is nullable so a
    category can be deleted without erasing the spending record;
    orphaned expenses read as 'Uncategorized'."""

    id = db.Column(db.Integer, primary_key=True)
    dues_year_id = db.Column(
        db.Integer, db.ForeignKey("dues_year.id"), nullable=False
    )
    category_id = db.Column(
        db.Integer, db.ForeignKey("budget_category.id"), nullable=True
    )
    amount_cents = db.Column(db.Integer, nullable=False)
    date = db.Column(db.Date, nullable=False)
    paid_to = db.Column(db.String(160), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    category = db.relationship("BudgetCategory")
