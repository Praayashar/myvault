"""
One edit layer for every record type in MyVault.

Why generic: there are twenty record types. Forty hand written routes would be
forty places for a bug to hide, and new fields would quietly stop being
editable because someone forgot to update the matching edit route.

Why it is still safe:

  * Every type is listed below by hand. Nothing is editable unless it appears
    in EDITABLE, so no model is exposed by accident.
  * Fields are whitelisted per type with an explicit coercion. id, user_id and
    created_at are never in a whitelist, so a crafted request cannot reassign
    a record to another person.
  * Ownership is checked on every lookup. A record belonging to someone else
    is a plain 404, which also avoids confirming that the id exists.
  * Derived values (vault encryption, GST splits, FD maturity) are recomputed
    by the hook below rather than taken from the request.

Investments keep their own edit route, because the maturity calculation
depends on the payout type and belongs with the rest of that logic.
"""

from datetime import datetime, date

from flask import Blueprint, request, jsonify, current_app
from flask_login import login_required, current_user

from models import (
    db, Expense, Income, Subscription, EMI, SavingsGoal, BudgetLimit,
    PasswordVault, AccountDirectory, DocumentVault, Vehicle, HealthRecord,
    FamilyNotice, ImportantDate, Insurance, BusinessExpense,
)
from routes.life import FuelLog, HomeTask, HomeLog, GasLog, Trip, TripExpense
from routes.vault import TicketVault

edit_bp = Blueprint('edit_bp', __name__)


# ---------------------------------------------------------------------------
# Coercion
# ---------------------------------------------------------------------------
def _num(v, cast, default=None):
    if v in (None, '', 'None'):
        return default
    return cast(v)


def c_str(v):
    return (str(v).strip() or None) if v not in (None, '') else None


def c_text(v):
    return (str(v).strip() or None) if v not in (None, '') else None


def c_float(v):
    return _num(v, float)


def c_float0(v):
    return _num(v, float, 0.0)


def c_int(v):
    return _num(v, lambda x: int(float(x)))


def c_date(v):
    if v in (None, '', 'None'):
        return None
    if isinstance(v, date):
        return v
    return datetime.strptime(str(v), '%Y-%m-%d').date()


def c_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).lower() in ('1', 'true', 'yes', 'on')


def out(v):
    """Make a stored value safe for JSON and ready to drop into a form field."""
    if v is None:
        return ''
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return v


# ---------------------------------------------------------------------------
# Per type hooks
# ---------------------------------------------------------------------------
def _vault_password_in(inst, data):
    """Re-encrypt rather than storing whatever arrived. A blank field means
    'leave the existing password alone', so an edit of the username does not
    wipe the password."""
    from routes.vault import encode_password
    raw = (data.get('password') or '').strip()
    if raw:
        inst.password = encode_password(raw)


def _vault_password_out(inst, payload):
    from routes.vault import decode_password
    payload['password'] = decode_password(inst.password) if inst.password else ''
    return payload


def _business_in(inst, data):
    """Recompute the GST split here rather than trusting the posted figures."""
    from routes.business import _split_gst, GSTIN_RE
    gstin = (data.get('vendor_gstin') or '').strip().upper()
    if gstin and not GSTIN_RE.match(gstin):
        raise ValueError('That GSTIN does not look valid. It should be 15 '
                         'characters, e.g. 24ABCDE1234F1Z5.')
    inst.vendor_gstin = gstin or None

    supply = data.get('supply_type') or 'intra'
    rate = float(data.get('gst_rate') or 0)
    if rate == 0:
        supply = 'none'
    inst.supply_type = supply
    taxable = float(data.get('taxable_value') or 0)
    if taxable <= 0:
        raise ValueError('Taxable value must be more than 0.')
    inst.cgst, inst.sgst, inst.igst = _split_gst(taxable, rate, supply)
    inst.total_amount = round(taxable + inst.cgst + inst.sgst + inst.igst, 2)
    inst.claim_input_credit = c_bool(data.get('claim_input_credit', True)) and rate > 0


def _emi_check(inst, data):
    if (inst.total_installments or 0) <= 0:
        raise ValueError('Number of instalments must be more than 0.')
    if (inst.paid_installments or 0) > inst.total_installments:
        raise ValueError('Paid instalments cannot be more than the total.')


def _goal_check(inst, data):
    if (inst.target_amount or 0) <= 0:
        raise ValueError('Target amount must be more than 0.')


