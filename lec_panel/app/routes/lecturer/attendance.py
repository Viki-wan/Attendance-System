"""
Attendance Control Routes for Lecturers
Handles live attendance capture, manual marking, and corrections
"""

from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash, make_response, current_app
from flask_login import login_required, current_user
from datetime import datetime

from app import db
from app.models.attendance import Attendance
from app.models.student import Student
from app.models.class_model import Class
from app.services.session_service import SessionService
from app.decorators.auth import active_account_required, owns_session
from app.utils.response import success_response, error_response
from app.tasks.face_processing import preload_class_faces_task

from config.config import Config

attendance_bp = Blueprint('lecturer_attendance', __name__, url_prefix='/lecturer/attendance')
session_service = SessionService()


# ==================== LIVE ATTENDANCE ====================

@attendance_bp.route('/<int:session_id>/live')
@login_required
@active_account_required
@owns_session
def live_attendance(session_id):
    """Live attendance capture interface"""
    session = session_service.get_session_by_id(session_id)
    if not session:
        flash('Session not found', 'error')
        return redirect(url_for('lecturer_sessions.list_sessions'))
    
    if session.status != 'ongoing':
        flash('Session is not ongoing', 'error')
        return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))
    
    # Get expected students
    expected_students = session_service.get_expected_students(session_id)
    
    # Get statistics
    stats = session_service.calculate_session_statistics(session_id)
    
    if Config.ENABLE_CELERY:
        try:
            from app.tasks.face_processing import preload_class_faces_task
            preload_class_faces_task.delay(session.class_id)
        except Exception as e:
            # Log error but don't break the page
            print(f"Warning: Could not queue face preloading task: {e}")
            print("Face encodings will be loaded on-demand instead")
    
    return render_template(
        'lecturer/live_attendance.html',
        session=session,
        expected_students=expected_students,
        stats=stats
    )


@attendance_bp.route('/<int:session_id>/start-capture', methods=['POST'])
@login_required
@active_account_required
@owns_session
def start_capture(session_id):
    """Start face recognition capture"""
    session = session_service.get_session_by_id(session_id)
    if not session:
        return jsonify(error_response('Session not found')), 404
    
    if session.status != 'ongoing':
        return jsonify(error_response('Session is not ongoing')), 400
    
    # Register session for camera service
    from app.services.camera_service import CameraService
    camera_service = CameraService()
    
    success = camera_service.register_session(
        session_id=session_id,
        user_id=current_user.instructor_id
    )
    
    if success:
        return jsonify(success_response(
            message='Face recognition started',
            data={'session_id': session_id}
        ))
    else:
        return jsonify(error_response('Failed to start capture')), 500


@attendance_bp.route('/<int:session_id>/stop-capture', methods=['POST'])
@login_required
@active_account_required
@owns_session
def stop_capture(session_id):
    """Stop face recognition capture"""
    from app.services.camera_service import CameraService
    camera_service = CameraService()
    
    camera_service.unregister_session(session_id)
    
    return jsonify(success_response(message='Face recognition stopped'))

# ==================== SHARED HELPERS ====================

def _live_session_or_error(session_id):
    """
    Live marking is only allowed while the session is ongoing. A finished
    session is changed from the Correct Attendance page, which enforces the
    correction window and the required reason.
    Returns (session, None) or (None, (json response, status code)).
    """
    session = session_service.get_session_by_id(session_id)
    if not session:
        return None, (jsonify(error_response('Session not found')), 404)
    if session.status != 'ongoing':
        return None, (jsonify(error_response(
            'Attendance can only be marked while the session is ongoing. '
            'Use Correct Attendance for a finished session.'
        )), 400)
    return session, None


def _set_status(session_id, student_id, status, notes=''):
    """
    Create or update one student's row from a lecturer's manual mark.
    Always method 'manual' and marked_by = the lecturer. Returns the old status.
    """
    attendance = Attendance.query.filter_by(
        session_id=session_id,
        student_id=student_id
    ).first()
    old_status = attendance.status if attendance else None

    if not attendance:
        attendance = Attendance(session_id=session_id, student_id=student_id)
        db.session.add(attendance)

    attendance.status = status
    attendance.marked_by = current_user.instructor_id
    attendance.method = Attendance.METHOD_MANUAL
    attendance.timestamp = datetime.now()

    if notes:
        attendance.notes = f'{attendance.notes}\n{notes}' if attendance.notes else notes

    return old_status


