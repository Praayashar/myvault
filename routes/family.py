from flask import Blueprint, render_template, request, jsonify, abort
from flask_login import login_required, current_user
from models import (db, User, FamilyNotice, ImportantDate, Expense, Income,
                    Subscription, Investment, SavingsGoal, EMI, Insurance,
                    Vehicle, HealthRecord, PasswordVault, AccountDirectory,
                    DocumentVault, BudgetLimit)
from datetime import datetime, date, timedelta
from sqlalchemy import func

family = Blueprint('family', __name__)

@family.route('/family')
@login_required
def index():
    today = date.today()
    month_start = today.replace(day=1)
    all_users = User.query.all()

    # Build per-user summary
    summaries = []
    for u in all_users:
        monthly_exp = db.session.query(func.sum(Expense.amount)).filter(
            Expense.user_id == u.id, Expense.date >= month_start
        ).scalar() or 0
        monthly_inc = db.session.query(func.sum(Income.amount)).filter(
            Income.user_id == u.id, Income.date >= month_start
        ).scalar() or 0
        total_inv = db.session.query(func.sum(Investment.principal)).filter(
            Investment.user_id == u.id, Investment.is_active == True
        ).scalar() or 0
        summaries.append({
            'user': u,
            'monthly_exp': monthly_exp,
            'monthly_inc': monthly_inc,
            'balance': monthly_inc - monthly_exp,
            'net_worth': total_inv
        })

    # Combined family totals
    total_exp = sum(s['monthly_exp'] for s in summaries)
    total_inc = sum(s['monthly_inc'] for s in summaries)
    total_nw = sum(s['net_worth'] for s in summaries)

    # Upcoming renewals for whole family
    family_subs = Subscription.query.filter(
        Subscription.renewal_date >= today,
        Subscription.renewal_date <= today + timedelta(days=7),
        Subscription.is_active == True
    ).order_by(Subscription.renewal_date).all()

    # Notices
    notices = FamilyNotice.query.order_by(FamilyNotice.is_pinned.desc(), FamilyNotice.created_at.desc()).limit(10).all()

    # Upcoming important dates (all users, next 30 days)
    upcoming_dates = ImportantDate.query.filter(
        ImportantDate.date >= today,
        ImportantDate.date <= today + timedelta(days=30)
    ).order_by(ImportantDate.date).all()

    return render_template('family.html',
        summaries=summaries,
        total_exp=total_exp,
        total_inc=total_inc,
        total_nw=total_nw,
        family_subs=family_subs,
        notices=notices,
        upcoming_dates=upcoming_dates,
        today=today
    )


# ===========================================================================
# One member's whole picture.
#
# Attribution rule, decided with Jay on 27 Dec 2026:
#   * Investments carry a person's name, so they follow the name when it
#     matches a family member. An FD typed by Naresh Ashar but titled
#     JAY ASHAR belongs to Jay.
#   * Nothing else has a person on it, so those follow the login that
#     entered them.
#
# Everything is visible to every family member, at Jay's explicit request:
# "we all can operate so there is no privacy between us". Business expenses
# are the one exception, they are Raw to Ready's books and stay admin only.
# ===========================================================================

def _name_matches(value, user):
    """Loose match on a person's name, ignoring case and spacing."""
    if not value or not user or not user.name:
        return False
    norm = lambda x: ''.join(str(x).lower().split())
    return norm(value) == norm(user.name)


def investments_for(user, all_users):
    """Investments titled with this person's name, plus their own untitled ones.

    An investment whose name matches a DIFFERENT family member is excluded,
    so the same FD never shows up on two people's pages.
    """
    other_names = [u.name for u in all_users if u.id != user.id and u.name]
    mine = []
    for inv in Investment.query.all():
        if _name_matches(inv.name, user):
            mine.append(inv)
        elif inv.user_id == user.id and not any(
                _name_matches(inv.name, u) for u in all_users if u.id != user.id):
            mine.append(inv)
    mine.sort(key=lambda i: (not i.is_active, i.maturity_date or date.max))
    return mine


