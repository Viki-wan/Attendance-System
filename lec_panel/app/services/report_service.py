"""
Report Service - business logic for attendance reports.

Every method returns a dict whose keys match what the report templates and the
PDF/Excel generators read. Status values are compared case-insensitively
('Present' / 'present' are the same thing).
"""

from datetime import datetime, date, timedelta
from collections import defaultdict

import pandas as pd
from sqlalchemy import func

from app.models import (
    ClassSession, Attendance, Student, Class, Instructor
)
from app import db


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _to_date(value):
    """Accept date / datetime / 'YYYY-MM-DD' / None and return a date (or None)."""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


def _norm(status):
    return (status or '').strip().lower()


def _is_held(session):
    """A session counts towards attendance only if it was not cancelled and is not in the future."""
    if _norm(session.status) in ('cancelled', 'canceled'):
        return False
    d = _to_date(session.date)
    return d is None or d <= date.today()


def _rate(present, late, total):
    return round((present + late) / total * 100, 2) if total else 0.0


class ReportService:
    """Service for generating attendance reports and analytics"""

    def __init__(self):
        self.date_format = '%Y-%m-%d'
        self.time_format = '%H:%M'
        self.datetime_format = '%Y-%m-%d %H:%M:%S'

    # ---------------------------------------------------------------- utils

    def _fmt_date(self, d):
        d = _to_date(d)
        return d.strftime(self.date_format) if d else None

    def _fmt_time(self, t):
        return t.strftime(self.time_format) if t else None

    def _fmt_ts(self, ts):
        return ts.strftime(self.datetime_format) if ts else None

    @staticmethod
    def _course_name(class_):
        course = getattr(class_, 'course', None)
        return getattr(course, 'course_name', None) or class_.course_code

    @staticmethod
    def _person_name(obj):
        full = f"{getattr(obj, 'fname', '') or ''} {getattr(obj, 'lname', '') or ''}".strip()
        return full or getattr(obj, 'name', None) or getattr(obj, 'instructor_name', None) or 'Unknown'

    def _session_stats(self, session, fallback_total):
        """present / late / absent / total / rate for one session, from its attendance records."""
        records = list(session.attendance_records)
        present = sum(1 for a in records if _norm(a.status) == 'present')
        late = sum(1 for a in records if _norm(a.status) == 'late')
        total = getattr(session, 'total_students', None) or fallback_total or 0
        absent = max(total - present - late, 0)
        return {
            'present': present, 'late': late, 'absent': absent,
            'total': total, 'rate': _rate(present, late, total),
        }

    # ===================================================== Session reports

    def generate_session_summary(self, session_id, instructor_id):
        session = ClassSession.query.get(session_id)
        if not session or not session.can_be_accessed_by(instructor_id):
            return None

        class_ = session.class_
        records = {a.student_id: a for a in Attendance.query.filter_by(session_id=session_id).all()}

        students_data = []
        for student in sorted(class_.students, key=lambda s: (s.lname or '', s.fname or '')):
            rec = records.get(student.student_id)
            status = rec.status.capitalize() if rec and rec.status else 'Absent'
            students_data.append({
                'student_id': student.student_id,
                'name': self._person_name(student),
                'email': student.email,
                'status': status,
                'timestamp': self._fmt_ts(rec.timestamp) if rec else None,
                'method': rec.method if rec else None,
                'confidence': getattr(rec, 'confidence_score', None) if rec else None,
                'notes': getattr(rec, 'notes', None) if rec else None,
            })

        count = lambda s: sum(1 for x in students_data if _norm(x['status']) == s)
        total = len(students_data)
        present, late, excused = count('present'), count('late'), count('excused')
        absent = count('absent')

        return {
            'session_info': {
                'session_id': session.session_id,
                'class_id': session.class_id,
                'class_name': class_.class_name,
                'course_code': class_.course_code,
                'course_name': self._course_name(class_),
                'date': self._fmt_date(session.date),
                'start_time': self._fmt_time(session.start_time),
                'end_time': self._fmt_time(session.end_time),
                'status': session.status,
                'notes': getattr(session, 'session_notes', None),
            },
            'statistics': {
                'total_expected': total,
                'present': present,
                'late': late,
                'absent': absent,
                'excused': excused,
                'attendance_rate': _rate(present, late, total),
                'face_recognition_marked': sum(
                    1 for x in students_data
                    if x['method'] == 'face_recognition' and _norm(x['status']) in ('present', 'late')),
                'manually_marked': sum(
                    1 for x in students_data
                    if x['method'] == 'manual' and _norm(x['status']) in ('present', 'late')),
            },
            'students': students_data,
            'generated_at': datetime.now().strftime(self.datetime_format),
        }

    # ======================================================== Class reports

    def generate_class_summary(self, class_id, instructor_id, start_date=None, end_date=None):
        class_ = Class.query.get(class_id)
        if not class_ or not class_.is_assigned_to(instructor_id):
            return None

        start_d, end_d = _to_date(start_date), _to_date(end_date)
        query = ClassSession.query.filter_by(class_id=class_id)
        if start_d:
            query = query.filter(ClassSession.date >= start_d)
        if end_d:
            query = query.filter(ClassSession.date <= end_d)

        sessions = [s for s in query.order_by(ClassSession.date.desc()).all() if _is_held(s)]
        enrolled = list(class_.students)

        session_summaries, rates = [], []
        total_present = total_late = total_absent = 0
        for s in sessions:
            st = self._session_stats(s, len(enrolled))
            total_present += st['present']
            total_late += st['late']
            total_absent += st['absent']
            rates.append(st['rate'])
            session_summaries.append({
                'session_id': s.session_id,
                'date': self._fmt_date(s.date),
                'start_time': self._fmt_time(s.start_time),
                'end_time': self._fmt_time(s.end_time),
                'status': s.status,
                'attendance_count': st['present'] + st['late'],
                'total_students': st['total'],
                'attendance_rate': st['rate'],
            })

        students_summary = self._calculate_student_attendance_summary(enrolled, sessions)
        avg_rate = round(sum(rates) / len(rates), 2) if rates else 0

        return {
            'class_info': {
                'class_id': class_.class_id,
                'class_name': class_.class_name,
                'course_code': class_.course_code,
                'course_name': self._course_name(class_),
                'year': class_.year,
                'semester': class_.semester,
                'total_students': len(enrolled),
            },
            'period': {
                'start_date': self._fmt_date(start_d),
                'end_date': self._fmt_date(end_d),
                'total_sessions': len(sessions),
                'completed_sessions': sum(1 for s in sessions if _norm(s.status) == 'completed'),
            },
            'statistics': {
                'total_students': len(enrolled),
                'total_sessions': len(sessions),
                'total_present': total_present,
                'total_late': total_late,
                'total_absent': total_absent,
                'average_attendance': avg_rate,
                'students_at_risk': sum(1 for s in students_summary if s['attendance_rate'] < 75),
            },
            'sessions': session_summaries,
            'students': students_summary,
            'generated_at': datetime.now().strftime(self.datetime_format),
        }

    # ====================================================== Student reports

    def generate_student_report(self, student_id, class_id, instructor_id):
        class_ = Class.query.get(class_id)
        if not class_ or not class_.is_assigned_to(instructor_id):
            return None

        student = Student.query.get(student_id)
        # The student must actually be enrolled in this class
        if not student or student.student_id not in {s.student_id for s in class_.students}:
            return None

        sessions = [s for s in ClassSession.query.filter_by(class_id=class_id)
                    .order_by(ClassSession.date.desc(), ClassSession.start_time.desc()).all()
                    if _is_held(s)]
        session_ids = [s.session_id for s in sessions]

        records = {}
        if session_ids:
            for a in Attendance.query.filter(
                    Attendance.student_id == student_id,
                    Attendance.session_id.in_(session_ids)).all():
                records[a.session_id] = a

        history = []
        for s in sessions:
            rec = records.get(s.session_id)
            history.append({
                'session_id': s.session_id,
                'date': self._fmt_date(s.date),
                'start_time': self._fmt_time(s.start_time),
                'end_time': self._fmt_time(s.end_time),
                'status': rec.status.capitalize() if rec and rec.status else 'Absent',
                'timestamp': self._fmt_ts(rec.timestamp) if rec else None,
                'method': rec.method if rec else None,
                'notes': getattr(rec, 'notes', None) if rec else None,
            })

        count = lambda st: sum(1 for h in history if _norm(h['status']) == st)
        present, late, excused, absent = count('present'), count('late'), count('excused'), count('absent')

        # NOTE: semester is campus-wide now, so Student no longer has current_semester.
        # Every optional student attribute is read defensively.
        return {
            'student_info': {
                'student_id': student.student_id,
                'name': self._person_name(student),
                'email': getattr(student, 'email', None),
                'phone': getattr(student, 'phone', None),
                'course': getattr(student, 'course', None),
                'year': getattr(student, 'year_of_study', None),
                'semester': class_.semester,
            },
            'class_info': {
                'class_id': class_.class_id,
                'class_name': class_.class_name,
                'course_code': class_.course_code,
                'course_name': self._course_name(class_),
            },
            'statistics': {
                'total_sessions': len(history),
                'present': present,
                'late': late,
                'absent': absent,
                'excused': excused,
                'attendance_rate': _rate(present, late, len(history)),
            },
            'attendance_history': history,
            'generated_at': datetime.now().strftime(self.datetime_format),
        }

    # ========================================================= Trend report

    def generate_trend_analysis(self, class_id, instructor_id, days=30):
        class_ = Class.query.get(class_id)
        if not class_ or not class_.is_assigned_to(instructor_id):
            return None

        end_date = date.today()
        start_date = end_date - timedelta(days=days)
        enrolled_count = len(class_.students)

        sessions = [s for s in ClassSession.query.filter(
            ClassSession.class_id == class_id,
            ClassSession.date >= start_date,
            ClassSession.date <= end_date,
        ).order_by(ClassSession.date, ClassSession.start_time).all() if _is_held(s)]

        data = []
        for s in sessions:
            st = self._session_stats(s, enrolled_count)
            start, end = self._fmt_time(s.start_time), self._fmt_time(s.end_time)
            data.append({
                'date': self._fmt_date(s.date),
                'session_id': s.session_id,
                'session_name': f"{start} - {end}" if start and end else (start or f"Session {s.session_id}"),
                'total_students': st['total'],
                'present': st['present'],
                'late': st['late'],
                'absent': st['absent'],
                'attendance_rate': st['rate'],
                'moving_average': None,
            })

        for i in range(2, len(data)):
            data[i]['moving_average'] = round(
                sum(d['attendance_rate'] for d in data[i - 2:i + 1]) / 3, 2)

        rates = [d['attendance_rate'] for d in data]
        average = round(sum(rates) / len(rates), 2) if rates else 0
        direction = 'stable'
        if len(rates) >= 2:
            recent = rates[-5:]
            recent_avg = sum(recent) / len(recent)
            if recent_avg > average + 5:
                direction = 'increasing'
            elif recent_avg < average - 5:
                direction = 'decreasing'

        return {
            'class_info': {
                'class_id': class_.class_id,
                'class_name': class_.class_name,
                'course_code': class_.course_code,
                'course_name': self._course_name(class_),
            },
            'period': {
                'start_date': self._fmt_date(start_date),
                'end_date': self._fmt_date(end_date),
                'days': days,
            },
            'trend': {
                'direction': direction,
                'average': average,
                'highest': max(rates) if rates else 0,
                'lowest': min(rates) if rates else 0,
                'data': data,
            },
            'generated_at': datetime.now().strftime(self.datetime_format),
        }

    # ========================================================== Alert report

    def generate_low_attendance_alert(self, instructor_id, threshold=75):
        instructor = Instructor.query.get(instructor_id)
        if not instructor:
            return None

        # Instructor has no `.classes` attribute; the assigned classes come from this method.
        classes = [c for c in instructor.get_assigned_classes()
                   if getattr(c, 'is_active', True) is not False]

        at_risk, checked_rates, classes_affected = [], [], set()

        for class_ in classes:
            sessions = [s for s in ClassSession.query.filter_by(class_id=class_.class_id).all()
                        if _is_held(s)]
            total_sessions = len(sessions)
            if total_sessions == 0:
                continue

            attended = {}
            rows = db.session.query(
                Attendance.student_id,
                func.count(func.distinct(Attendance.session_id))
            ).filter(
                Attendance.session_id.in_([s.session_id for s in sessions]),
                func.lower(Attendance.status).in_(('present', 'late')),
            ).group_by(Attendance.student_id).all()
            for sid, n in rows:
                attended[sid] = n

            for student in class_.students:
                n = attended.get(student.student_id, 0)
                rate = round(n / total_sessions * 100, 2)
                checked_rates.append(rate)
                if rate < threshold:
                    classes_affected.add(class_.class_id)
                    at_risk.append({
                        'student_id': student.student_id,
                        'name': self._person_name(student),
                        'email': student.email,
                        'class_id': class_.class_id,
                        'class_name': class_.class_name,
                        'course_code': class_.course_code,
                        'total_sessions': total_sessions,
                        'attended': n,
                        'attendance_rate': rate,
                        'sessions_missed': total_sessions - n,
                    })

        at_risk.sort(key=lambda x: x['attendance_rate'])

        return {
            'alert_info': {
                'threshold': threshold,
                'total_at_risk': len(at_risk),
                'instructor_id': instructor_id,
                'instructor_name': self._person_name(instructor),
            },
            'statistics': {
                'total_at_risk': len(at_risk),
                'classes_affected': len(classes_affected),
                'average_attendance': round(sum(checked_rates) / len(checked_rates), 2) if checked_rates else 0,
                'students_checked': len(checked_rates),
            },
            'students': at_risk,
            'generated_at': datetime.now().strftime(self.datetime_format),
        }

    # ============================================================== Helpers

    def _calculate_student_attendance_summary(self, students, sessions):
        """Per-student present/late/absent over the given (held) sessions, lowest rate first."""
        total_sessions = len(sessions)
        by_student = defaultdict(list)
        for s in sessions:
            for a in s.attendance_records:
                by_student[a.student_id].append(_norm(a.status))

        summary = []
        for student in students:
            statuses = by_student.get(student.student_id, [])
            present = statuses.count('present')
            late = statuses.count('late')
            summary.append({
                'student_id': student.student_id,
                'name': self._person_name(student),
                'email': student.email,
                'present': present,
                'late': late,
                'absent': max(total_sessions - present - late - statuses.count('excused'), 0),
                'attendance_rate': _rate(present, late, total_sessions),
            })

        summary.sort(key=lambda x: x['attendance_rate'])
        return summary

    def export_to_dataframe(self, data, report_type):
        if report_type in ('session_summary', 'class_summary', 'low_attendance'):
            return pd.DataFrame(data['students'])
        if report_type == 'student_report':
            return pd.DataFrame(data['attendance_history'])
        if report_type == 'trend_analysis':
            return pd.DataFrame(data['trend']['data'])
        return pd.DataFrame()