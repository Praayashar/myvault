from flask import Blueprint, render_template, request, jsonify
from flask_login import login_required, current_user
from models import db, Investment, SavingsGoal
from datetime import datetime, date
from sqlalchemy import func

investments = Blueprint('investments', __name__)

@investments.route('/investments')
@login_required
def index():
    today = date.today()
    all_inv = Investment.query.filter_by(user_id=current_user.id).order_by(Investment.maturity_date).all()

    fds = [i for i in all_inv if i.type == 'FD']
    rds = [i for i in all_inv if i.type == 'RD']
    mfs = [i for i in all_inv if i.type == 'MF']

    active = [i for i in all_inv if i.is_active]
    total_invested = sum(i.invested_now for i in active)
    # A payout deposit returns the principal only. Its interest already reached
    # the bank account quarter by quarter, so counting it here would show money
    # arriving twice.
    total_maturity = sum(i.amount_at_maturity for i in active)
    # Interest that is paid out as it is earned, reported separately.
    total_payout_interest = sum(i.total_payout_interest for i in active)

    goals = SavingsGoal.query.filter_by(user_id=current_user.id).order_by(SavingsGoal.target_date).all()
    total_goal_target = sum(g.target_amount for g in goals)
    total_goal_saved = sum(g.current_amount for g in goals)

    # Maturing soon (next 30 days)
    maturing_soon = [i for i in all_inv if i.is_active and i.maturity_date and
                     0 <= (i.maturity_date - today).days <= 30]

    return render_template('investments.html',
        term_label=term_label,
        today=today, fds=fds, rds=rds, mfs=mfs,
        total_invested=total_invested,
        total_maturity=total_maturity,
        expected_returns=sum(i.expected_interest for i in active),
        total_payout_interest=total_payout_interest,
        goals=goals,
        total_goal_target=total_goal_target,
        total_goal_saved=total_goal_saved,
        maturing_soon=maturing_soon
    )

PAYOUT_TYPES = ('cumulative', 'monthly', 'quarterly', 'half_yearly', 'annual')


def add_months(d, n):
    """Add n months, clamping to the end of a short month.

    31 January plus one month is 28 or 29 February, not 3 March.
    """
    import calendar
    y = d.year + (d.month - 1 + n) // 12
    m = (d.month - 1 + n) % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def term_breakdown(start, maturity):
    """Split the term into completed quarters and the leftover days.

    Returns (quarters, leftover_days, total_days, years, months). Banks pay
    compound interest for each quarter the deposit actually completes, then
    simple interest on whatever days remain. Treating the term as a decimal
    number of years, which is what this used to do, quietly disagrees with
    the figure printed on the FD receipt.
    """
    if not start or not maturity or maturity <= start:
        return 0, 0, 0, 0, 0
    total_days = (maturity - start).days
    quarters, cursor = 0, start
    while True:
        nxt = add_months(cursor, 3)
        if nxt > maturity:
            break
        cursor = nxt
        quarters += 1
    leftover_days = (maturity - cursor).days
    months = quarters * 3 + (leftover_days * 12) // 365
    years = months // 12
    return quarters, leftover_days, total_days, years, months % 12


def term_label(start, maturity):
    """Human wording for the term: '3 years 7 months, 1,310 days'."""
    q, rd, total, yrs, mths = term_breakdown(start, maturity)
    if not total:
        return ''
    parts = []
    if yrs:
        parts.append(f"{yrs} year" + ("s" if yrs != 1 else ""))
    if mths:
        parts.append(f"{mths} month" + ("s" if mths != 1 else ""))
    if not parts:
        parts.append(f"{total} day" + ("s" if total != 1 else ""))
        return parts[0]
    return f"{' '.join(parts)}, {total:,} days"