def _positive(field, label):
    def check(inst, data):
        if (getattr(inst, field) or 0) <= 0:
            raise ValueError(f'{label} must be more than 0.')
    return check


# ---------------------------------------------------------------------------
# The registry. Adding a type here is the only way to make it editable.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Blank values that the record cannot live without.
#
# Every coercer above turns an empty box into None. For a column the database
# allows to be empty that is fine. For one it does not, the old behaviour was
# to write NULL anyway, and a page that printed that value then crashed for
# good, with its delete button stranded on the dead page. Clearing the date on
# a single expense was enough to take the Dashboard down.
#
# So a blank is refused here, with a message naming the field, and a number
# that cannot be empty falls back to 0 rather than erroring, since zero is a
# real answer for a count or an amount.
# ---------------------------------------------------------------------------
def _label(name):
    return name.replace('_', ' ').capitalize()


# Fields the database happens to allow as empty, but that a page prints
# without checking, so an empty one takes that page down for good. Found by
# clearing every field of every type in turn and reloading every page.
REQUIRED = {
    'expense':      ('date',),
    'income':       ('date',),
    'subscription': ('billing_cycle',),
    'emi':          ('paid_installments',),
    'fuel':         ('date',),
    'health':       ('date',),
    'homelog':      ('date',),
    'gas':          ('date',),
    'tripexpense':  ('date',),
    'account':      ('account_type',),
    'document':     ('doc_type',),
}


def _checked(kind, model, name, value):
    if value is not None:
        return value
    col = model.__table__.columns.get(name)
    must_have = name in REQUIRED.get(kind, ()) or (col is not None and not col.nullable)
    if not must_have:
        return value
    t = str(col.type).upper() if col is not None else ''
    if 'INT' in t:
        return 0
    if 'FLOAT' in t or 'NUMER' in t:
        return 0.0
    raise ValueError(f'{_label(name)} cannot be left blank.')


S, T, F, F0, I, D, B = c_str, c_text, c_float, c_float0, c_int, c_date, c_bool

EDITABLE = {
    'expense':      (Expense, {'amount': F, 'category': S, 'payment_method': S,
                               'description': S, 'notes': T, 'date': D,
                               'is_recurring': B}, _positive('amount', 'Amount')),
    'income':       (Income, {'amount': F, 'source': S, 'description': S,
                              'date': D, 'is_recurring': B}, _positive('amount', 'Amount')),
    'budget':       (BudgetLimit, {'category': S, 'monthly_limit': F},
                     _positive('monthly_limit', 'Budget limit')),
    'subscription': (Subscription, {'name': S, 'amount': F, 'billing_cycle': S,
                                    'renewal_date': D, 'category': S, 'notes': T}, None),
    'emi':          (EMI, {'name': S, 'total_amount': F, 'emi_amount': F,
                           'total_installments': I, 'paid_installments': I,
                           'due_date': I, 'start_date': D, 'notes': T}, _emi_check),
    'insurance':    (Insurance, {'type': S, 'provider': S, 'policy_number': S,
                                 'premium_amount': F0, 'premium_due_date': D,
                                 'sum_insured': F0, 'nominee': S, 'notes': T}, None),
    'goal':         (SavingsGoal, {'name': S, 'target_amount': F,
                                   'current_amount': F0, 'target_date': D}, _goal_check),
    'vehicle':      (Vehicle, {'name': S, 'registration_number': S,
                               'insurance_expiry': D, 'puc_expiry': D,
                               'last_service_date': D, 'next_service_km': I,
                               'current_km': I, 'notes': T}, None),
    'fuel':         (FuelLog, {'vehicle_id': I, 'amount': F, 'litres': F,
                               'km_reading': I, 'date': D, 'notes': T}, None),
    'health':       (HealthRecord, {'record_type': S, 'title': S, 'amount': F0,
                                    'date': D, 'doctor_name': S, 'notes': T}, None),
    'hometask':     (HomeTask, {'title': S, 'frequency_days': I, 'next_due': D,
                                'last_done': D, 'contact_name': S,
                                'contact_phone': S, 'notes': T}, None),
    'homelog':      (HomeLog, {'title': S, 'amount': F0, 'date': D, 'notes': T}, None),
    'gas':          (GasLog, {'amount': F0, 'date': D, 'notes': T}, None),
    'trip':         (Trip, {'name': S, 'destination': S, 'budget': F0,
                            'start_date': D, 'end_date': D, 'notes': T}, None),
    'tripexpense':  (TripExpense, {'category': S, 'description': S,
                                   'amount': F, 'date': D}, _positive('amount', 'Amount')),
    'password':     (PasswordVault, {'app_name': S, 'category': S, 'username': S,
                                     'email': S, 'website_url': S, 'notes': T}, None),
    'account':      (AccountDirectory, {'account_type': S, 'account_name': S,
                                        'account_number': S, 'ifsc_code': S,
                                        'branch': S, 'notes': T}, None),
    'document':     (DocumentVault, {'doc_type': S, 'doc_name': S, 'doc_number': S,
                                     'expiry_date': D, 'notes': T}, None),
    'ticket':       (TicketVault, {'title': S, 'ticket_type': S, 'booking_ref': S,
                                   'from_location': S, 'to_location': S,
                                   'travel_date': D, 'amount': F0, 'notes': T}, None),
    'notice':       (FamilyNotice, {'message': T, 'is_pinned': B}, None),
    'importantdate': (ImportantDate, {'title': S, 'date': D, 'type': S,
                                      'reminder_days': I, 'notes': T}, None),
    'businessexpense': (BusinessExpense, {'date': D, 'vendor_name': S,
                                          'invoice_number': S, 'category': S,
                                          'taxable_value': F, 'gst_rate': F0,
                                          'payment_mode': S, 'notes': T}, None),
}

