"""
Session Management Routes for Lecturers
Handles all session CRUD operations, filtering, and lifecycle management
"""

from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash
from flask_login import login_required, current_user
from datetime import datetime, timedelta

from app.services.session_service import SessionService
from app.decorators.auth import active_account_required, owns_session
from app.utils.response import success_response, error_response
from app import db


sessions_bp = Blueprint('lecturer_sessions', __name__, url_prefix='/lecturer/sessions')
session_service = SessionService()


# ==================== SESSION LISTING & FILTERING ====================

@sessions_bp.route('/')
@login_required
@active_account_required
def list_sessions():
    """Display all sessions for the instructor with filters - semester aware"""
    # Get filter parameters
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    status = request.args.get('status', None)
    class_id = request.args.get('class_id', None)
    date_from = request.args.get('date_from', None)
    date_to = request.args.get('date_to', None)
    
    # Build filters
    filters = {}
    if status:
        filters['status'] = status
    if class_id:
        filters['class_id'] = class_id
    if date_from:
        filters['date_from'] = date_from
    if date_to:
        filters['date_to'] = date_to
    
    # Get sessions (now automatically filtered by current semester)
    sessions, total_count = session_service.get_instructor_sessions(
        instructor_id=current_user.instructor_id,
        filters=filters,
        page=page,
        per_page=per_page
    )
    
    # Get instructor's classes for current semester only
    instructor_classes = session_service.get_instructor_classes_for_current_semester(
        current_user.instructor_id
    )
    
    # Get current semester info
    current_semester = session_service.get_current_semester()
    is_in_semester = session_service.is_in_semester()
    
    # Calculate pagination
    total_pages = (total_count + per_page - 1) // per_page
    
    return render_template(
        'lecturer/sessions.html',
        sessions=sessions,
        instructor_classes=instructor_classes,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_count=total_count,
        current_semester=current_semester,
        is_in_semester=is_in_semester,
        filters={
            'status': status,
            'class_id': class_id,
            'date_from': date_from,
            'date_to': date_to
        }
    )


@sessions_bp.route('/upcoming')
@login_required
@active_account_required
def upcoming_sessions():
    """Get upcoming sessions for quick view"""
    days_ahead = request.args.get('days', 7, type=int)
    
    sessions = session_service.get_upcoming_sessions(
        instructor_id=current_user.instructor_id,
        days_ahead=days_ahead
    )
    
    # Group sessions by date
    from collections import defaultdict
    sessions_by_date = defaultdict(list)
    for session in sessions:
        # Handle both date objects and date strings
        if hasattr(session.date, 'isoformat'):
            date_str = session.date.isoformat()
        else:
            date_str = str(session.date)
        sessions_by_date[date_str].append(session)
    
    # Sort dates
    sorted_dates = sorted(sessions_by_date.keys())
    
    return render_template(
        'lecturer/upcoming_sessions.html',
        sessions=sessions,
        sessions_by_date=dict(sessions_by_date),
        sorted_dates=sorted_dates,
        days_ahead=days_ahead
    )
    
@sessions_bp.route('/today')
@login_required
@active_account_required
def todays_sessions():
    """Get today's sessions"""
    sessions = session_service.get_todays_sessions(current_user.instructor_id)
    
    # Add eligibility status to each session
    for session in sessions:
        session.eligibility = session_service.get_session_eligibility_status(
            session.session_id
        )
    
    # Calculate counts for summary cards
    scheduled_count = sum(1 for s in sessions if s.status == 'scheduled')
    ongoing_count = sum(1 for s in sessions if s.status == 'ongoing')
    completed_count = sum(1 for s in sessions if s.status == 'completed')
    
    # Get current date info
    today = datetime.now()
    current_date = today.strftime('%B %d, %Y')  # "November 10, 2025"
    current_day = today.strftime('%A')  # "Monday"
    
    return render_template(
        'lecturer/todays_session.html',
        sessions=sessions,
        scheduled_count=scheduled_count,
        ongoing_count=ongoing_count,
        completed_count=completed_count,
        ongoing_sessions=ongoing_count > 0,  # For auto-refresh script
        current_date=current_date,
        current_day=current_day
    )


# ==================== SESSION DETAILS ====================

