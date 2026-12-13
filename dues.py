"""Collecta standing and budget math.

Pure functions over model objects plus an explicit paid total, so
tests can control 'today' exactly. All money is integer cents.

Standing rules
--------------
- Standard total: monthly rhythm -> monthly_amount x 12;
  annual rhythm -> the annual amount.
- A member on the 'upfront' plan owes the year's upfront rate
  instead; a member on the 'custom' plan owes their custom total.
  Both are due in full from January 1 of the dues year.
- Expected-to-date: monthly standard members accrue one monthly
  amount per month from January through the current month
  (0 before the year starts, capped at the year total after it
  ends). Annual standard, upfront and custom members owe their
  full total from January 1 (0 before the year starts).
- Balance owed = total expected - paid, floored at 0.
  Overpayment therefore reads as Paid in full with a 0 balance.
- Behind (arrears) = expected-to-date - paid, floored at 0.
- Status: paid >= total -> 'Paid in full' ('Paid (upfront)' for
  the upfront plan); 0 < paid < total -> 'Part-paid';
  paid == 0 -> 'Not started'.
"""
import os
import re
from datetime import date
from urllib.parse import quote

CURRENCY_SYMBOLS = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "GHS": "₵",
    "NGN": "₦",
    "KES": "KSh ",
    "CAD": "$",
    "AUD": "$",
}


def current_today():
    """Today's date, overridable with the COLLECTA_TODAY env var
    (ISO date) so tests and demos can pin the calendar."""
    pinned = os.environ.get("COLLECTA_TODAY")
    if pinned:
        return date.fromisoformat(pinned)
    return date.today()