# Types that need more than plain field assignment.
HOOKS_IN = {'password': _vault_password_in, 'businessexpense': _business_in}
HOOKS_OUT = {'password': _vault_password_out}

# Types only the admin may touch.
ADMIN_ONLY = {'businessexpense'}

# Extra values to send back for the form, beyond the editable whitelist.
EXTRA_OUT = {
    'businessexpense': ('vendor_gstin', 'supply_type', 'claim_input_credit'),
    'subscription': ('is_active',),
}


def _lookup(kind, record_id):
    """Fetch the record, or None if it is not this user's to touch."""
    spec = EDITABLE.get(kind)
    if not spec:
        return None, None
    model, fields, check = spec

    if kind in ADMIN_ONLY and current_user.role != 'admin':
        return None, None

    if kind == 'tripexpense':
        # No user_id of its own. Ownership runs through the parent trip.
        inst = (db.session.query(TripExpense)
                .join(Trip, TripExpense.trip_id == Trip.id)
                .filter(TripExpense.id == record_id,
                        Trip.user_id == current_user.id)
                .first())
    else:
        inst = model.query.filter_by(id=record_id, user_id=current_user.id).first()
    return inst, spec


@edit_bp.route('/edit/<kind>/<int:record_id>', methods=['GET'])
@login_required
def get_record(kind, record_id):
    inst, spec = _lookup(kind, record_id)
    if not inst:
        return jsonify({'success': False, 'message': 'Not found.'}), 404
    _, fields, _ = spec

    payload = {f: out(getattr(inst, f, None)) for f in fields}
    for f in EXTRA_OUT.get(kind, ()):
        payload[f] = out(getattr(inst, f, None))
    hook = HOOKS_OUT.get(kind)
    if hook:
        payload = hook(inst, payload)
    payload['id'] = inst.id
    return jsonify({'success': True, 'record': payload})


@edit_bp.route('/edit/<kind>/<int:record_id>', methods=['POST'])
@login_required
def save_record(kind, record_id):
    inst, spec = _lookup(kind, record_id)
    if not inst:
        return jsonify({'success': False, 'message': 'Not found.'}), 404
    _, fields, check = spec

    data = request.get_json(silent=True) or {}
    model = spec[0]
    try:
        for name, coerce in fields.items():
            if name in data:                      # absent means leave as is
                setattr(inst, name, _checked(kind, model, name, coerce(data[name])))

        hook = HOOKS_IN.get(kind)
        if hook:
            hook(inst, data)
        if check:
            check(inst, data)

        db.session.commit()
        return jsonify({'success': True})
    except ValueError as e:
        db.session.rollback()
        msg = str(e)
        # Coercion errors read like Python, not like help. Replace them.
        if any(t in msg for t in ('does not match format', 'invalid literal',
                                  'could not convert', 'unconverted data')):
            msg = 'Please check the numbers and dates you entered.'
        return jsonify({'success': False, 'message': msg}), 400
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('edit failed for %s/%s', kind, record_id)
        return jsonify({'success': False, 'message': str(e)}), 400
