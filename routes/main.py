from flask import (Blueprint, render_template, request, jsonify, redirect,
                   url_for, send_from_directory, current_app)
import os
from flask_login import login_required, current_user
from werkzeug.security import generate_password_hash
from models import db, Expense, Income, Subscription, EMI, Investment, SavingsGoal, FamilyNotice, ImportantDate, User
from datetime import datetime, date, timedelta
from sqlalchemy import func

main = Blueprint('main', __name__)

EXPENSE_CATEGORIES = ['Food', 'Travel', 'Shopping', 'Bills', 'Entertainment', 'Health', 'Fuel', 'Education', 'Groceries', 'Other']
PAYMENT_METHODS = ['UPI', 'Cash', 'Credit Card', 'Debit Card', 'Net Banking', 'Cheque']

@main.route('/dashboard')
@login_required
def dashboard():
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)

    # Weekly spending
    weekly_expenses = db.session.query(func.sum(Expense.amount)).filter(
        Expense.user_id == current_user.id,
        Expense.date >= week_start
    ).scalar() or 0

    # Monthly spending
    monthly_expenses = db.session.query(func.sum(Expense.amount)).filter(
        Expense.user_id == current_user.id,
        Expense.date >= month_start
    ).scalar() or 0

    # Monthly income
    monthly_income = db.session.query(func.sum(Income.amount)).filter(
        Income.user_id == current_user.id,
        Income.date >= month_start
    ).scalar() or 0

    # Net worth = investments + savings goals current - EMI remaining
    total_investments = db.session.query(func.sum(Investment.principal)).filter(
        Investment.user_id == current_user.id,
        Investment.is_active == True
    ).scalar() or 0

    total_savings = db.session.query(func.sum(SavingsGoal.current_amount)).filter(
        SavingsGoal.user_id == current_user.id
    ).scalar() or 0

    net_worth = total_investments + total_savings

    # Upcoming renewals (next 7 days)
    upcoming_subs = Subscription.query.filter(
        Subscription.user_id == current_user.id,
        Subscription.renewal_date >= today,
        Subscription.renewal_date <= today + timedelta(days=7),
        Subscription.is_active == True
    ).order_by(Subscription.renewal_date).all()

    # Recent expenses
    recent_expenses = Expense.query.filter_by(user_id=current_user.id)\
        .order_by(Expense.date.desc(), Expense.created_at.desc()).limit(5).all()

    # Pinned notices
    pinned_notices = FamilyNotice.query.filter_by(is_pinned=True)\
        .order_by(FamilyNotice.created_at.desc()).limit(3).all()

    # Upcoming important dates
    upcoming_dates = ImportantDate.query.filter(
        ImportantDate.user_id == current_user.id,
        ImportantDate.date >= today,
        ImportantDate.date <= today + timedelta(days=30)
    ).order_by(ImportantDate.date).limit(3).all()

    # Category breakdown this month
    category_data = db.session.query(
        Expense.category, func.sum(Expense.amount)
    ).filter(
        Expense.user_id == current_user.id,
        Expense.date >= month_start
    ).group_by(Expense.category).all()

    return render_template('dashboard.html',
        weekly_expenses=weekly_expenses,
        monthly_expenses=monthly_expenses,
        monthly_income=monthly_income,
        net_worth=net_worth,
        upcoming_subs=upcoming_subs,
        recent_expenses=recent_expenses,
        pinned_notices=pinned_notices,
        upcoming_dates=upcoming_dates,
        category_data=category_data,
        today=today,
        categories=EXPENSE_CATEGORIES,
        payment_methods=PAYMENT_METHODS
    )

@main.route('/quick-add', methods=['POST'])
@login_required
def quick_add():
    data = request.get_json()
    try:
        expense = Expense(
            user_id=current_user.id,
            amount=float(data['amount']),
            category=data['category'],
            payment_method=data.get('payment_method', 'UPI'),
            description=data.get('description', ''),
            notes=data.get('notes', ''),
            date=datetime.strptime(data.get('date', date.today().isoformat()), '%Y-%m-%d').date()
        )
        db.session.add(expense)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Expense added!'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@main.route('/settings')