@family.route('/family/member/<int:user_id>')
@login_required
def member(user_id):
    person = db.session.get(User, user_id)
    if not person:
        abort(404)

    today = date.today()
    month_start = today.replace(day=1)
    all_users = User.query.all()
    uid = person.id

    def own(model, order=None):
        q = model.query.filter_by(user_id=uid)
        return q.order_by(order).all() if order is not None else q.all()

    expenses = Expense.query.filter_by(user_id=uid)\
        .order_by(Expense.date.desc()).limit(50).all()
    incomes = Income.query.filter_by(user_id=uid)\
        .order_by(Income.date.desc()).limit(50).all()

    month_exp = db.session.query(func.sum(Expense.amount)).filter(
        Expense.user_id == uid, Expense.date >= month_start).scalar() or 0
    month_inc = db.session.query(func.sum(Income.amount)).filter(
        Income.user_id == uid, Income.date >= month_start).scalar() or 0

    investments = investments_for(person, all_users)
    net_worth = sum(i.principal or 0 for i in investments if i.is_active)

    emis = own(EMI, EMI.due_date)
    monthly_emi = sum(e.emi_amount or 0 for e in emis
                      if (e.paid_installments or 0) < (e.total_installments or 0))

    return render_template(
        'family_member.html',
        person=person,
        is_me=(person.id == current_user.id),
        today=today,
        month_exp=month_exp, month_inc=month_inc,
        month_balance=month_inc - month_exp,
        net_worth=net_worth,
        monthly_emi=monthly_emi,
        expenses=expenses,
        incomes=incomes,
        budgets=own(BudgetLimit),
        subscriptions=own(Subscription, Subscription.renewal_date),
        emis=emis,
        policies=own(Insurance, Insurance.premium_due_date),
        investments=investments,
        goals=own(SavingsGoal),
        vehicles=own(Vehicle),
        health=own(HealthRecord, HealthRecord.date.desc()),
        passwords=own(PasswordVault, PasswordVault.app_name),
        accounts=own(AccountDirectory),
        documents=own(DocumentVault, DocumentVault.expiry_date),
        dates=own(ImportantDate, ImportantDate.date),
    )


# ===== NOTICES =====
@family.route('/family/notice/add', methods=['POST'])
@login_required
def add_notice():
    data = request.get_json()
    try:
        notice = FamilyNotice(
            user_id=current_user.id,
            message=data['message'],
            is_pinned=data.get('is_pinned', False)
        )
        db.session.add(notice)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@family.route('/family/notice/pin/<int:id>', methods=['POST'])
@login_required
def pin_notice(id):
    notice = FamilyNotice.query.get_or_404(id)
    notice.is_pinned = not notice.is_pinned
    db.session.commit()
    return jsonify({'success': True, 'is_pinned': notice.is_pinned})

@family.route('/family/notice/delete/<int:id>', methods=['POST'])
@login_required
def delete_notice(id):
    notice = FamilyNotice.query.get_or_404(id)
    db.session.delete(notice)
    db.session.commit()
    return jsonify({'success': True})

# ===== IMPORTANT DATES =====
@family.route('/family/dates/add', methods=['POST'])
@login_required
def add_date():
    data = request.get_json()
    try:
        d = ImportantDate(
            user_id=current_user.id,
            title=data['title'],
            date=datetime.strptime(data['date'], '%Y-%m-%d').date(),
            type=data.get('type', 'Birthday'),
            reminder_days=int(data.get('reminder_days', 3)),
            notes=data.get('notes', '')
        )
        db.session.add(d)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@family.route('/family/dates/delete/<int:id>', methods=['POST'])
@login_required
def delete_date(id):
    d = ImportantDate.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    db.session.delete(d)
    db.session.commit()
    return jsonify({'success': True})
