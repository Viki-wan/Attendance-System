"""
Dashboard Service

Which sessions are a lecturer's: the sessions of the classes assigned to them
in class_instructors (the same rule as the Sessions tab). It is NOT
ClassSession.created_by: that is NULL on every admin-generated session.

What the numbers mean (same as the Sessions tab, see
SessionService.attach_session_counts):
  expected = students in the class roster (Class.students: course + year)
  present  = roster students marked Present or Late (Excused stays in the
             denominator and is not counted as attended)
Nothing here reads the stored total_students / attendance_count columns:
they are 0 on admin-generated sessions and wrong on old generated data.
Statistics only look at sessions up to today (future sessions are not
"pending work" for the percentages).
"""

from datetime import datetime, date, timedelta, time
from types import SimpleNamespace
from sqlalchemy import text
from app.models import Class, Notification
from app import db
import logging
import time as time_module
from concurrent.futures import ThreadPoolExecutor
from functools import wraps

logger = logging.getLogger(__name__)

ATTENDED = ('Present', 'Late')

# The one place that says "my sessions". :instructor_id must be bound.
_MY_SESSIONS = (
    "cs.class_id IN (SELECT class_id FROM class_instructors "
    "WHERE instructor_id = :instructor_id)"
)


def timed_operation(operation_name):
    """Decorator to time operations"""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            start = time_module.time()
            result = func(*args, **kwargs)
            elapsed = time_module.time() - start
            logger.debug(f"{operation_name} took {elapsed:.3f}s")
            return result
        return wrapper
    return decorator