def _maturity_for(principal, rate, start, maturity, payout_type):
    """Maturity amount, worked out the way an Indian bank works it out.

    Compound quarterly for every completed quarter, then simple interest on
    the remaining days:

        A = P x (1 + r/400) ^ quarters x (1 + r x days / 36500)

    A payout deposit has no maturity amount beyond the principal, since the
    interest was handed over as it was earned.
    """
    if payout_type != 'cumulative':
        return principal
    if not (rate and maturity and start):
        return None
    quarters, leftover_days, total_days, _, _ = term_breakdown(start, maturity)
    if total_days <= 0:
        return None
    amount = principal * ((1 + rate / 400.0) ** quarters)
    if leftover_days:
        amount *= (1 + rate * leftover_days / 36500.0)
    return round(amount, 2)


def _rd_maturity(monthly, rate, months):
    """Maturity of a recurring deposit, the way Indian banks work it out.

        M = R x [(1+i)^n - 1] / [1 - (1+i)^(-1/3)]

    with i the quarterly rate (yearly rate / 400) and n the number of
    quarters (months / 3). Each instalment earns compound interest only for
    the months it actually stays in the deposit, which is why an RD is worth
    less than the same total sitting as a lump sum for the full term.

    Checked against published bank calculators: 5,000 a month for 36 months
    at 7% gives 2,00,686, and 5,000 a month for 12 months at 8% gives 62,647.
    """
    if not (monthly and rate and months):
        return None
    i = rate / 400.0
    n = months / 3.0
    return round(monthly * ((1 + i) ** n - 1) / (1 - (1 + i) ** (-1 / 3.0)), 2)


def _apply_fields(inv, data):
    """Read the form into an Investment. Shared by add and edit so the two
    cannot drift apart."""
    inv.type = (data['type'] or '').strip()
    is_rd = inv.type.upper() == 'RD'

    payout_type = (data.get('payout_type') or 'cumulative').strip()
    if payout_type not in PAYOUT_TYPES:
        payout_type = 'cumulative'
    # A recurring deposit always reinvests; banks do not pay RD interest out.
    if is_rd:
        payout_type = 'cumulative'

    inv.start_date = (datetime.strptime(data['start_date'], '%Y-%m-%d').date()
                      if data.get('start_date') else date.today())

    if is_rd:
        monthly = float(data.get('monthly_amount') or 0)
        if monthly <= 0:
            raise ValueError('Monthly instalment must be more than 0.')
        tenure = int(float(data.get('tenure_months') or 0))
        if tenure < 1:
            raise ValueError('Tenure must be at least 1 month.')
        if tenure > 240:
            raise ValueError('Tenure looks too long. Enter the number of months.')
        inv.monthly_amount = monthly
        inv.tenure_months = tenure
        # principal carries the full amount that will be paid in, so anything
        # that already reads principal keeps working.
        inv.principal = round(monthly * tenure, 2)
        # The maturity date follows from the tenure, so it is not asked for.
        inv.maturity_date = add_months(inv.start_date, tenure)
    else:
        principal = float(data['principal'])
        if principal <= 0:
            raise ValueError('Principal must be more than 0.')
        inv.principal = principal
        inv.monthly_amount = None
        inv.tenure_months = None
        inv.maturity_date = (datetime.strptime(data['maturity_date'], '%Y-%m-%d').date()
                             if data.get('maturity_date') else None)

    inv.name = (data['name'] or '').strip()
    inv.interest_rate = float(data.get('interest_rate') or 0)
    inv.bank_name = (data.get('bank_name') or '').strip()
    inv.deposit_number = (data.get('deposit_number') or '').strip() or None
    inv.payout_type = payout_type
    inv.notes = (data.get('notes') or '').strip()

    # A figure typed in by hand wins: the bank's own receipt is authoritative.
    # Left blank, we calculate it.
    typed = data.get('maturity_amount')
    typed = float(typed) if typed not in (None, '', 'None') else None
    if payout_type != 'cumulative':
        inv.maturity_amount = None          # nothing to show, principal comes back
    elif typed:
        inv.maturity_amount = typed
    elif is_rd:
        inv.maturity_amount = _rd_maturity(
            inv.monthly_amount, inv.interest_rate, inv.tenure_months
        )
    else:
        inv.maturity_amount = _maturity_for(
            inv.principal, inv.interest_rate, inv.start_date,
            inv.maturity_date, payout_type
        )
    return inv


