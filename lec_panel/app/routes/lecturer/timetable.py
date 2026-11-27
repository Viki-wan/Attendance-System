# app/routes/lecturer/timetable.py
"""
Lecturer timetable: VIEW ONLY.

The campus timetable belongs to the admin (/admin/timetable). A lecturer can
only look at the weekly timetable of the classes they are assigned to. There
are no create / edit / delete / generate routes here, and no POST routes at
all, so nothing in this module can change the timetable or create a session.

Reads go through TimetableAdminService.list_entries (plain SQL that matches
how the live data is stored) filtered to the logged-in lecturer's classes,
and week_layout for the calendar blocks.
"""

from datetime import date

from flask import Blueprint, render_template, request
from flask_login import login_required, current_user

from app.decorators.auth import active_account_required
from app.services.timetable_admin_service import TimetableAdminService
from app.utils.academic_calendar import get_current_semester

timetable_bp = Blueprint('timetable', __name__, url_prefix='/lecturer/timetable')


@timetable_bp.route('/')
@login_required
@active_account_required
def index():
    """Weekly timetable of the logged-in lecturer's own classes."""
    service = TimetableAdminService()

    campus_semester = int(get_current_semester())
    semester = request.args.get('semester', type=int)
    if semester not in (1, 2):
        semester = campus_semester

    today = date.today()

    # list_entries only returns entries of classes assigned to this lecturer
    # (class_instructors); the extra filters hide entries that can no longer
    # apply: inactive classes and slots whose end date has passed.
    entries = [
        e for e in service.list_entries(
            semester=semester,
            instructor_id=current_user.instructor_id,
            status='active',
        )
        if e['class_active'] and not (e['effective_to'] and e['effective_to'] < today)
    ]

    week = service.week_layout(entries, semester=semester)

    return render_template(
        'lecturer/timetable.html',
        week=week,
        entries=entries,
        class_count=len({e['class_id'] for e in entries}),
        semester=semester,
        campus_semester=campus_semester,
    )