def _not_in_class(session_id, student_ids):
    """Student ids that are neither in the class roster nor already on this session's sheet"""
    expected = {row['student_id'] for row in session_service.get_expected_students(session_id)}
    return [sid for sid in student_ids if sid not in expected]


# ==================== SESSION MANAGEMENT ====================

@attendance_bp.route('/<int:session_id>/end', methods=['POST'])
@login_required
@active_account_required
@owns_session
def end_session(session_id):
    """
    End an attendance session and finalize attendance records.

    This is the route the live attendance page posts to. It hands over to
    SessionService.end_session, which fills in absentees, applies the late
    threshold, recomputes attendance_count and logs the activity in one
    transaction.
    """
    session = session_service.get_session_by_id(session_id)
    if not session:
        flash('Session not found', 'error')
        return redirect(url_for('lecturer_sessions.list_sessions'))

    if session.status == 'completed':
        flash('Session already completed', 'info')
        return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))

    notes = (request.form.get('notes') or '').strip()

    success, message = session_service.end_session(
        session_id=session_id,
        instructor_id=current_user.instructor_id,
        notes=notes or None
    )

    if not success:
        flash(message, 'error')
        return redirect(url_for('lecturer_attendance.live_attendance', session_id=session_id))

    # Stop camera service if active
    try:
        from app.services.camera_service import CameraService
        CameraService().unregister_session(session_id)
    except Exception as e:
        current_app.logger.warning(f'Could not unregister camera service: {e}')

    flash('Session ended. Attendance has been finalised.', 'success')
    return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))


@attendance_bp.route('/<int:session_id>/sync', methods=['GET'])
@login_required
@active_account_required
@owns_session
def sync_data(session_id):
    """Sync and return current session statistics"""
    try:
        stats = session_service.calculate_session_statistics(session_id)
        return jsonify(success_response(data=stats))
    except Exception as e:
        return jsonify(error_response(str(e))), 500


@attendance_bp.route('/<int:session_id>/mark-unmarked-absent', methods=['POST'])
@login_required
@active_account_required
@owns_session
def mark_unmarked_absent(session_id):
    """Give every student without a row an explicit Absent row"""
    session, error = _live_session_or_error(session_id)
    if error:
        return error

    try:
        count = 0
        for student in session_service.get_expected_students(session_id):
            if not student['has_record']:
                _set_status(session_id, student['student_id'], Attendance.STATUS_ABSENT)
                count += 1

        session_service._log_activity(
            current_user.instructor_id,
            'attendance_manual_mark',
            f'Marked {count} unmarked students as Absent for session {session_id}'
        )
        db.session.commit()

        stats = session_service.calculate_session_statistics(session_id)

        return jsonify(success_response(
            message=f'{count} students marked as absent',
            data={'count': count, 'stats': stats}
        ))

    except Exception as e:
        db.session.rollback()
        return jsonify(error_response(str(e))), 500


@attendance_bp.route('/<int:session_id>/export')
@login_required
@active_account_required
@owns_session
def export_attendance(session_id):
    """Export attendance data (supports multiple formats)"""
    format_type = request.args.get('format', 'csv').lower()
    
    if format_type == 'csv':
        return export_csv(session_id)
    else:
        flash('Invalid export format', 'error')
        return redirect(url_for('lecturer_attendance.live_attendance', session_id=session_id))

@attendance_bp.route('/mark/<int:session_id>', methods=['POST'])
@login_required
@active_account_required
@owns_session
def mark_attendance(session_id):
    """Mark attendance (alias for manual_mark for backward compatibility)"""
    session, error = _live_session_or_error(session_id)
    if error:
        return error

    data = request.get_json(silent=True) or {}
    
    student_id = data.get('student_id')
    status = data.get('status')
    notes = data.get('notes', '')
    
    if not student_id or not status:
        return jsonify(error_response('Missing required fields')), 400
    
    if status not in Attendance.VALID_STATUSES:
        return jsonify(error_response('Invalid status')), 400
    
    # Get student name for response
    student = Student.query.get(student_id)
    if not student:
        return jsonify(error_response('Student not found')), 404

    if _not_in_class(session_id, [student_id]):
        return jsonify(error_response('Student is not in this class')), 400
    
    try:
        _set_status(session_id, student_id, status, notes)
        session_service._log_activity(
            current_user.instructor_id,
            'attendance_manual_mark',
            f'Manually marked {student_id} as {status} for session {session_id}'
        )
        db.session.commit()
        
        # Update statistics
        stats = session_service.calculate_session_statistics(session_id)
        
        return jsonify(success_response(
            message=f'{student.fname} {student.lname} marked as {status}',
            data={
                'success': True,
                'student_id': student_id,
                'student_name': f'{student.fname} {student.lname}',
                'status': status,
                'method': Attendance.METHOD_MANUAL,
                'stats': stats
            }
        ))
    except Exception as e:
        db.session.rollback()
        return jsonify(error_response(f'Failed to mark attendance: {str(e)}')), 500