@login_required
def settings():
    all_users = User.query.all() if current_user.role == 'admin' else []
    return render_template('settings.html', all_users=all_users)

# ===========================================================================
# Family profiles: rename and remove.
#
# Both are admin only, and both refuse the two moves that would lock everyone
# out: deleting yourself, and deleting the last admin.
#
# Removing a profile never orphans data. If the person has records, the caller
# must say which member they move to, and everything is reassigned inside one
# transaction before the profile goes.
# ===========================================================================

# Every table that stores a user_id. Keeping this in one place means a new
# table is one line here rather than a silent gap that loses records.
def _owned_tables():
    from models import (Expense, Income, Subscription, EMI, Insurance,
                        Investment, SavingsGoal, BudgetLimit, Vehicle,
                        HealthRecord, PasswordVault, AccountDirectory,
                        DocumentVault, FamilyNotice, ImportantDate,
                        BusinessExpense, ReminderLog)
    from routes.life import FuelLog, HomeTask, HomeLog, GasLog, Trip
    from routes.vault import TicketVault
    return [
        ('Expenses', Expense), ('Income', Income),
        ('Subscriptions', Subscription), ('EMI', EMI), ('Insurance', Insurance),
        ('Investments', Investment), ('Savings goals', SavingsGoal),
        ('Budgets', BudgetLimit), ('Vehicles', Vehicle),
        ('Fuel logs', FuelLog), ('Health records', HealthRecord),
        ('Home tasks', HomeTask), ('Home logs', HomeLog),
        ('Gas logs', GasLog), ('Trips', Trip),
        ('Passwords', PasswordVault), ('Bank accounts', AccountDirectory),
        ('Documents', DocumentVault), ('Tickets', TicketVault),
        ('Notices', FamilyNotice), ('Important dates', ImportantDate),
        ('Business expenses', BusinessExpense), ('Reminder log', ReminderLog),
    ]


def _admin_only():
    if current_user.role != 'admin':
        return jsonify({'success': False,
                        'message': 'Only the admin can do this.'}), 403
    return None


@main.route('/settings/member/rename', methods=['POST'])
@login_required
def rename_member():
    """Rename a profile, and carry the name across to records that used it.

    The Family page groups investments by the name typed on them, so leaving
    the old name on an FD would quietly drop it off that person's page.
    """
    blocked = _admin_only()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get('user_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Invalid request.'}), 400

    new_name = (data.get('name') or '').strip()
    if len(new_name) < 2:
        return jsonify({'success': False,
                        'message': 'Please enter a name of at least 2 letters.'}), 400

    person = db.session.get(User, user_id)
    if not person:
        return jsonify({'success': False, 'message': 'That profile no longer exists.'}), 404

    old_name = person.name
    person.name = new_name

    # Retitle investments that carried the old name, ignoring case and spacing.
    from models import Investment
    norm = lambda x: ''.join(str(x or '').lower().split())
    moved = 0
    for inv in Investment.query.all():
        if norm(inv.name) == norm(old_name):
            inv.name = new_name
            moved += 1
    db.session.commit()

    note = f' and {moved} record{"s" if moved != 1 else ""} retitled' if moved else ''
    return jsonify({'success': True,
                    'message': f'Renamed to {new_name}{note}.'})


@main.route('/settings/member/<int:user_id>/records')
@login_required
def member_records(user_id):
    """What this profile holds, so the page can warn before removing it."""
    blocked = _admin_only()
    if blocked:
        return blocked

    person = db.session.get(User, user_id)
    if not person:
        return jsonify({'success': False, 'message': 'Not found.'}), 404

    counts, total = [], 0
    for label, model in _owned_tables():
        n = model.query.filter_by(user_id=user_id).count()
        if n:
            counts.append({'label': label, 'count': n})
            total += n

    others = [{'id': u.id, 'name': u.name}
              for u in User.query.order_by(User.id).all() if u.id != user_id]
    return jsonify({'success': True, 'name': person.name, 'total': total,
                    'counts': counts, 'others': others})


