"""
Session Service - Business Logic for Session Management
Handles session queries, start/end eligibility, attendance, dismissals and lifecycle management.
Campus sessions are created by the admin (timetable_admin_service); lecturers never create them.
"""

from datetime import datetime, timedelta, time as dt_time
from typing import List, Dict, Optional, Tuple
from sqlalchemy import func, text
from sqlalchemy.orm import joinedload, selectinload
from flask import current_app
import os
from app import db
from app.models.session import ClassSession
from app.models.class_model import Class
from app.models.student import Student
from app.models.attendance import Attendance
from app.models.user import Instructor
from app.models.settings import Settings
from app.models.session_dismissal import SessionDismissal
from app.models.course import StudentCourse
from app.services.notification_service import NotificationService
from app.utils.academic_calendar import (
    get_current_semester as campus_semester,
    is_in_semester as campus_is_in_semester,
)


class SessionService:
    """Manages all session-related operations"""
    
    def __init__(self):
        self.notification_service = NotificationService()
    
    @staticmethod
    def get_current_semester():
        """
        Current campus semester, from the academic calendar the admin maintains
        (app/utils/academic_calendar.py). Kept as a string for existing callers.

        Returns:
            str: Current semester ('1' or '2')
        """
        return str(campus_semester())

    @staticmethod
    def is_in_semester(date: Optional[datetime] = None) -> bool:
        """Check if a date is inside a semester window (not a break or the holiday)"""
        return campus_is_in_semester(date)

    def update_missed_sessions(self) -> int:
        """
        Housekeeping run whenever a lecturer opens a session list.

        1. A 'scheduled' session whose scheduled END has passed was never held:
           it becomes 'missed'.
        2. An 'ongoing' session left running more than
           ``ongoing_auto_close_minutes`` (default 60) past its scheduled end
           is closed as 'completed' with a "[AUTO]" note: absentees are filled
           in and the count is recomputed, but nobody reviewed it.

        A problem here must never break the page that called it.

        Returns:
            Number of sessions marked as missed
        """
        current_time = datetime.now()
        today = current_time.date()
        missed_count = 0
        closed_count = 0

        try:
            candidates = ClassSession.query.filter(
                ClassSession.status == 'scheduled',
                ClassSession.date <= today
            ).all()

            for session in candidates:
                if current_time > self._session_end(session):
                    session.status = 'missed'
                    session.session_notes = (session.session_notes or '') + \
                        f"\n[AUTO] Session marked as missed on {current_time.strftime('%Y-%m-%d %H:%M')}"
                    missed_count += 1

                    log_user_id = self._log_user_for(session)
                    if log_user_id:
                        self._log_activity(
                            log_user_id,
                            'session_auto_missed',
                            f'Session {session.session_id} automatically marked as missed'
                        )

            grace = self._get_setting('ongoing_auto_close_minutes', 60)
            stale = ClassSession.query.filter(
                ClassSession.status == 'ongoing',
                ClassSession.date <= today
            ).all()

            for session in stale:
                if current_time > self._session_end(session) + timedelta(minutes=grace):
                    stamp = current_time.strftime('%Y-%m-%d %H:%M')
                    self._finalize_session(
                        session,
                        f"[AUTO] Left ongoing past its scheduled end; closed on {stamp}. Not reviewed by the lecturer."
                    )
                    closed_count += 1

                    log_user_id = self._log_user_for(session)
                    if log_user_id:
                        self._log_activity(
                            log_user_id,
                            'session_auto_closed',
                            f'Session {session.session_id} left ongoing and closed automatically. '
                            f'Attendance: {session.attendance_count}/{session.total_students}'
                        )

            if missed_count or closed_count:
                db.session.commit()
                current_app.logger.info(
                    f"Marked {missed_count} sessions as missed, auto-closed {closed_count} stale ongoing sessions"
                )
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error updating missed/stale sessions: {str(e)}")
            return 0

        # Notifications after the commit, so a notification problem changes nothing
        # (the 'missed' notification itself is repaired separately).
        return missed_count

    
    # ==================== SESSION RETRIEVAL ====================
    
    def get_instructor_sessions(
        self,
        instructor_id: str,
        filters: Optional[Dict] = None,
        page: int = 1,
        per_page: int = 20
    ) -> Tuple[List[ClassSession], int]:
        """
        Get all sessions for an instructor with filtering and pagination
        FIXED: Uses proper SQL join instead of problematic ORM join
        """
        # Auto-update missed sessions before retrieval
        self.update_missed_sessions()
        
        # Get current semester
        current_semester = SessionService.get_current_semester()
        
        # Build base query using TEXT SQL for the join part
        from sqlalchemy import text
        
        # First get session IDs that match the instructor
        session_ids_query = text("""
            SELECT DISTINCT s.session_id
            FROM class_sessions s
            JOIN classes c ON s.class_id = c.class_id
            JOIN class_instructors ci ON c.class_id = ci.class_id
            WHERE ci.instructor_id = :instructor_id
            AND c.semester = :semester
        """)
        
        params = {
            'instructor_id': instructor_id,
            'semester': current_semester
        }
        
        # Get matching session IDs
        result = db.session.execute(session_ids_query, params).fetchall()
        session_ids = [r[0] for r in result]
        
        if not session_ids:
            return [], 0
        
        # Now build ORM query with those IDs
        query = ClassSession.query.filter(
            ClassSession.session_id.in_(session_ids)
        ).options(
            joinedload(ClassSession.class_).joinedload(Class.course)
        )
        
        # Apply filters
        if filters:
            if filters.get('date_from'):
                query = query.filter(ClassSession.date >= filters['date_from'])
            
            if filters.get('date_to'):
                query = query.filter(ClassSession.date <= filters['date_to'])
            
            if filters.get('status'):
                query = query.filter(ClassSession.status == filters['status'])
            
            if filters.get('class_id'):
                query = query.filter(ClassSession.class_id == filters['class_id'])
        
        # Get total count before pagination
        total_count = query.count()
        
        # Apply pagination and ordering
        sessions = query.order_by(
            ClassSession.date.desc(),
            ClassSession.start_time.desc()
        ).paginate(page=page, per_page=per_page, error_out=False)
        
        items = self.attach_session_counts(sessions.items)
        return items, total_count 

    def get_todays_sessions_direct(self, instructor_id: str) -> List[ClassSession]:
        """
        Get today's sessions - DIRECT SQL VERSION
        More reliable than using the filtered get_instructor_sessions
        """
        from sqlalchemy import text
        
        # Auto-update missed sessions first
        self.update_missed_sessions()
        
        today = datetime.now().date().isoformat()
        
        # Direct SQL query - gets ALL sessions for today regardless of semester
        # This is intentional - if a session exists for today, show it
        result = db.session.execute(
            text("""
                SELECT s.session_id
                FROM class_sessions s
                JOIN classes c ON s.class_id = c.class_id
                JOIN class_instructors ci ON c.class_id = ci.class_id
                WHERE ci.instructor_id = :instructor_id
                AND s.date = :today
                ORDER BY s.start_time
            """),
            {'instructor_id': instructor_id, 'today': today}
        ).fetchall()
        
        # Get full ORM objects
        session_ids = [r[0] for r in result]
        
        if not session_ids:
            return []
        
        sessions = ClassSession.query.filter(
            ClassSession.session_id.in_(session_ids)
        ).options(
            joinedload(ClassSession.class_).joinedload(Class.course),
            joinedload(ClassSession.instructor)
        ).order_by(
            ClassSession.start_time
        ).all()
        
        return self.attach_session_counts(sessions)
    

    def get_instructor_classes_for_current_semester(self, instructor_id: str) -> List[Dict]:
        """
        Get instructor's classes filtered by current semester
        
        Returns:
            List of class dictionaries with class_id, class_name, course_name
        """
        current_semester = SessionService.get_current_semester()

        
        classes = db.session.execute(
            text("""
                SELECT DISTINCT c.class_id, c.class_name, co.course_name, c.semester
                FROM classes c
                JOIN class_instructors ci ON c.class_id = ci.class_id
                JOIN courses co ON c.course_code = co.course_code
                WHERE ci.instructor_id = :instructor_id
                AND c.is_active = 1
                AND c.semester = :semester
                ORDER BY c.class_name
            """),
            {'instructor_id': instructor_id, 'semester': current_semester}
        ).fetchall()
        
        return [
            {
                'class_id': row[0],
                'class_name': row[1],
                'course_name': row[2],
                'semester': row[3]
            }
            for row in classes
        ]
    
    def get_session_by_id(self, session_id: int) -> Optional[ClassSession]:
        """Get session with all related data"""
        return ClassSession.query.options(
            joinedload(ClassSession.class_).joinedload(Class.course),
            joinedload(ClassSession.instructor)
        ).get(session_id)
    
    def get_upcoming_sessions(
        self,
        instructor_id: str,
        days_ahead: int = 7
    ) -> List[ClassSession]:
        """Get instructor's upcoming sessions with auto-update"""
        # Update missed sessions first
        self.update_missed_sessions()
        
        today = datetime.now().date()
        end_date = today + timedelta(days=days_ahead)
        
        # Don't filter by status - get all upcoming sessions
        sessions, _ = self.get_instructor_sessions(
            instructor_id,
            filters={
                'date_from': today.isoformat(),
                'date_to': end_date.isoformat()
                # Remove the status filter to show all sessions
            },
            per_page=100
        )
        
        return sessions
        
    def get_todays_sessions(self, instructor_id: str) -> List[ClassSession]:
        """Get today's sessions for instructor - USES DIRECT QUERY"""
        # Use the direct method instead of the filtered one
        # This is more reliable and doesn't have the ORM join issues
        return self.get_todays_sessions_direct(instructor_id)    
    # ==================== SESSION ELIGIBILITY ====================
    
    def can_start_session(
        self,
        session_id: int,
        current_time: Optional[datetime] = None
    ) -> Tuple[bool, str]:
        """
        Check if session can be started now.

        A session can be started only when it is 'scheduled', its date is
        today, and the time is inside the start window: from
        ``session_start_window_minutes`` (default 15) before its start until
        its scheduled end.

        Returns:
            Tuple of (can_start, reason)
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return False, "Session not found"

        if session.status == 'ongoing':
            return False, "Session is already ongoing"

        if session.status == 'missed':
            return False, "This session was missed and can no longer be started"

        if session.status != 'scheduled':
            return False, f"Session is already {session.status}"

        return self._start_window_check(session, current_time)

    def _start_window_check(
        self,
        session: ClassSession,
        current_time: Optional[datetime] = None
    ) -> Tuple[bool, str]:
        """The date and time part of the start rule (status is checked by the caller)"""
        now = current_time or datetime.now()
        start_dt = self._session_start(session)
        end_dt = self._session_end(session)

        if start_dt.date() < now.date():
            return False, f"This session was scheduled for {start_dt.strftime('%Y-%m-%d')} and can no longer be started"

        if start_dt.date() > now.date():
            return False, f"This session is scheduled for {start_dt.strftime('%Y-%m-%d')}. It can only be started on the day"

        lead = self._get_setting('session_start_window_minutes', 15)
        earliest = start_dt - timedelta(minutes=lead)

        if now < earliest:
            minutes_until = int((earliest - now).total_seconds() // 60) + 1
            return False, f"Too early. Session can be started in {minutes_until} minutes"

        if now > end_dt:
            return False, "The scheduled time of this session has ended, so it can no longer be started"

        return True, "Session can be started"
    
    def get_session_eligibility_status(self, session_id: int) -> Dict:
        """Get detailed eligibility status for UI"""
        can_start, reason = self.can_start_session(session_id)
        session = self.get_session_by_id(session_id)
        
        return {
            'can_start': can_start,
            'reason': reason,
            'status': session.status if session else 'not_found',
            'is_past': self._is_session_past(session) if session else True
        }
    
    # ==================== SESSION LIFECYCLE ====================
    
    def start_session(
        self,
        session_id: int,
        instructor_id: str
    ) -> Tuple[bool, str]:
        """
        Start a session (begin attendance capture)
        
        Returns:
            Tuple of (success, message)
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return False, "Session not found"
        
        # Verify ownership
        if not self._instructor_owns_session(instructor_id, session_id):
            return False, "You don't have permission to start this session"
        
        # Check eligibility
        can_start, reason = self.can_start_session(session_id)
        if not can_start:
            return False, reason
        
        # Update status
        session.status = 'ongoing'
        
        # Initialize attendance records for all expected students
        self._initialize_attendance_records(session_id)
        self._fill_total_students(session)
        
        try:
            # Logged before the commit so the entry is saved with the change
            self._log_activity(
                instructor_id,
                'session_started',
                f'Started session {session_id} for class {session.class_id}'
            )
            db.session.commit()
            
            # A notification problem must not turn a started session into a failure
            self._notify('notify_session_started', session_id)
            
            return True, "Session started successfully"
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error starting session: {str(e)}")
            return False, "Failed to start session"
    
    def end_session(
        self,
        session_id: int,
        instructor_id: str,
        notes: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        End a session and finalize attendance.

        One transaction: absentees are filled in, the late threshold is applied
        to automatically recognised students, attendance_count is recomputed
        (Present + Late; Excused is not counted) and the activity is logged.

        Returns:
            Tuple of (success, message)
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return False, "Session not found"

        # Verify ownership
        if not self._instructor_owns_session(instructor_id, session_id):
            return False, "You don't have permission to end this session"

        if session.status != 'ongoing':
            return False, "Session is not ongoing"

        try:
            notes = (notes or '').strip()
            self._finalize_session(session, f"End notes: {notes}" if notes else None)

            # Logged before the commit so the entry is saved with the change
            self._log_activity(
                instructor_id,
                'session_ended',
                f'Ended session {session_id}. Attendance: {session.attendance_count}/{session.total_students}'
            )
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error ending session: {str(e)}")
            return False, "Failed to end session"

        # The session is already ended: an alert problem must not report a failure
        try:
            self._check_low_attendance_alert(session_id)
        except Exception as e:
            current_app.logger.error(f"Low attendance alert failed for session {session_id}: {str(e)}")

        return True, "Session ended successfully"

    def dismiss_session(
        self,
        session_id: int,
        instructor_id: str,
        reason: str,
        notes: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Dismiss a scheduled session the lecturer cannot hold.

        Lecturers do not reschedule: the admin owns the timetable and the
        sessions, and only the admin side can check for clashes. A make-up
        time is agreed outside the system. So this only records the
        dismissal and sets the status; it never creates or moves a session.

        Only a session that is still 'scheduled' can be dismissed. Once it
        has started it is ended, not dismissed.

        Returns:
            Tuple of (success, message)
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return False, "Session not found"

        # Verify ownership
        if not self._instructor_owns_session(instructor_id, session_id):
            return False, "You don't have permission to dismiss this session"

        if session.status != 'scheduled':
            return False, f"Only scheduled sessions can be dismissed (this one is {session.status})"

        reason = (reason or '').strip()
        if not reason:
            return False, "A reason is required"

        dismissal = SessionDismissal(
            session_id=session_id,
            instructor_id=instructor_id,
            reason=reason,
            notes=(notes or '').strip() or None,
            status='dismissed'
        )
        session.status = 'dismissed'

        try:
            db.session.add(dismissal)
            # Logged before the commit so the entry is saved with the dismissal
            self._log_activity(
                instructor_id,
                'session_dismissed',
                f'Dismissed session {session_id}. Reason: {reason}'
            )
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error dismissing session: {str(e)}")
            return False, "Failed to dismiss session"

        self._notify('notify_session_dismissed', session_id, reason)
        return True, "Session dismissed successfully"
    
    
    # ==================== STUDENT MANAGEMENT ====================
    
    def get_expected_students(self, session_id: int) -> List[Dict]:
        """
        Students expected at a session.

        The roster is the class's students (same course and year of study,
        ``Class.students``). Anyone who already has an attendance row for this
        session but is no longer in that roster is still listed, flagged
        ``in_class=False``, so counts and the list always agree.
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return []

        class_ = session.class_
        roster = class_.students if class_ else []
        records = {
            a.student_id: a
            for a in Attendance.query.filter_by(session_id=session_id).all()
        }
        roster_ids = {s.student_id for s in roster}

        rows = [self._expected_row(s, records.get(s.student_id), True) for s in roster]
        for student_id, record in records.items():
            if student_id in roster_ids:
                continue
            student = Student.query.get(student_id)
            if student:
                rows.append(self._expected_row(student, record, False))

        rows.sort(key=lambda r: ((r['name'] or '').lower(), r['student_id']))
        return rows

    @staticmethod
    def _expected_row(student, attendance, in_class: bool) -> Dict:
        """One expected-student entry (plain dict, used by the lecturer pages)"""
        if student.image_path:
            filename = os.path.basename(student.image_path)
        else:
            # Handle both formats: S18-45808-22 -> S18_45808_22.jpg
            filename = f"{student.student_id.replace('-', '_')}.jpg"
        return {
            'student_id': student.student_id,
            'name': f"{student.fname} {student.lname}",
            'email': student.email,
            'image_path': f'/student_images/{filename}',
            'has_encoding': student.face_encoding is not None,
            'attendance_status': attendance.status if attendance else 'Absent',
            'attendance_time': attendance.timestamp if attendance else None,
            'confidence_score': attendance.confidence_score if attendance else None,
            'method': attendance.method if attendance else None,
            'notes': attendance.notes if attendance else None,
            'has_record': attendance is not None,
            'in_class': in_class,
        }

    def calculate_session_statistics(self, session_id: int) -> Dict:
        """Calculate comprehensive session statistics"""
        session = self.get_session_by_id(session_id)
        if not session:
            return {}
        
        expected_students = self.get_expected_students(session_id)
        total_expected = len(expected_students)
        
        # Count by status
        present = sum(1 for s in expected_students if s['attendance_status'] == 'Present')
        late = sum(1 for s in expected_students if s['attendance_status'] == 'Late')
        absent = sum(1 for s in expected_students if s['attendance_status'] == 'Absent')
        excused = sum(1 for s in expected_students if s['attendance_status'] == 'Excused')
        
        # Calculate percentages
        attendance_rate = (present + late) / total_expected * 100 if total_expected > 0 else 0
        
        # Students without face encodings
        no_encoding = sum(1 for s in expected_students if not s['has_encoding'])
        
        return {
            'total_expected': total_expected,
            'present': present,
            'late': late,
            'absent': absent,
            'excused': excused,
            'attendance_rate': round(attendance_rate, 2),
            'students_without_encoding': no_encoding,
            'session_status': session.status,
            'start_time': str(session.start_time) if session.start_time is not None else None,
            'end_time': str(session.end_time) if session.end_time is not None else None
        }
    
    # ==================== CORRECTIONS (lecturer) ====================

    def correction_window_status(self, session: ClassSession, now: Optional[datetime] = None) -> Dict:
        """
        Can a lecturer correct this session's attendance right now?

        Only completed sessions can be corrected. The window is the setting
        ``lecturer_correction_window_hours`` counted from the session's
        scheduled end (0 = lecturers cannot correct). Administrators are never
        limited; this check is for lecturers only.
        """
        from app.services.settings_admin_service import get_correction_window_hours

        hours = get_correction_window_hours()
        now = now or datetime.now()
        result = {'allowed': False, 'reason': '', 'window_hours': hours, 'closes_at': None}

        if session.status != 'completed':
            result['reason'] = 'Only completed sessions can be corrected.'
            return result

        if not hours or hours <= 0:
            result['reason'] = ('Lecturer corrections are switched off. '
                                'Ask an administrator to correct this session.')
            return result

        closes_at = self._to_datetime(session.date, session.end_time) + timedelta(hours=hours)
        result['closes_at'] = closes_at
        if now > closes_at:
            result['reason'] = (f"The correction window closed on {closes_at.strftime('%d %b %Y, %H:%M')}. "
                                "Ask an administrator to correct this session.")
            return result

        result['allowed'] = True
        return result

    def correct_attendance(
        self,
        session_id: int,
        instructor_id: str,
        changes: Dict[str, str],
        reason: str
    ) -> Tuple[bool, str, int]:
        """
        Apply a lecturer's corrections to a completed session.

        ``changes`` maps student_id -> new status. All or nothing: the rows,
        the recomputed attendance_count and the activity log are one
        transaction. Students whose status does not change are skipped.

        Returns:
            Tuple of (success, message, number of records changed)
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return False, "Session not found", 0

        if not self._instructor_owns_session(instructor_id, session_id):
            return False, "You don't have permission to correct this session", 0

        window = self.correction_window_status(session)
        if not window['allowed']:
            return False, window['reason'], 0

        reason = (reason or '').strip()
        if not reason:
            return False, "A reason is required for corrections.", 0
        if len(reason) > 500:
            return False, "The reason is too long (500 characters at most).", 0

        expected = {row['student_id'] for row in self.get_expected_students(session_id)}
        for student_id, status in changes.items():
            if status not in Attendance.VALID_STATUSES:
                return False, f"Invalid status for {student_id}.", 0
            if student_id not in expected:
                return False, f"{student_id} is not in this class.", 0

        now = datetime.now()
        changed = 0
        try:
            for student_id, new_status in changes.items():
                record = Attendance.query.filter_by(
                    session_id=session_id, student_id=student_id
                ).first()
                old_status = record.status if record else Attendance.STATUS_ABSENT
                if old_status == new_status:
                    continue

                if record is None:
                    record = Attendance(session_id=session_id, student_id=student_id)
                    db.session.add(record)

                record.status = new_status
                record.marked_by = instructor_id
                record.method = Attendance.METHOD_MANUAL
                record.timestamp = now
                entry = (f"[Corrected by {instructor_id} on {now.strftime('%Y-%m-%d %H:%M')}: "
                         f"{old_status} -> {new_status}. Reason: {reason}]")
                record.notes = f"{record.notes}\n{entry}" if record.notes else entry
                changed += 1

            if changed == 0:
                db.session.rollback()
                return False, "No changes to save.", 0

            db.session.flush()
            session.attendance_count = self._count_present_students(session_id)
            self._fill_total_students(session)
            self._log_activity(
                instructor_id,
                'attendance_corrected',
                f'Corrected {changed} attendance record(s) for session {session_id}. Reason: {reason}'
            )
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error correcting attendance: {str(e)}")
            return False, "Failed to save corrections", 0

        return True, f"Corrected {changed} attendance record(s).", changed

    @staticmethod
    def _to_datetime(date_value, time_value) -> datetime:
        """Combine a session's date and time (objects or 'YYYY-MM-DD' / 'HH:MM[:SS]' strings)"""
        if isinstance(date_value, str):
            date_value = datetime.strptime(date_value[:10], '%Y-%m-%d').date()
        if isinstance(time_value, str):
            time_value = datetime.strptime(time_value[:8], '%H:%M:%S' if len(time_value) >= 8 else '%H:%M').time()
        return datetime.combine(date_value, time_value)

    # ==================== HELPER METHODS ====================
    
    def _instructor_owns_class(self, instructor_id: str, class_id: str) -> bool:
        """Check if instructor is assigned to class"""
        result = db.session.execute(
            text("""
                SELECT 1 FROM class_instructors 
                WHERE instructor_id = :instructor_id 
                AND class_id = :class_id
            """),
            {'instructor_id': instructor_id, 'class_id': class_id}
        ).first()
        return result is not None
    
    def _instructor_owns_session(self, instructor_id: str, session_id: int) -> bool:
        """Check if instructor owns session"""
        session = ClassSession.query.get(session_id)
        if not session:
            return False
        return self._instructor_owns_class(instructor_id, session.class_id)
    
    def _get_class_student_count(self, class_id: str) -> int:
        """Number of students in the class (same course and year of study)"""
        class_ = Class.query.get(class_id)
        return class_.student_count if class_ else 0

    def _get_class_instructor(self, class_id: str) -> Optional[Instructor]:
        """Get primary instructor for class"""
        result = db.session.execute(
            text("""
                SELECT instructor_id FROM class_instructors 
                WHERE class_id = :class_id 
                ORDER BY assigned_date ASC 
                LIMIT 1
            """),
            {'class_id': class_id}
        ).first()
        
        if result:
            return Instructor.query.get(result[0])
        return None
    
    def _initialize_attendance_records(self, session_id: int):
        """Create an Absent placeholder row for every student in the class roster"""
        session = self.get_session_by_id(session_id)
        if not session or not session.class_:
            return

        existing = {
            a.student_id
            for a in Attendance.query.filter_by(session_id=session_id).all()
        }
        for student in session.class_.students:
            if student.student_id not in existing:
                db.session.add(Attendance(
                    student_id=student.student_id,
                    session_id=session_id,
                    status=Attendance.STATUS_ABSENT,
                    method=Attendance.METHOD_FACE_RECOGNITION,
                    timestamp=datetime.now(),
                ))

        db.session.flush()

    def _fill_total_students(self, session: ClassSession):
        """Set total_students from the class roster only when it is still 0"""
        if not session.total_students:
            session.total_students = self._get_class_student_count(session.class_id)

    def _mark_absent_students(self, session_id: int):
        """
        Make sure every expected student has a row and that none is left in an
        unknown state: students without a row are marked Absent by the system,
        and a row with an unrecognised status becomes Absent.
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return

        records = {
            a.student_id: a
            for a in Attendance.query.filter_by(session_id=session_id).all()
        }
        for student in (session.class_.students if session.class_ else []):
            if student.student_id not in records:
                db.session.add(Attendance(
                    student_id=student.student_id,
                    session_id=session_id,
                    status=Attendance.STATUS_ABSENT,
                    method=Attendance.METHOD_FACE_RECOGNITION,
                    timestamp=datetime.now(),
                ))
        for record in records.values():
            if record.status not in Attendance.VALID_STATUSES:
                record.status = Attendance.STATUS_ABSENT

        db.session.flush()

    def _apply_late_threshold(self, session_id: int):
        """
        Mark automatically recognised students as Late when they were
        recognised after the threshold (setting auto_mark_late_threshold,
        default 10 minutes after the scheduled start).

        Only rows made by the recogniser (method face_recognition or api, with
        a confidence score) are considered. A status the lecturer set by hand
        is a decision and is never changed here.
        """
        session = self.get_session_by_id(session_id)
        if not session:
            return

        late_threshold = self._get_setting('auto_mark_late_threshold', 10)
        cutoff = self._to_datetime(session.date, session.start_time) + timedelta(minutes=late_threshold)

        for record in Attendance.query.filter_by(
            session_id=session_id, status=Attendance.STATUS_PRESENT
        ).all():
            if (record.method in (Attendance.METHOD_FACE_RECOGNITION, Attendance.METHOD_API)
                    and record.confidence_score is not None
                    and record.timestamp is not None
                    and record.timestamp > cutoff):
                record.status = Attendance.STATUS_LATE

        db.session.flush()

    def _count_present_students(self, session_id: int) -> int:
        """Count students marked as present or late"""
        count = db.session.execute(
            text("""
                SELECT COUNT(*) FROM attendance 
                WHERE session_id = :session_id 
                AND status IN ('Present', 'Late')
            """),
            {'session_id': session_id}
        ).scalar()
        return count or 0
    
    def _finalize_session(self, session: ClassSession, note: Optional[str] = None):
        """
        Close a session: absentees filled in, late threshold applied, status
        'completed', total_students filled if still 0, attendance_count =
        Present + Late. Does not log and does not commit (the caller does,
        in the same transaction).
        """
        session_id = session.session_id

        # Everyone expected gets a row; unmarked students are Absent
        self._mark_absent_students(session_id)

        # Students recognised after the threshold are Late
        self._apply_late_threshold(session_id)
        db.session.flush()

        session.status = 'completed'
        if note:
            session.session_notes = (session.session_notes or '') + f"\n{note}"
        self._fill_total_students(session)
        session.attendance_count = self._count_present_students(session_id)

    def _log_user_for(self, session: ClassSession) -> Optional[str]:
        """Who an automatic action is logged under: created_by, else the class's instructor, else nobody"""
        if session.created_by:
            return session.created_by
        class_instructor = self._get_class_instructor(session.class_id)
        return class_instructor.instructor_id if class_instructor else None

    def _session_start(self, session: ClassSession) -> datetime:
        return self._to_datetime(session.date, session.start_time)

    def _session_end(self, session: ClassSession) -> datetime:
        """Scheduled end; never earlier than the start (bad data)"""
        start = self._session_start(session)
        end = self._to_datetime(session.date, session.end_time)
        return end if end > start else start

    def attach_session_counts(self, sessions):
        """
        Give each session the numbers the lecturer pages should show, computed
        from the class roster (course + year of study, ``Class.students``)
        instead of the stored total_students / attendance_count columns, which
        are 0 on admin-generated sessions and wrong on old generated data.

        Adds plain attributes (nothing is written to the database):
          view_expected   students in the class roster
          view_present    Present + Late among roster students (live for
                          ongoing and completed sessions, else 0)
          view_startable  True if a 'scheduled' session can be started now
          view_start_hint why it cannot (or that it can)
          view_is_today   the session's date is today
        """
        if not sessions:
            return sessions

        now = datetime.now()
        roster_cache: Dict[str, set] = {}

        def roster_ids(session) -> set:
            if session.class_id not in roster_cache:
                class_ = session.class_
                roster_cache[session.class_id] = (
                    {s.student_id for s in class_.students} if class_ else set()
                )
            return roster_cache[session.class_id]

        live_ids = [s.session_id for s in sessions if s.status in ('ongoing', 'completed')]
        rows_by_session: Dict[int, list] = {}
        if live_ids:
            for a in Attendance.query.filter(Attendance.session_id.in_(live_ids)).all():
                rows_by_session.setdefault(a.session_id, []).append(a)

        for session in sessions:
            roster = roster_ids(session)
            session.view_expected = len(roster)
            session.view_present = sum(
                1 for a in rows_by_session.get(session.session_id, [])
                if a.student_id in roster and a.status in ('Present', 'Late')
            )
            session.view_is_today = self._session_start(session).date() == now.date()
            if session.status == 'scheduled':
                session.view_startable, session.view_start_hint = self._start_window_check(session, now)
            else:
                session.view_startable, session.view_start_hint = False, ''

        return sessions

    def _is_session_past(self, session: ClassSession) -> bool:
        """Check if session time has passed"""
        return datetime.now() > self._session_end(session)
    
    def _get_setting(self, key: str, default: any) -> any:
        """Get system setting value"""
        setting = Settings.query.filter_by(setting_key=key).first()
        if setting:
            try:
                return type(default)(setting.setting_value)
            except:
                return default
        return default
    
    def _notify(self, method_name: str, *args):
        """
        Send a notification without ever turning a committed action into a
        reported failure. A missing method or a notification error is logged
        and ignored.
        """
        try:
            method = getattr(self.notification_service, method_name, None)
            if method is None:
                current_app.logger.warning(
                    f"NotificationService has no '{method_name}'; notification skipped"
                )
                return
            method(*args)
        except Exception as e:
            current_app.logger.error(f"Notification '{method_name}' failed: {str(e)}")

    def _log_activity(self, user_id: str, activity_type: str, description: str):
        """Log activity to activity_log table"""
        from app.models.activity_log import ActivityLog
        
        log = ActivityLog(
            user_id=user_id,
            user_type='instructor',
            activity_type=activity_type,
            description=description
        )
        db.session.add(log)
        db.session.flush()
    
    def _check_low_attendance_alert(self, session_id: int):
        """Send alert if attendance is below the low-attendance threshold (Settings page)"""
        from app.services.settings_admin_service import get_low_threshold

        stats = self.calculate_session_statistics(session_id)
        if not stats:
            return

        if stats['attendance_rate'] < get_low_threshold():
            session = self.get_session_by_id(session_id)
            self.notification_service.notify_low_attendance(
                session_id,
                stats['attendance_rate'],
                session.created_by
            )