# ==================== MANUAL ATTENDANCE MARKING ====================

@attendance_bp.route('/<int:session_id>/manual-mark', methods=['POST'])
@login_required
@active_account_required
@owns_session
def manual_mark(session_id):
    """Manually mark attendance for a student"""
    session, error = _live_session_or_error(session_id)
    if error:
        return error

    data = request.get_json(silent=True) or {}
    
    student_id = data.get('student_id')
    status = data.get('status')  # 'Present', 'Absent', 'Late', 'Excused'
    notes = data.get('notes', '')
    
    if not student_id or not status:
        return jsonify(error_response('Missing required fields')), 400
    
    if status not in Attendance.VALID_STATUSES:
        return jsonify(error_response('Invalid status')), 400

    if _not_in_class(session_id, [student_id]):
        return jsonify(error_response('Student is not in this class')), 400
    
    try:
        old_status = _set_status(session_id, student_id, status, notes)
        session_service._log_activity(
            current_user.instructor_id,
            'attendance_manual_mark',
            f'Manually marked {student_id} as {status} for session {session_id}'
        )
        db.session.commit()
        
        # Update session statistics
        stats = session_service.calculate_session_statistics(session_id)
        
        return jsonify(success_response(
            message=f'Student marked as {status}',
            data={
                'student_id': student_id,
                'status': status,
                'old_status': old_status,
                'stats': stats
            }
        ))
    except Exception as e:
        db.session.rollback()
        return jsonify(error_response(f'Failed to mark attendance: {str(e)}')), 500


def _bulk_set(session_id, student_ids, status, notes=''):
    """Mark several students in one transaction and return the JSON response"""
    unknown = _not_in_class(session_id, student_ids)
    if unknown:
        return jsonify(error_response(f'Not in this class: {", ".join(unknown[:5])}')), 400

    try:
        for student_id in student_ids:
            _set_status(session_id, student_id, status, notes)

        session_service._log_activity(
            current_user.instructor_id,
            'attendance_bulk_mark',
            f'Bulk marked {len(student_ids)} students as {status} for session {session_id}'
        )
        db.session.commit()

        stats = session_service.calculate_session_statistics(session_id)

        return jsonify(success_response(
            message=f'Successfully marked {len(student_ids)} students as {status}',
            data={'updated_count': len(student_ids), 'count': len(student_ids), 'stats': stats}
        ))
    except Exception as e:
        db.session.rollback()
        return jsonify(error_response(f'Failed to bulk mark: {str(e)}')), 500


@attendance_bp.route('/<int:session_id>/bulk-mark', methods=['POST'])
@login_required
@active_account_required
@owns_session
def bulk_mark(session_id):
    """Bulk mark multiple students"""
    session, error = _live_session_or_error(session_id)
    if error:
        return error

    data = request.get_json(silent=True) or {}
    
    student_ids = data.get('student_ids', [])
    status = data.get('status')
    notes = data.get('notes', '')
    
    if not student_ids or not status:
        return jsonify(error_response('Missing required fields')), 400
    
    if status not in Attendance.VALID_STATUSES:
        return jsonify(error_response('Invalid status')), 400

    return _bulk_set(session_id, list(dict.fromkeys(student_ids)), status, notes)


# ==================== ATTENDANCE CORRECTIONS ====================

@attendance_bp.route('/<int:session_id>/correct', methods=['GET', 'POST'])
@login_required
@active_account_required
@owns_session
def correct_attendance(session_id):
    """
    Correct attendance of a finished session.

    Lecturers may do this only inside the correction window (Settings:
    lecturer_correction_window_hours, counted from the scheduled end; 0 = not
    allowed), with a required reason. The service enforces both again on save.
    """
    session = session_service.get_session_by_id(session_id)
    if not session:
        flash('Session not found', 'error')
        return redirect(url_for('lecturer_sessions.list_sessions'))
    
    if request.method == 'GET':
        expected_students = session_service.get_expected_students(session_id)
        stats = session_service.calculate_session_statistics(session_id)
        
        return render_template(
            'lecturer/correct_attendance.html',
            session=session,
            expected_students=expected_students,
            stats=stats,
            correction=session_service.correction_window_status(session)
        )
    
    # POST - fields are named "status:<student_id>"; the service skips unchanged rows
    changes = {
        key[len('status:'):]: value
        for key, value in request.form.items()
        if key.startswith('status:')
    }
    reason = request.form.get('reason', '')

    success, message, _count = session_service.correct_attendance(
        session_id=session_id,
        instructor_id=current_user.instructor_id,
        changes=changes,
        reason=reason
    )

    flash(message, 'success' if success else 'error')
    if success:
        return redirect(url_for('lecturer_sessions.view_session', session_id=session_id))
    return redirect(url_for('lecturer_attendance.correct_attendance', session_id=session_id))