@main.route('/settings/member/delete', methods=['POST'])
@login_required
def delete_member():
    blocked = _admin_only()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get('user_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Invalid request.'}), 400

    person = db.session.get(User, user_id)
    if not person:
        return jsonify({'success': False, 'message': 'That profile no longer exists.'}), 404
    if person.id == current_user.id:
        return jsonify({'success': False,
                        'message': 'You cannot remove your own profile.'}), 400
    if person.role == 'admin' and User.query.filter_by(role='admin').count() <= 1:
        return jsonify({'success': False,
                        'message': 'This is the only admin. Make someone else '
                                   'admin first, or nobody can manage the app.'}), 400

    total = sum(m.query.filter_by(user_id=user_id).count()
                for _, m in _owned_tables())

    move_to = data.get('move_to')
    if total and not move_to:
        return jsonify({'success': False, 'needs_move': True, 'total': total,
                        'message': f'{person.name} has {total} records. '
                                   f'Choose who they move to first.'}), 400

    try:
        if total:
            target = db.session.get(User, int(move_to))
            if not target or target.id == user_id:
                return jsonify({'success': False,
                                'message': 'Choose a different person to move the records to.'}), 400

            from models import BudgetLimit
            for label, model in _owned_tables():
                if model is BudgetLimit:
                    # One budget per category per person. Drop any that would
                    # collide rather than leaving two limits on one category.
                    existing = {b.category for b in
                                BudgetLimit.query.filter_by(user_id=target.id).all()}
                    for b in BudgetLimit.query.filter_by(user_id=user_id).all():
                        if b.category in existing:
                            db.session.delete(b)
                        else:
                            b.user_id = target.id
                    continue
                model.query.filter_by(user_id=user_id).update(
                    {'user_id': target.id}, synchronize_session=False)

            # Investments titled with the removed person's name follow them.
            from models import Investment
            norm = lambda x: ''.join(str(x or '').lower().split())
            for inv in Investment.query.filter_by(user_id=target.id).all():
                if norm(inv.name) == norm(person.name):
                    inv.name = target.name

        name = person.name
        db.session.delete(person)
        db.session.commit()
        moved = f' and {total} records moved' if total else ''
        return jsonify({'success': True,
                        'message': f'{name} removed{moved}.'})
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('member delete failed')
        return jsonify({'success': False, 'message': str(e)}), 400


@main.route('/sw.js')
def service_worker():
    """Served from the root, not /static/, so the worker's scope is the whole
    site. A worker at /static/sw.js can only control /static/ and the app
    would not be installable."""
    response = send_from_directory(
        os.path.join(current_app.root_path, 'static'), 'sw.js'
    )
    response.headers['Content-Type'] = 'application/javascript'
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response


@main.route('/settings/reset-member-password', methods=['POST'])
@login_required
def reset_member_password():
    """Admin sets a new password for a family member.

    This replaces the old self-service forgot-password flow, which printed a
    working reset link on screen to anyone who typed an email address.
    """
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Only the admin can do this.'}), 403

    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get('user_id'))
        new_password = (data.get('new_password') or '').strip()
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Invalid request.'}), 400

    if len(new_password) < 8:
        return jsonify({'success': False,
                        'message': 'Password must be at least 8 characters.'}), 400

    user = db.session.get(User, user_id)
    if not user:
        return jsonify({'success': False, 'message': 'That profile no longer exists.'}), 404

    user.password_hash = generate_password_hash(new_password, method='pbkdf2:sha256')
    user.reset_token = None
    user.reset_token_expiry = None
    db.session.commit()
    return jsonify({'success': True,
                    'message': f'Password updated for {user.name}.'})


@main.route('/settings/simple-mode', methods=['POST'])
@login_required
def toggle_simple_mode():
    current_user.simple_mode = not current_user.simple_mode
    db.session.commit()
    return jsonify({'success': True, 'simple_mode': current_user.simple_mode})


@main.route('/quick-entry')
@login_required
def quick_entry():
    from routes.life import FuelLog, HomeTask, GasLog
    today = date.today()
    vehicles = __import__('models', fromlist=['Vehicle']).Vehicle.query.filter_by(user_id=current_user.id).all()
    return render_template('quick_entry.html',
        today=today,
        categories=EXPENSE_CATEGORIES,
        payment_methods=PAYMENT_METHODS,
        vehicles=vehicles
    )