def fmt_cents(cents, currency="USD"):
    cents = int(cents or 0)
    symbol = CURRENCY_SYMBOLS.get(currency, f"{currency} ")
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{symbol}{cents // 100:,}.{cents % 100:02d}"


def months_elapsed(year, on):
    """Months of `year` that have begun on date `on`, 0..12.
    January counts as 1 once the year has started."""
    if on.year < year:
        return 0
    if on.year > year:
        return 12
    return on.month


def standard_total(dues_year):
    if dues_year.rhythm == "monthly":
        return (dues_year.monthly_amount_cents or 0) * 12
    return dues_year.annual_amount_cents or 0


def member_total(member_year, dues_year):
    """The member's full expected total for the year."""
    if member_year.plan == "custom" and member_year.custom_total_cents is not None:
        return member_year.custom_total_cents
    if member_year.plan == "upfront" and dues_year.upfront_rate_cents is not None:
        return dues_year.upfront_rate_cents
    return standard_total(dues_year)


def expected_to_date(member_year, dues_year, on):
    total = member_total(member_year, dues_year)
    if on < date(dues_year.year, 1, 1):
        return 0
    if member_year.plan in ("upfront", "custom"):
        return total
    if dues_year.rhythm == "annual":
        return total
    accrued = (dues_year.monthly_amount_cents or 0) * months_elapsed(
        dues_year.year, on
    )
    return min(accrued, total)


def standing(member_year, dues_year, paid_cents, on):
    """Full standing for one member in one dues year."""
    total = member_total(member_year, dues_year)
    due_now = expected_to_date(member_year, dues_year, on)
    paid = int(paid_cents or 0)
    if paid >= total:
        status = "Paid (upfront)" if member_year.plan == "upfront" else "Paid in full"
    elif paid > 0:
        status = "Part-paid"
    else:
        status = "Not started"
    return {
        "total_expected": total,
        "expected_to_date": due_now,
        "paid": paid,
        "balance": max(0, total - paid),
        "behind": max(0, due_now - paid),
        "status": status,
    }


def paid_total(member_year):
    return sum(p.amount_cents for p in member_year.payments)


def rate_description(member_year, dues_year, currency="USD"):
    """Short human description of the member's rate, for statements."""
    if member_year.plan == "custom":
        return f"{fmt_cents(member_year.custom_total_cents, currency)} custom rate for the year"
    if member_year.plan == "upfront":
        return f"{fmt_cents(dues_year.upfront_rate_cents, currency)} upfront rate for the year"
    if dues_year.rhythm == "monthly":
        return f"{fmt_cents(dues_year.monthly_amount_cents, currency)} per month"
    return f"{fmt_cents(dues_year.annual_amount_cents, currency)} for the year"


# ---------------- Budget math ----------------


def category_spent_cents(category_id, expenses):
    return sum(e.amount_cents for e in expenses if e.category_id == category_id)


def budget_rows(dues_year):
    """Per-category budgeted / spent / remaining / over-budget,
    plus an Uncategorized row when orphaned expenses exist."""
    expenses = list(dues_year.expenses)
    rows = []
    for cat in dues_year.categories:
        spent = category_spent_cents(cat.id, expenses)
        rows.append(
            {
                "category": cat,
                "name": cat.name,
                "planned": cat.planned_cents,
                "spent": spent,
                "remaining": cat.planned_cents - spent,
                "over": spent > cat.planned_cents,
            }
        )
    uncat = [e for e in expenses if e.category_id is None]
    if uncat:
        spent = sum(e.amount_cents for e in uncat)
        rows.append(
            {
                "category": None,
                "name": "Uncategorized",
                "planned": 0,
                "spent": spent,
                "remaining": -spent,
                "over": spent > 0,
            }
        )
    return rows


def fund_summary(dues_year):
    """Collected (all member payments) - spent (all expenses)."""
    collected = sum(
        p.amount_cents
        for member_year in dues_year.member_years
        for p in member_year.payments
    )
    spent = sum(e.amount_cents for e in dues_year.expenses)
    return {"collected": collected, "spent": spent, "on_hand": collected - spent}


# ---------------- Congratulations helpers ----------------
#
# When a member pays off their dues, Collecta prepares a warm
# message and hands it to the TREASURER's own apps (WhatsApp,
# Messages, Mail) through standard send links. Collecta sends
# nothing itself and holds no messaging credentials; the links
# below are pure string building so they are easy to test.

CONGRATS_TEMPLATE = (
    "Congratulations, {name}! 🎉 Your {year} dues for {association} "
    "are fully paid. Thank you for your faithfulness and support. "
    "God bless you!"
)

PAID_STATUSES = ("Paid in full", "Paid (upfront)")


def is_paid_in_full(standing_dict):
    return standing_dict["status"] in PAID_STATUSES


def congrats_message(member_name, year, association_name):
    """The default congratulations text with the placeholders in."""
    return CONGRATS_TEMPLATE.format(
        name=member_name, year=year, association=association_name
    )


def congrats_subject(year, association_name):
    return f"Your {year} dues are paid in full — {association_name}"


def whatsapp_digits(phone):
    """Normalize a phone number for a wa.me link: digits only,
    with a US country code (1) prefixed when a bare 10-digit
    number was entered. Returns None when there is nothing
    linkable (empty, or too short to be a real number)."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) < 11:
        return None
    return digits


def whatsapp_link(phone, message):
    digits = whatsapp_digits(phone)
    if digits is None:
        return None
    return f"https://wa.me/{digits}?text={quote(message, safe='')}"


def sms_target(phone):
    """The number as it appears in an sms: link — a leading +
    survives, spaces, dashes and parentheses do not."""
    return re.sub(r"[\s()\-]", "", phone or "") or None


def sms_link(phone, message):
    """iOS-compatible sms: link (the ?&body= form)."""
    target = sms_target(phone)
    if target is None:
        return None
    return f"sms:{target}?&body={quote(message, safe='')}"


def email_link(email, subject, message):
    address = (email or "").strip()
    if not address:
        return None
    return (
        f"mailto:{address}"
        f"?subject={quote(subject, safe='')}"
        f"&body={quote(message, safe='')}"
    )
