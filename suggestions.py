"""
Suggestion lists for the text fields people retype constantly.

These are suggestions, not restrictions. Every field stays an ordinary text
input with a <datalist> attached, so your father can tap and pick, and you can
still type anything that is not on the list. A hard <select> would block the
first bank or name nobody predicted.

Anything already entered is offered first, so the list teaches itself: type
your mother's name once and it is one tap from then on.
"""

from flask import g
from flask_login import current_user

from models import db, User, Investment, AccountDirectory, Insurance

# Public sector, private, small finance and the co-operative banks that matter
# in Gujarat, plus the brokers and Post Office that hold deposits and funds.
BANKS = (
    'State Bank of India', 'Union Bank of India', 'Bank of Baroda',
    'Punjab National Bank', 'Canara Bank', 'Bank of India', 'Indian Bank',
    'Central Bank of India', 'Indian Overseas Bank', 'UCO Bank',
    'Bank of Maharashtra', 'Punjab & Sind Bank', 'IDBI Bank',
    'HDFC Bank', 'ICICI Bank', 'Axis Bank', 'Kotak Mahindra Bank',
    'IndusInd Bank', 'Yes Bank', 'IDFC FIRST Bank', 'Federal Bank',
    'RBL Bank', 'Bandhan Bank', 'South Indian Bank', 'Karnataka Bank',
    'Karur Vysya Bank', 'City Union Bank', 'DCB Bank', 'CSB Bank',
    'Jammu & Kashmir Bank', 'Tamilnad Mercantile Bank',
    'AU Small Finance Bank', 'Equitas Small Finance Bank',
    'Ujjivan Small Finance Bank', 'Jana Small Finance Bank',
    'Saraswat Co-operative Bank', 'Kalupur Commercial Co-operative Bank',
    'The Mehsana Urban Co-operative Bank', 'Gujarat State Co-operative Bank',
    'India Post Payments Bank', 'Post Office',
    'Zerodha', 'Groww', 'Upstox', 'Angel One', 'ICICI Direct', 'HDFC Securities',
)

INSURERS = (
    # Life
    'Life Insurance Corporation of India', 'HDFC Life', 'SBI Life',
    'ICICI Prudential Life', 'Max Life', 'Bajaj Allianz Life',
    'Kotak Life', 'Tata AIA Life', 'Aditya Birla Sun Life', 'PNB MetLife',
    # Health and general
    'Star Health', 'Niva Bupa', 'Care Health', 'HDFC Ergo', 'ICICI Lombard',
    'Bajaj Allianz General', 'Tata AIG', 'New India Assurance',
    'The Oriental Insurance Company', 'United India Insurance',
    'National Insurance', 'Reliance General', 'SBI General',
    'Cholamandalam MS', 'Go Digit', 'Acko', 'Future Generali',
    'ManipalCigna', 'Zuno General Insurance',
)


def _merge(used, standard):
    """Things already entered come first, then the standard list, no repeats.

    Matching ignores case and spacing so 'union bank of india' typed last year
    does not show up twice next to the proper spelling.
    """
    out, seen = [], set()
    for value in list(used) + list(standard):
        if not value:
            continue
        value = str(value).strip()
        key = ''.join(value.lower().split())
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _used(column, model):
    """Distinct non-empty values this user has already entered."""
    rows = (db.session.query(column)
            .filter(model.user_id == current_user.id, column.isnot(None))
            .distinct().all())
    return [r[0] for r in rows if r[0] and str(r[0]).strip()]


def people():
    """Everyone with a profile, plus any other name already used on a deposit.

    So the list starts with the family and quietly learns relatives who have
    no login of their own.
    """
    names = [u.name for u in User.query.order_by(User.id).all() if u.name]
    return _merge(names + _used(Investment.name, Investment), ())


def banks():
    used = (_used(Investment.bank_name, Investment)
            + _used(AccountDirectory.account_name, AccountDirectory))
    return _merge(used, BANKS)


def insurers():
    return _merge(_used(Insurance.provider, Insurance), INSURERS)


def register(app):
    """Expose these to templates as functions, not values.

    As functions they cost nothing on the pages that do not use them, which
    matters on a free instance where every query is a little slower.
    """
    @app.context_processor
    def _inject():
        return {'mv_people': people, 'mv_banks': banks, 'mv_insurers': insurers}
