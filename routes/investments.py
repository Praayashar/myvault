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
    total_invested = sum(i.principal for i in active)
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
        today=today, fds=fds, rds=rds, mfs=mfs,
        total_invested=total_invested,
        total_maturity=total_maturity,
        expected_returns=total_maturity - total_invested,
        total_payout_interest=total_payout_interest,
        goals=goals,
        total_goal_target=total_goal_target,
        total_goal_saved=total_goal_saved,
        maturing_soon=maturing_soon
    )

PAYOUT_TYPES = ('cumulative', 'monthly', 'quarterly', 'half_yearly', 'annual')


def _maturity_for(principal, rate, start, maturity, payout_type):
    """Work out the maturity amount.

    Two corrections over the original version:

    1. Indian bank FDs and RDs compound QUARTERLY, not annually. The old
       formula used (1 + r/100) ** years, which understates every cumulative
       deposit. On 10 lakh at 6.4% over four years that was about Rs 7,300 short.

    2. A payout deposit (quarterly, monthly and so on) has no maturity amount
       beyond the principal. The interest was handed over as it was earned.
    """
    if payout_type != 'cumulative':
        return principal
    if not (rate and maturity and start):
        return None
    years = (maturity - start).days / 365.0
    if years <= 0:
        return None
    return round(principal * ((1 + rate / 400.0) ** (4 * years)), 2)


def _apply_fields(inv, data):
    """Read the form into an Investment. Shared by add and edit so the two
    cannot drift apart."""
    payout_type = (data.get('payout_type') or 'cumulative').strip()
    if payout_type not in PAYOUT_TYPES:
        payout_type = 'cumulative'

    principal = float(data['principal'])
    if principal <= 0:
        raise ValueError('Principal must be more than 0.')

    inv.type = data['type']
    inv.name = (data['name'] or '').strip()
    inv.principal = principal
    inv.interest_rate = float(data.get('interest_rate') or 0)
    inv.start_date = (datetime.strptime(data['start_date'], '%Y-%m-%d').date()
                      if data.get('start_date') else date.today())
    inv.maturity_date = (datetime.strptime(data['maturity_date'], '%Y-%m-%d').date()
                         if data.get('maturity_date') else None)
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