class DashboardService:
    """Service for dashboard data aggregation and statistics"""

    def __init__(self):
        self.cache = None
        try:
            from flask import current_app
            self.cache = current_app.extensions.get('cache')
        except Exception as e:
            logger.warning(f"Cache not available: {e}")

    # ==================== SERIALIZERS ====================

    @staticmethod
    def _serialize_time(time_obj):
        """Convert time object to string format HH:MM"""
        if time_obj is None:
            return None
        if isinstance(time_obj, str):
            return time_obj[:5]
        if isinstance(time_obj, (datetime, time)):
            return time_obj.strftime('%H:%M')
        return str(time_obj)[:5]

    @staticmethod
    def _serialize_date(date_obj):
        """Convert date object to ISO format string"""
        if date_obj is None:
            return None
        if isinstance(date_obj, str):
            return date_obj[:10]
        if isinstance(date_obj, (datetime, date)):
            return date_obj.isoformat()[:10]
        return str(date_obj)[:10]

    @staticmethod
    def _serialize_datetime(dt_obj):
        """Convert datetime object to ISO format string"""
        if dt_obj is None:
            return None
        if isinstance(dt_obj, str):
            return dt_obj
        if isinstance(dt_obj, datetime):
            return dt_obj.isoformat()
        return str(dt_obj)

    # ==================== DATA ACCESS (shared by every method) ====================

    def _fetch_sessions(self, instructor_id, where='', params=None,
                        order='cs.date, cs.start_time', limit=None):
        """
        The instructor's sessions (through class_instructors) as plain dicts.
        Plain SQL with string dates, so it does not depend on how the model
        types the date column.
        """
        sql = (
            "SELECT cs.session_id, cs.class_id, c.class_name, c.is_active AS class_active, "
            "cs.date, cs.start_time, cs.end_time, cs.status "
            "FROM class_sessions cs JOIN classes c ON c.class_id = cs.class_id "
            f"WHERE {_MY_SESSIONS}"
        )
        if where:
            sql += f" AND ({where})"
        sql += f" ORDER BY {order}"
        bind = {'instructor_id': instructor_id}
        bind.update(params or {})
        if limit:
            sql += " LIMIT :row_limit"
            bind['row_limit'] = limit

        rows = db.session.execute(text(sql), bind).fetchall()
        return [
            {
                'session_id': r.session_id,
                'class_id': r.class_id,
                'class_name': r.class_name or 'Unknown',
                'class_active': bool(r.class_active),
                'date': self._serialize_date(r.date),
                'start_time': self._serialize_time(r.start_time),
                'end_time': self._serialize_time(r.end_time),
                'status': r.status,
            }
            for r in rows
        ]

    def _rosters(self, class_ids):
        """class_id -> {student_id: Student}, from Class.students (course + year)"""
        rosters = {}
        for class_id in set(class_ids):
            class_ = Class.query.get(class_id)
            rosters[class_id] = (
                {s.student_id: s for s in class_.students} if class_ else {}
            )
        return rosters

    def _attendance_marks(self, session_ids):
        """session_id -> {student_id: status}"""
        marks = {}
        ids = list(session_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            names = {f"s{n}": value for n, value in enumerate(chunk)}
            placeholders = ", ".join(f":s{n}" for n in range(len(chunk)))
            rows = db.session.execute(
                text(
                    "SELECT session_id, student_id, status FROM attendance "
                    f"WHERE session_id IN ({placeholders})"
                ),
                names
            ).fetchall()
            for r in rows:
                marks.setdefault(r.session_id, {})[r.student_id] = r.status
        return marks

    def _attach_counts(self, sessions, statuses=('completed', 'ongoing')):
        """
        Add expected / present / recorded / marks to each session dict, from the
        class roster and the attendance rows. Returns the rosters
        (class_id -> {student_id: Student}) so callers can reuse them.
        """
        rosters = self._rosters(s['class_id'] for s in sessions)
        counted = [s['session_id'] for s in sessions if s['status'] in statuses]
        marks_by_session = self._attendance_marks(counted) if counted else {}

        for s in sessions:
            roster = rosters.get(s['class_id'], {})
            marks = marks_by_session.get(s['session_id'], {})
            s['expected'] = len(roster)
            s['marks'] = marks
            s['recorded'] = bool(marks)
            s['present'] = sum(
                1 for student_id, status in marks.items()
                if student_id in roster and status in ATTENDED
            )
        return rosters

    def _completed(self, instructor_id, date_from, date_to):
        """Completed sessions in a date range (ISO strings, inclusive), with counts"""
        sessions = self._fetch_sessions(
            instructor_id,
            "cs.status = 'completed' AND cs.date >= :date_from AND cs.date <= :date_to",
            {'date_from': date_from, 'date_to': date_to}
        )
        rosters = self._attach_counts(sessions, statuses=('completed',))
        return sessions, rosters

    @staticmethod
    def _pct(present, expected):
        return (present * 100.0 / expected) if expected > 0 else 0.0

    # ==================== DASHBOARD ====================

    @timed_operation("Dashboard Full Load")
    def get_dashboard_data(self, instructor_id, date_filter=None):
        """
        Get complete dashboard data for instructor with PARALLEL execution

        Args:
            instructor_id: Instructor's ID
            date_filter: Optional date to filter (defaults to today)

        Returns:
            dict: Complete dashboard data (JSON-safe)
        """
        start_time = time_module.time()

        if date_filter is None:
            date_filter = date.today()

        logger.info(f"Loading dashboard for instructor {instructor_id}, date: {date_filter}")

        # Always read live data: the dashboard is deliberately not cached, because
        # starting, ending, dismissing or admin-generating a session must show at once.

        try:
            # Get current app context to copy to threads
            from flask import current_app
            app = current_app._get_current_object()

            # Wrapper to run functions with app context
            def run_with_context(func, *args, **kwargs):
                with app.app_context():
                    return func(*args, **kwargs)

            # PARALLEL EXECUTION - Run all queries concurrently WITH app context
            with ThreadPoolExecutor(max_workers=6) as executor:
                future_today = executor.submit(run_with_context, self.get_today_sessions, instructor_id, date_filter)
                future_upcoming = executor.submit(run_with_context, self.get_upcoming_sessions, instructor_id, date_filter)
                future_recent = executor.submit(run_with_context, self.get_recent_sessions, instructor_id, 5)
                future_stats = executor.submit(run_with_context, self.get_statistics_optimized, instructor_id)
                future_low_att = executor.submit(run_with_context, self.get_low_attendance_students, instructor_id)
                future_perf = executor.submit(run_with_context, self.get_class_performance, instructor_id)

                today_sessions = future_today.result()
                upcoming_sessions = future_upcoming.result()
                recent_sessions = future_recent.result()
                statistics = future_stats.result()
                low_attendance = future_low_att.result()
                class_performance = future_perf.result()

                logger.info(f"Results collected: today={len(today_sessions)}, upcoming={len(upcoming_sessions)}, "
                            f"recent={len(recent_sessions)}, alerts={len(low_attendance)}")

                dashboard_data = {
                    'today_sessions': today_sessions,
                    'upcoming_sessions': upcoming_sessions,
                    'recent_sessions': recent_sessions,
                    'statistics': statistics,
                    'low_attendance_alerts': low_attendance,
                    'quick_stats': statistics.get('quick_stats', {}),
                    'class_performance': class_performance,
                    'notifications': self.get_recent_notifications(instructor_id, 5)
                }

            elapsed = time_module.time() - start_time
            logger.info(f"Dashboard loaded for {instructor_id} in {elapsed:.3f}s")

            return dashboard_data

        except Exception as e:
            logger.error(f"Error in get_dashboard_data: {str(e)}", exc_info=True)
            raise

    @timed_operation("Today Sessions")
    def get_today_sessions(self, instructor_id, target_date=None):
        """
        Today's sessions for the instructor's classes.

        'state' follows the start rule the Start button uses
        (SessionService.can_start_session): a scheduled session is
        'ready_to_start' from the start window until its scheduled end, then
        'missed'; before the window it is 'upcoming'.
        """
        if target_date is None:
            target_date = date.today()
        target_date_str = target_date.isoformat()

        try:
            from app.services.session_service import SessionService
            rules = SessionService()
            now = datetime.now()

            sessions = self._fetch_sessions(
                instructor_id, "cs.date = :target_date", {'target_date': target_date_str}
            )
            self._attach_counts(sessions)

            result = []
            for s in sessions:
                try:
                    state, hint = self._today_state(rules, s, now)
                    result.append({
                        'session_id': s['session_id'],
                        'class_id': s['class_id'],
                        'class_name': s['class_name'],
                        'start_time': s['start_time'],
                        'end_time': s['end_time'],
                        'status': s['status'],
                        'attendance_count': s['present'],
                        'total_students': s['expected'],
                        'attendance_percentage': self._calculate_percentage(s['present'], s['expected']),
                        'state': state,
                        'start_hint': hint,
                    })
                except Exception as e:
                    logger.error(f"Error processing session {s.get('session_id')}: {str(e)}")
                    continue

            return result

        except Exception as e:
            logger.error(f"Error in get_today_sessions: {str(e)}", exc_info=True)
            return []

    @staticmethod
    def _today_state(rules, s, now):
        """(state, hint) of one of today's sessions"""
        status = s['status']
        if status == 'ongoing':
            return 'in_progress', ''
        if status == 'completed':
            return 'completed', ''
        if status in ('cancelled', 'dismissed'):
            return 'cancelled', ''
        if status == 'missed':
            return 'missed', ''
        if status != 'scheduled' or not s['start_time'] or not s['end_time']:
            return 'unknown', ''

        shape = SimpleNamespace(date=s['date'], start_time=s['start_time'], end_time=s['end_time'])
        startable, hint = rules._start_window_check(shape, now)
        if startable:
            return 'ready_to_start', hint
        if now > rules._session_end(shape):
            return 'missed', hint
        return 'upcoming', hint

    @timed_operation("Upcoming Sessions")
    def get_upcoming_sessions(self, instructor_id, from_date=None, days_ahead=7):
        """Scheduled sessions after today, up to days_ahead days"""
        if from_date is None:
            from_date = date.today()
        from_date_str = from_date.isoformat()
        end_date_str = (from_date + timedelta(days=days_ahead)).isoformat()

        try:
            sessions = self._fetch_sessions(
                instructor_id,
                "cs.date > :from_date AND cs.date <= :end_date AND cs.status = 'scheduled'",
                {'from_date': from_date_str, 'end_date': end_date_str},
                limit=10
            )

            result = []
            for s in sessions:
                try:
                    session_date = datetime.strptime(s['date'], '%Y-%m-%d').date() if s['date'] else from_date
                    result.append({
                        'session_id': s['session_id'],
                        'class_id': s['class_id'],
                        'class_name': s['class_name'],
                        'date': s['date'],
                        'start_time': s['start_time'],
                        'end_time': s['end_time'],
                        'days_until': (session_date - from_date).days
                    })
                except Exception as e:
                    logger.error(f"Error processing upcoming session: {str(e)}")
                    continue
            return result

        except Exception as e:
            logger.error(f"Error in get_upcoming_sessions: {str(e)}")
            return []

    @timed_operation("Recent Sessions")
    def get_recent_sessions(self, instructor_id, limit=5):
        """Most recent completed sessions"""
        try:
            sessions = self._fetch_sessions(
                instructor_id, "cs.status = 'completed'",
                order='cs.date DESC, cs.end_time DESC', limit=limit
            )
            self._attach_counts(sessions, statuses=('completed',))

            return [
                {
                    'session_id': s['session_id'],
                    'class_id': s['class_id'],
                    'class_name': s['class_name'],
                    'date': s['date'],
                    'start_time': s['start_time'],
                    'end_time': s['end_time'],
                    'attendance_count': s['present'],
                    'total_students': s['expected'],
                    'attendance_percentage': self._calculate_percentage(s['present'], s['expected'])
                }
                for s in sessions
            ]

        except Exception as e:
            logger.error(f"Error in get_recent_sessions: {str(e)}")
            return []

    # ==================== STATISTICS ====================

    @timed_operation("Statistics Optimized")
    def get_statistics_optimized(self, instructor_id, days=30):
        """
        Statistics for the last `days` days up to today, plus quick_stats
        (today and this week).
        """
        try:
            today = date.today()
            today_str = today.isoformat()
            cutoff_date = (today - timedelta(days=days)).isoformat()
            week_start = (today - timedelta(days=today.weekday())).isoformat()

            sessions = self._fetch_sessions(
                instructor_id, "cs.date >= :cutoff AND cs.date <= :today",
                {'cutoff': cutoff_date, 'today': today_str}
            )
            rosters = self._attach_counts(sessions, statuses=('completed',))

            completed = [s for s in sessions if s['status'] == 'completed']
            percents = [self._pct(s['present'], s['expected']) for s in completed if s['expected'] > 0]
            avg_attendance = sum(percents) / len(percents) if percents else 0

            student_ids = set()
            for class_id in {s['class_id'] for s in sessions}:
                student_ids.update(rosters.get(class_id, {}).keys())

            today_rows = [s for s in sessions if s['date'] == today_str]
            week_rows = [s for s in sessions if week_start <= s['date'] <= today_str]
            today_total = len(today_rows)
            today_completed = sum(1 for s in today_rows if s['status'] == 'completed')
            week_total = len(week_rows)
            week_completed = sum(1 for s in week_rows if s['status'] == 'completed')

            return {
                'total_sessions': len(sessions),
                'completed_sessions': len(completed),
                'completion_rate': self._calculate_percentage(len(completed), len(sessions)),
                'average_attendance': round(avg_attendance, 2),
                'total_students': len(student_ids),
                'active_classes': len({s['class_id'] for s in sessions}),
                'period_days': days,
                'quick_stats': {
                    'today': {
                        'total': today_total,
                        'completed': today_completed,
                        'pending': today_total - today_completed
                    },
                    'this_week': {
                        'total': week_total,
                        'completed': week_completed,
                        'completion_rate': self._calculate_percentage(week_completed, week_total)
                    }
                }
            }

        except Exception as e:
            logger.error(f"Error in get_statistics_optimized: {str(e)}", exc_info=True)
            return self._empty_stats(days)

    def _empty_stats(self, days=30):
        """Return empty stats structure"""
        return {
            'total_sessions': 0,
            'completed_sessions': 0,
            'completion_rate': 0,
            'average_attendance': 0,
            'total_students': 0,
            'active_classes': 0,
            'period_days': days,
            'quick_stats': {
                'today': {'total': 0, 'completed': 0, 'pending': 0},
                'this_week': {'total': 0, 'completed': 0, 'completion_rate': 0}
            }
        }

    @staticmethod
    def _empty_trend():
        return {'labels': [], 'data': [], 'sessions': [], 'raw_data': []}

    @timed_operation("Attendance Trend")
    def get_attendance_trend(self, instructor_id, days=7, group_by='day'):
        """
        Attendance trend for charts: group_by 'day', 'week' or 'class'.

        Returns:
            dict: labels, data (percentages), sessions (counts), raw_data
        """
        try:
            cutoff_date = (date.today() - timedelta(days=days)).isoformat()
            today = date.today().isoformat()

            if group_by == 'week':
                return self._get_weekly_trend(instructor_id, cutoff_date, today)
            if group_by == 'class':
                return self._get_class_trend(instructor_id, cutoff_date, today)
            if group_by != 'day':
                logger.warning(f'Invalid group_by parameter: {group_by}, defaulting to day')
            return self._get_daily_trend(instructor_id, cutoff_date, today)

        except Exception as e:
            logger.error(f'Error getting attendance trend: {str(e)}', exc_info=True)
            return self._empty_trend()

    def _get_daily_trend(self, instructor_id, cutoff_date, today):
        """Daily attendance trend (days without sessions show 0)"""
        try:
            sessions, _ = self._completed(instructor_id, cutoff_date, today)

            by_day = {}
            for s in sessions:
                if s['expected'] <= 0:
                    continue
                day = by_day.setdefault(s['date'], {'sessions': 0, 'present': 0, 'total': 0})
                day['sessions'] += 1
                day['present'] += s['present']
                day['total'] += s['expected']

            start_date = datetime.strptime(cutoff_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(today, '%Y-%m-%d').date()

            labels, data, counts, raw_data = [], [], [], []
            for offset in range((end_date - start_date).days + 1):
                current_date = start_date + timedelta(days=offset)
                date_str = current_date.isoformat()
                day = by_day.get(date_str)
                if day:
                    attendance = round(day['present'] / day['total'] * 100, 1)
                else:
                    day = {'sessions': 0, 'present': 0, 'total': 0}
                    attendance = 0

                if (end_date - current_date).days <= 7:
                    label = current_date.strftime('%a %d')
                else:
                    label = current_date.strftime('%b %d')

                labels.append(label)
                data.append(attendance)
                counts.append(day['sessions'])
                raw_data.append({
                    'date': date_str,
                    'attendance': attendance,
                    'present': day['present'],
                    'total': day['total'],
                    'sessions': day['sessions']
                })

            return {'labels': labels, 'data': data, 'sessions': counts, 'raw_data': raw_data}

        except Exception as e:
            logger.error(f'Error getting daily trend: {str(e)}', exc_info=True)
            return self._empty_trend()

    def _get_weekly_trend(self, instructor_id, cutoff_date, today):
        """Weekly attendance trend (calendar weeks, Monday first)"""
        try:
            sessions, _ = self._completed(instructor_id, cutoff_date, today)

            weeks = {}
            for s in sessions:
                if s['expected'] <= 0:
                    continue
                key = datetime.strptime(s['date'], '%Y-%m-%d').strftime('%Y-%W')
                week = weeks.setdefault(key, {'sessions': 0, 'present': 0, 'total': 0, 'first': s['date']})
                week['sessions'] += 1
                week['present'] += s['present']
                week['total'] += s['expected']
                week['first'] = min(week['first'], s['date'])

            labels, data, counts, raw_data = [], [], [], []
            for key in sorted(weeks):
                week = weeks[key]
                week_start = datetime.strptime(week['first'], '%Y-%m-%d')
                week_end = week_start + timedelta(days=6)
                attendance_pct = round(week['present'] / week['total'] * 100, 1)

                if week_start.month == week_end.month:
                    label = f"{week_start.strftime('%b %d')}-{week_end.strftime('%d')}"
                else:
                    label = f"{week_start.strftime('%b %d')}-{week_end.strftime('%b %d')}"

                labels.append(label)
                data.append(attendance_pct)
                counts.append(week['sessions'])
                raw_data.append({
                    'week': key,
                    'week_start': week['first'],
                    'week_end': week_end.isoformat(),
                    'attendance': attendance_pct,
                    'present': week['present'],
                    'total': week['total'],
                    'sessions': week['sessions']
                })

            return {'labels': labels, 'data': data, 'sessions': counts, 'raw_data': raw_data}

        except Exception as e:
            logger.error(f'Error getting weekly trend: {str(e)}', exc_info=True)
            return self._empty_trend()

    def _get_class_trend(self, instructor_id, cutoff_date, today):
        """Attendance by class (active classes only), best first"""
        try:
            sessions, _ = self._completed(instructor_id, cutoff_date, today)

            classes = {}
            for s in sessions:
                if s['expected'] <= 0 or not s['class_active']:
                    continue
                c = classes.setdefault(s['class_id'], {
                    'class_name': s['class_name'], 'sessions': 0, 'present': 0, 'total': 0
                })
                c['sessions'] += 1
                c['present'] += s['present']
                c['total'] += s['expected']

            ordered = sorted(classes.items(), key=lambda kv: (-kv[1]['present'], kv[0]))

            labels, data, counts, raw_data = [], [], [], []
            for class_id, c in ordered:
                attendance_pct = round(c['present'] / c['total'] * 100, 1)
                class_name = c['class_name']
                label = class_name[:22] + '...' if len(class_name) > 25 else class_name

                labels.append(label)
                data.append(attendance_pct)
                counts.append(c['sessions'])
                raw_data.append({
                    'class_id': class_id,
                    'class_name': class_name,
                    'attendance': attendance_pct,
                    'present': c['present'],
                    'total': c['total'],
                    'sessions': c['sessions'],
                    'avg_per_session': round(attendance_pct / c['sessions'], 1) if c['sessions'] > 0 else 0
                })

            return {'labels': labels, 'data': data, 'sessions': counts, 'raw_data': raw_data}

        except Exception as e:
            logger.error(f'Error getting class trend: {str(e)}', exc_info=True)
            return self._empty_trend()

    @timed_operation("Attendance Comparison")
    def get_attendance_comparison(self, instructor_id, days=30):
        """Current period versus the period before it (average per-session attendance)"""
        try:
            current_end = date.today()
            current_start = current_end - timedelta(days=days)
            previous_start = current_start - timedelta(days=days)

            sessions, _ = self._completed(
                instructor_id, previous_start.isoformat(), current_end.isoformat()
            )
            usable = [s for s in sessions if s['expected'] > 0]
            current_key = current_start.isoformat()

            current_rows = [s for s in usable if s['date'] >= current_key]
            previous_rows = [s for s in usable if s['date'] < current_key]

            def average(rows):
                if not rows:
                    return 0
                return sum(self._pct(s['present'], s['expected']) for s in rows) / len(rows)

            current_attendance = round(average(current_rows), 1)
            previous_attendance = round(average(previous_rows), 1)

            attendance_change = round(current_attendance - previous_attendance, 1)
            attendance_change_pct = round(
                (attendance_change / previous_attendance * 100) if previous_attendance > 0 else 0,
                1
            )

            return {
                'current': {
                    'attendance': current_attendance,
                    'sessions': len(current_rows),
                    'period': f'{current_start.strftime("%b %d")} - {current_end.strftime("%b %d")}'
                },
                'previous': {
                    'attendance': previous_attendance,
                    'sessions': len(previous_rows),
                    'period': f'{previous_start.strftime("%b %d")} - {(current_start - timedelta(days=1)).strftime("%b %d")}'
                },
                'change': {
                    'absolute': attendance_change,
                    'percentage': attendance_change_pct,
                    'direction': 'up' if attendance_change > 0 else 'down' if attendance_change < 0 else 'stable',
                    'is_improving': attendance_change >= 0
                }
            }

        except Exception as e:
            logger.error(f'Error getting attendance comparison: {str(e)}', exc_info=True)
            return None

    @timed_operation("Peak Attendance Times")
    def get_peak_attendance_times(self, instructor_id, days=30):
        """Which times of day have the best and worst attendance"""
        try:
            today = date.today()
            cutoff_date = (today - timedelta(days=days)).isoformat()
            sessions, _ = self._completed(instructor_id, cutoff_date, today.isoformat())

            by_hour = {}
            for s in sessions:
                if s['expected'] <= 0 or not s['start_time']:
                    continue
                by_hour.setdefault(s['start_time'][:2], []).append(self._pct(s['present'], s['expected']))

            time_periods = {
                'morning': {'hours': ['07', '08', '09', '10', '11'], 'attendance': [], 'sessions': 0},
                'afternoon': {'hours': ['12', '13', '14', '15', '16'], 'attendance': [], 'sessions': 0},
                'evening': {'hours': ['17', '18', '19', '20', '21'], 'attendance': [], 'sessions': 0}
            }

            hourly_data = []
            for hour in sorted(by_hour):
                values = by_hour[hour]
                attendance = round(sum(values) / len(values), 1)
                hourly_data.append({'hour': f'{hour}:00', 'attendance': attendance, 'sessions': len(values)})

                for config in time_periods.values():
                    if hour in config['hours']:
                        config['attendance'].append(attendance)
                        config['sessions'] += len(values)

            for period in time_periods.values():
                if period['attendance']:
                    period['avg_attendance'] = round(sum(period['attendance']) / len(period['attendance']), 1)
                else:
                    period['avg_attendance'] = 0

            return {
                'hourly': hourly_data,
                'periods': {
                    name: {
                        'attendance': time_periods[name]['avg_attendance'],
                        'sessions': time_periods[name]['sessions']
                    }
                    for name in ('morning', 'afternoon', 'evening')
                }
            }

        except Exception as e:
            logger.error(f'Error getting peak attendance times: {str(e)}', exc_info=True)
            return None

    @timed_operation("Low Attendance Students")
    def get_low_attendance_students(self, instructor_id, threshold=75, limit=10):
        """
        Roster students whose attendance in the last 30 days is below the
        threshold. Attended = Present + Late; Excused stays in the
        denominator. A completed session with no attendance rows at all was
        never recorded, so it does not count against anyone.
        """
        try:
            today = date.today()
            cutoff_date = (today - timedelta(days=30)).isoformat()
            sessions, rosters = self._completed(instructor_id, cutoff_date, today.isoformat())

            by_class = {}
            for s in sessions:
                if s['recorded']:
                    by_class.setdefault(s['class_id'], []).append(s)

            found = []
            for class_id, class_sessions in by_class.items():
                total = len(class_sessions)
                for student_id, student in rosters.get(class_id, {}).items():
                    attended = sum(
                        1 for s in class_sessions if s['marks'].get(student_id) in ATTENDED
                    )
                    percentage = attended * 100.0 / total
                    if percentage < threshold:
                        found.append({
                            'student_id': student_id,
                            'student_name': f"{student.fname} {student.lname}",
                            'class_id': class_id,
                            'attended': attended,
                            'total': total,
                            'percentage': round(percentage, 2),
                            'risk_level': self._get_risk_level(percentage)
                        })

            found.sort(key=lambda r: (r['percentage'], r['student_id'], r['class_id']))
            return found[:limit]

        except Exception as e:
            logger.error(f"Error in get_low_attendance_students: {str(e)}", exc_info=True)
            return []

    @timed_operation("Class Performance")
    def get_class_performance(self, instructor_id, limit=10):
        """Attendance per class over the last 30 days"""
        try:
            today = date.today()
            cutoff_date = (today - timedelta(days=30)).isoformat()
            sessions, _ = self._completed(instructor_id, cutoff_date, today.isoformat())

            classes = {}
            for s in sessions:
                c = classes.setdefault(s['class_id'], {
                    'class_name': s['class_name'], 'sessions': 0, 'present': 0, 'possible': 0
                })
                c['sessions'] += 1
                c['present'] += s['present']
                c['possible'] += s['expected']

            ordered = sorted(classes.items(), key=lambda kv: (-kv[1]['sessions'], kv[0]))[:limit]

            result = []
            for class_id, c in ordered:
                avg_attendance = self._pct(c['present'], c['possible'])
                result.append({
                    'class_id': class_id,
                    'class_name': c['class_name'],
                    'total_sessions': c['sessions'],
                    'average_attendance': round(avg_attendance, 2),
                    'performance_status': self._get_performance_status(avg_attendance)
                })
            return result

        except Exception as e:
            logger.error(f"Error in get_class_performance: {str(e)}")
            return []

    def get_recent_notifications(self, instructor_id, limit=5):
        """Get recent notifications"""
        try:
            notifications = Notification.query\
                .filter(
                    Notification.user_id == instructor_id,
                    Notification.user_type == 'instructor'
                )\
                .order_by(Notification.created_at.desc())\
                .limit(limit)\
                .all()

            return [
                {
                    'id': notif.id,
                    'title': notif.title,
                    'message': notif.message,
                    'type': notif.type,
                    'is_read': notif.is_read,
                    'created_at': self._serialize_datetime(notif.created_at),
                    'action_url': notif.action_url,
                    'priority': notif.priority
                }
                for notif in notifications
            ]

        except Exception as e:
            logger.error(f"Error in get_recent_notifications: {str(e)}")
            return []

    def invalidate_cache(self, instructor_id):
        """Invalidate all cached data for an instructor"""
        if self.cache:
            try:
                today = date.today()
                cache_key = f"dashboard:{instructor_id}:{today.isoformat()}"
                self.cache.delete(cache_key)
                logger.info(f"Cache invalidated for instructor {instructor_id}")
            except Exception as e:
                logger.error(f"Error invalidating cache: {e}")

    # Helper methods
    def _calculate_percentage(self, part, whole):
        """Calculate percentage safely"""
        if whole == 0:
            return 0.0
        return round((part / whole) * 100, 2)

    def _get_risk_level(self, percentage):
        """Determine risk level based on attendance percentage"""
        if percentage < 50:
            return 'critical'
        elif percentage < 65:
            return 'high'
        elif percentage < 75:
            return 'medium'
        else:
            return 'low'

    def _get_performance_status(self, percentage):
        """Determine performance status based on attendance"""
        if percentage >= 90:
            return 'excellent'
        elif percentage >= 80:
            return 'good'
        elif percentage >= 70:
            return 'fair'
        elif percentage >= 60:
            return 'poor'
        else:
            return 'critical'