@sessions_bp.route('/<int:session_id>')
@login_required
@active_account_required
@owns_session
def view_session(session_id):
    """View detailed session information"""
    session = session_service.get_session_by_id(session_id)
    if not session:
        flash('Session not found', 'error')
        return redirect(url_for('lecturer_sessions.list_sessions'))
    
    # Get statistics
    statistics = session_service.calculate_session_statistics(session_id)
    
    # Get expected students
    expected_students = session_service.get_expected_students(session_id)
    
    # Get dismissal info if dismissed
    dismissal = None
    if session.status == 'dismissed':
        from app.models.session_dismissal import SessionDismissal
        dismissal = SessionDismissal.query.filter_by(
            session_id=session_id
        ).order_by(SessionDismissal.dismissal_time.desc()).first()
    
    return render_template(
        'lecturer/session_detail.html',
        session=session,
        statistics=statistics,  # Changed from stats to statistics
        expected_students=expected_students,
        dismissal=dismissal,
        correction=session_service.correction_window_status(session)
    )


# ==================== SESSION LIFECYCLE ====================

@sessions_bp.route('/<int:session_id>/start', methods=['POST'])
@login_required
@active_account_required
@owns_session
def start_session(session_id):
    """Start a session (begin attendance capture)"""
    success, message = session_service.start_session(
        session_id=session_id,
        instructor_id=current_user.instructor_id
    )
    
    if success:
        flash(message, 'success')
        return redirect(url_for('lecturer_attendance.live_attendance', session_id=session_id))
    else:
        flash(message, 'error')
        return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))


@sessions_bp.route('/<int:session_id>/end', methods=['POST'])
@login_required
@active_account_required
@owns_session
def end_session(session_id):
    """End a session and finalize attendance"""
    notes = request.form.get('notes', '')
    
    success, message = session_service.end_session(
        session_id=session_id,
        instructor_id=current_user.instructor_id,
        notes=notes
    )
    
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        if success:
            return jsonify(success_response(message=message))
        else:
            return jsonify(error_response(message)), 400
    
    flash(message, 'success' if success else 'error')
    return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))


@sessions_bp.route('/<int:session_id>/dismiss', methods=['GET', 'POST'])
@login_required
@active_account_required
@owns_session
def dismiss_session(session_id):
    """
    Dismiss a scheduled session the lecturer cannot hold.

    Lecturers cannot reschedule from here. A make-up time is agreed outside
    the system with the class representative, and the admin owns the
    timetable. Only sessions that are still 'scheduled' can be dismissed.
    """
    session = session_service.get_session_by_id(session_id)
    if not session:
        flash('Session not found', 'error')
        return redirect(url_for('lecturer_sessions.list_sessions'))

    if session.status != 'scheduled':
        flash(f'Only scheduled sessions can be dismissed (this one is {session.status}).', 'error')
        return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))

    if request.method == 'GET':
        return render_template('lecturer/dismiss_session.html', session=session)

    # POST - Process dismissal
    reason = (request.form.get('reason') or '').strip()
    notes = (request.form.get('notes') or '').strip()

    if not reason:
        flash('Reason is required', 'error')
        return redirect(url_for('lecturer_sessions.dismiss_session', session_id=session_id))

    success, message = session_service.dismiss_session(
        session_id=session_id,
        instructor_id=current_user.instructor_id,
        reason=reason,
        notes=notes or None
    )

    flash(message, 'success' if success else 'error')
    return redirect(url_for('lecturer_sessions.list_sessions'))


# ==================== API ENDPOINTS ====================

@sessions_bp.route('/api/<int:session_id>/eligibility', methods=['GET'])
@login_required
@active_account_required
@owns_session
def check_eligibility(session_id):
    """Check if session can be started (AJAX endpoint)"""
    eligibility = session_service.get_session_eligibility_status(session_id)
    return jsonify(success_response(data=eligibility))


@sessions_bp.route('/api/<int:session_id>/stats', methods=['GET'])
@login_required
@active_account_required
@owns_session
def get_session_stats(session_id):
    """Get session statistics (AJAX endpoint)"""
    stats = session_service.calculate_session_statistics(session_id)
    return jsonify(success_response(data=stats))


@sessions_bp.route('/api/<int:session_id>/students', methods=['GET'])
@login_required
@active_account_required
@owns_session
def get_expected_students(session_id):
    """Get expected students list (AJAX endpoint)"""
    students = session_service.get_expected_students(session_id)
    return jsonify(success_response(data=students))


# ==================== ERROR HANDLERS ====================

@sessions_bp.errorhandler(403)
def forbidden(e):
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(error_response('Access denied')), 403
    flash('You do not have permission to access this session', 'error')
    return redirect(url_for('lecturer_sessions.list_sessions'))


@sessions_bp.errorhandler(404)
def not_found(e):
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(error_response('Session not found')), 404
    flash('Session not found', 'error')
    return redirect(url_for('lecturer_sessions.list_sessions'))