@investments.route('/investments/add', methods=['POST'])
@login_required
def add_investment():
    data = request.get_json(silent=True) or {}
    try:
        inv = _apply_fields(Investment(user_id=current_user.id), data)
        db.session.add(inv)
        db.session.commit()
        return jsonify({'success': True})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400


@investments.route('/investments/get/<int:id>')
@login_required
def get_investment(id):
    """Load one investment so the Add form can be reused for editing."""
    inv = Investment.query.filter_by(id=id, user_id=current_user.id).first()
    if not inv:
        return jsonify({'success': False, 'message': 'Not found.'}), 404
    return jsonify({'success': True, 'investment': {
        'id': inv.id,
        'type': inv.type,
        'name': inv.name,
        'principal': inv.principal,
        'interest_rate': inv.interest_rate,
        'start_date': inv.start_date.isoformat() if inv.start_date else '',
        'maturity_date': inv.maturity_date.isoformat() if inv.maturity_date else '',
        'maturity_amount': inv.maturity_amount,
        'bank_name': inv.bank_name or '',
        'deposit_number': inv.deposit_number or '',
        'monthly_amount': inv.monthly_amount,
        'tenure_months': inv.tenure_months,
        'payout_type': inv.payout_type or 'cumulative',
        'notes': inv.notes or '',
    }})


@investments.route('/investments/edit/<int:id>', methods=['POST'])
@login_required
def edit_investment(id):
    inv = Investment.query.filter_by(id=id, user_id=current_user.id).first()
    if not inv:
        return jsonify({'success': False, 'message': 'Not found.'}), 404
    data = request.get_json(silent=True) or {}
    try:
        _apply_fields(inv, data)
        db.session.commit()
        return jsonify({'success': True})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 400


@investments.route('/investments/close/<int:id>', methods=['POST'])
@login_required
def close_investment(id):
    inv = Investment.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    inv.is_active = False
    db.session.commit()
    return jsonify({'success': True})

@investments.route('/investments/delete/<int:id>', methods=['POST'])
@login_required
def delete_investment(id):
    inv = Investment.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    db.session.delete(inv)
    db.session.commit()
    return jsonify({'success': True})

# ===== SAVINGS GOALS =====
@investments.route('/goals/add', methods=['POST'])
@login_required
def add_goal():
    data = request.get_json()
    try:
        # A target of 0 used to save happily and then crash the whole
        # Investments page with a divide-by-zero on every load - and the
        # delete button lived on that dead page, so it was unrecoverable.
        target = float(data['target_amount'])
        if target <= 0:
            return jsonify({'success': False,
                            'message': 'Target amount must be more than 0.'}), 400
        goal = SavingsGoal(
            user_id=current_user.id,
            name=data['name'],
            target_amount=target,
            current_amount=float(data.get('current_amount', 0)),
            target_date=datetime.strptime(data['target_date'], '%Y-%m-%d').date() if data.get('target_date') else None
        )
        db.session.add(goal)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@investments.route('/goals/update/<int:id>', methods=['POST'])
@login_required
def update_goal(id):
    goal = SavingsGoal.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    data = request.get_json()
    goal.current_amount = float(data.get('current_amount', goal.current_amount))
    db.session.commit()
    return jsonify({'success': True})

@investments.route('/goals/delete/<int:id>', methods=['POST'])
@login_required
def delete_goal(id):
    goal = SavingsGoal.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    db.session.delete(goal)
    db.session.commit()
    return jsonify({'success': True})