@attendance_bp.route('/<int:session_id>/add-note', methods=['POST'])
@login_required
@active_account_required
@owns_session
def add_note(session_id):
    """Add note to attendance record"""
    data = request.get_json()
    
    student_id = data.get('student_id')
    note = data.get('note')
    
    if not student_id or not note:
        return jsonify(error_response('Missing required fields')), 400
    
    attendance = Attendance.query.filter_by(
        session_id=session_id,
        student_id=student_id
    ).first()
    
    if not attendance:
        return jsonify(error_response('Attendance record not found')), 404
    
    # Append note
    if attendance.notes:
        attendance.notes += f'\n{note}'
    else:
        attendance.notes = note
    
    try:
        db.session.commit()
        return jsonify(success_response(
            message='Note added successfully',
            data={'notes': attendance.notes}
        ))
    except Exception as e:
        db.session.rollback()
        return jsonify(error_response(f'Failed to add note: {str(e)}')), 500


# ==================== ATTENDANCE STATISTICS ====================

@attendance_bp.route('/<int:session_id>/stats')
@login_required
@active_account_required
@owns_session
def get_stats(session_id):
    """Get real-time attendance statistics"""
    stats = session_service.calculate_session_statistics(session_id)
    return jsonify(success_response(data=stats))


@attendance_bp.route('/<int:session_id>/students-status')
@login_required
@active_account_required
@owns_session
def get_students_status(session_id):
    """Get current status of all expected students"""
    expected_students = session_service.get_expected_students(session_id)
    
    return jsonify(success_response(data={
        'students': expected_students,
        'total': len(expected_students),
        'timestamp': datetime.now().isoformat()
    }))


@attendance_bp.route('/<int:session_id>/absent-students')
@login_required
@active_account_required
@owns_session
def get_absent_students(session_id):
    """Get list of absent students"""
    expected_students = session_service.get_expected_students(session_id)
    absent = [s for s in expected_students if s['attendance_status'] == 'Absent']
    
    return jsonify(success_response(data={
        'absent_students': absent,
        'count': len(absent)
    }))


@attendance_bp.route('/<int:session_id>/present-students')
@login_required
@active_account_required
@owns_session
def get_present_students(session_id):
    """Get list of present/late students"""
    expected_students = session_service.get_expected_students(session_id)
    present = [s for s in expected_students if s['attendance_status'] in ['Present', 'Late']]
    
    return jsonify(success_response(data={
        'present_students': present,
        'count': len(present)
    }))


# ==================== STUDENT INFORMATION ====================

def _lecturer_can_see_student(student):
    """
    A lecturer may look up a student only if the student is in one of the
    lecturer's classes (same course and year of study, active) or already has
    a row on a session of one of the lecturer's classes (for example a student
    who has since moved on).
    """
    instructor_id = current_user.instructor_id

    if student.is_active:
        for class_ in Class.get_by_instructor(instructor_id):
            if class_.course_code == student.course and class_.year == student.year_of_study:
                return True

    on_a_sheet = db.session.execute(
        db.text("""
            SELECT 1 FROM attendance a
            JOIN class_sessions cs ON cs.session_id = a.session_id
            WHERE a.student_id = :student_id
              AND cs.class_id IN (SELECT class_id FROM class_instructors
                                  WHERE instructor_id = :instructor_id)
            LIMIT 1
        """),
        {'student_id': student.student_id, 'instructor_id': instructor_id}
    ).first()
    return on_a_sheet is not None


@attendance_bp.route('/student/<string:student_id>/info')
@login_required
@active_account_required
def get_student_info(student_id):
    """
    Student details for a lecturer, limited to students of the lecturer's own
    classes. Anyone else gets the same "not found" as an unknown id, and the
    attendance figures only count sessions of the lecturer's own classes.
    """
    student = Student.query.get(student_id)
    if not student or not _lecturer_can_see_student(student):
        return jsonify(error_response('Student not found')), 404
    
    # Attendance history, in this lecturer's classes only
    attendance_stats = db.session.execute(
        db.text("""
            SELECT COUNT(*) AS total_sessions,
                   SUM(CASE WHEN a.status IN ('Present', 'Late') THEN 1 ELSE 0 END) AS attended,
                   SUM(CASE WHEN a.status = 'Present' THEN 1 ELSE 0 END) AS on_time,
                   SUM(CASE WHEN a.status = 'Late' THEN 1 ELSE 0 END) AS late
            FROM attendance a
            JOIN class_sessions cs ON cs.session_id = a.session_id
            WHERE a.student_id = :student_id
              AND cs.class_id IN (SELECT class_id FROM class_instructors
                                  WHERE instructor_id = :instructor_id)
        """),
        {'student_id': student_id, 'instructor_id': current_user.instructor_id}
    ).first()
    
    return jsonify(success_response(data={
        'student_id': student.student_id,
        'name': f'{student.fname} {student.lname}',
        'email': student.email,
        'phone': student.phone,
        'course': student.course,
        'year_of_study': student.year_of_study,
        'image_path': student.image_path,
        'has_face_encoding': student.face_encoding is not None,
        'stats': {
            'total_sessions': attendance_stats.total_sessions or 0,
            'attended': attendance_stats.attended or 0,
            'on_time': attendance_stats.on_time or 0,
            'late': attendance_stats.late or 0,
            'attendance_rate': round(
                (attendance_stats.attended / attendance_stats.total_sessions * 100) 
                if attendance_stats.total_sessions else 0, 
                2
            )
        }
    }))


@attendance_bp.route('/<int:session_id>/mark-all-present', methods=['POST'])
@login_required
@active_account_required
@owns_session
def mark_all_present(session_id):
    """Quick action: Mark all students as present"""
    session, error = _live_session_or_error(session_id)
    if error:
        return error

    student_ids = [s['student_id'] for s in session_service.get_expected_students(session_id)]
    if not student_ids:
        return jsonify(error_response('No students to mark')), 400

    return _bulk_set(session_id, student_ids, Attendance.STATUS_PRESENT)


@attendance_bp.route('/<int:session_id>/mark-all-absent', methods=['POST'])
@login_required
@active_account_required
@owns_session
def mark_all_absent(session_id):
    """Quick action: Mark all students as absent"""
    session, error = _live_session_or_error(session_id)
    if error:
        return error

    db.session.execute(
        db.text("""
            UPDATE attendance 
            SET status = 'Absent', 
                method = 'manual',
                marked_by = :instructor_id,
                timestamp = :now
            WHERE session_id = :session_id
        """),
        {
            'session_id': session_id,
            'instructor_id': current_user.instructor_id,
            # local time; SQLite's CURRENT_TIMESTAMP would store UTC
            'now': datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
        }
    )
    
    try:
        db.session.commit()
        
        # Update statistics
        stats = session_service.calculate_session_statistics(session_id)
        
        return jsonify(success_response(
            message='All students marked as absent',
            data={'stats': stats}
        ))
    except Exception as e:
        db.session.rollback()
        return jsonify(error_response(f'Failed to mark all absent: {str(e)}')), 500


# ==================== EXPORT ====================

@attendance_bp.route('/<int:session_id>/export-csv')
@login_required
@active_account_required
@owns_session
def export_csv(session_id):
    """Export session attendance as CSV"""
    import csv
    from io import StringIO
    from flask import make_response
    
    session = session_service.get_session_by_id(session_id)
    if not session:
        flash('Session not found', 'error')
        return redirect(url_for('lecturer_sessions.list_sessions'))
    
    expected_students = session_service.get_expected_students(session_id)
    
    # Generate CSV
    si = StringIO()
    writer = csv.writer(si)
    
    # Header
    writer.writerow([
        'Student ID', 'Name', 'Email', 'Status', 
        'Time Marked', 'Method', 'Confidence Score', 'Notes'
    ])
    
    # Data rows
    for student in expected_students:
        writer.writerow([
            student['student_id'],
            student['name'],
            student['email'],
            student['attendance_status'],
            student['attendance_time'] or 'N/A',
            {'face_recognition': 'Face Recognition', 'manual': 'Manual', 'api': 'API'}.get(student['method'], '-'),
            student['confidence_score'] or 'N/A',
            student['notes'] or ''
        ])
    
    # Create response
    output = make_response(si.getvalue())
    output.headers['Content-Disposition'] = f'attachment; filename=session_{session_id}_attendance.csv'
    output.headers['Content-type'] = 'text/csv'
    
    return output