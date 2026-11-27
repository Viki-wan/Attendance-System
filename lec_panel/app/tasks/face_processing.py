"""
Celery Background Tasks for Face Recognition Processing
Handles async face detection, recognition, and attendance marking

These tasks run in the Celery worker, a separate process from the Flask server. Their
socketio.emit() calls reach the browsers only because both processes share the Socket.IO
message queue (see app/__init__.py).
"""

from celery import shared_task
from sqlalchemy.exc import IntegrityError
from app import db, socketio as _app_socketio
from app.models import Student, Attendance, ClassSession
from app.services.face_recognition_service import FaceRecognitionService
from app.services.settings_admin_service import get_setting
from app.services.camera_service import CameraService
from datetime import datetime
import time
import threading
import numpy as np
from typing import Dict, List
import logging

logger = logging.getLogger(__name__)


camera_service = CameraService()


class _WorkerEmitter:
    """
    What this module's `socketio.emit(...)` calls go through.

    The worker publishes its results to Redis with a WRITE-ONLY Socket.IO emitter (the
    same kind of object the external-process example in the Flask-SocketIO documentation
    uses). The Flask server, which holds the browsers' connections, picks the messages up
    from Redis and delivers them to the room. This path was checked end to end with
    queue_probe.py. The full server object the worker also builds in create_app() is not
    used for emitting: it was not delivering.

    The queue URL is app.config['SOCKETIO_QUEUE_URL'], set by create_app(). Without it
    (tests, or WebSocket disabled) the app's own socketio object is used.
    """

    def __init__(self):
        self._emitter = None
        self.count = 0

    def _get(self):
        if self._emitter is None:
            try:
                from flask import current_app
                url = current_app.config.get('SOCKETIO_QUEUE_URL')
            except RuntimeError:        # no application context
                url = None
            if not url:
                return None
            from flask_socketio import SocketIO
            self._emitter = SocketIO(message_queue=url)
            logger.info(f"Worker Socket.IO emitter ready (write-only, queue {url})")
        return self._emitter

    def emit(self, *args, **kwargs):
        emitter = self._get()
        self.count += 1
        if self.count == 1 or self.count % 50 == 0:
            via = 'write-only queue emitter' if emitter is not None else 'app socketio (no queue url)'
            logger.info(f"Socket.IO emit #{self.count}: {args[0] if args else '?'} via {via}")
        if emitter is not None:
            return emitter.emit(*args, **kwargs)
        return _app_socketio.emit(*args, **kwargs)


socketio = _WorkerEmitter()

# Event collection. When a task is started with collect_events=True (the live socket handlers
# do this), nothing is emitted from the worker: the events a task would send are returned in
# its result, and the Flask server, which holds the browsers' connections, reads that result
# from Redis and emits them itself (see _deliver_task_events in socket_io_events.py). That
# takes the worker-to-server Socket.IO hop out of the live path.
_collector = threading.local()


def _collect_events(collect, function, *args):
    """Run `function`; with collect, return its dict result plus an 'events' list"""
    _collector.events = [] if collect else None
    try:
        result = function(*args)
        if collect:
            result = dict(result or {})
            result['events'] = list(_collector.events)
        return result
    finally:
        _collector.events = None

# In-memory cache for face encodings per class
# This avoids reloading encodings on every frame
_face_encoding_cache = {}  # class_id -> (known_faces, student_ids, timestamp)
_CACHE_TIMEOUT = 3600  # Cache for 1 hour

# Students already marked in this worker, per session. Recognition sees the same student
# on every frame; this keeps those repeats from touching the database.
_marked_in_session = {}  # session_id -> set(student_id)


# ==================== HELPERS ====================

def _emit(event, payload, session_id):
    """Send an event to the session's room (or, when collecting, queue it for the result);
    a failed emit never fails the task"""
    events = getattr(_collector, 'events', None)
    if events is not None:
        events.append({'event': event, 'room': f'session_{session_id}', 'data': payload})
        return
    try:
        socketio.emit(event, payload, to=f'session_{session_id}')
    except Exception as exc:
        logger.error(f"Could not emit {event} for session {session_id}: {exc}")


def _emit_overlay(session_id, faces, frame_width=None, frame_height=None, **extra):
    """
    One face_detection_overlay per processed frame, with an empty list when there is no
    face (or the frame was rejected), so the browser clears its boxes and sends the next frame.
    """
    payload = {
        'session_id': session_id,
        'faces': faces,
        'frame_width': frame_width,
        'frame_height': frame_height,
        'timestamp': datetime.now().isoformat()
    }
    payload.update(extra)
    _emit('face_detection_overlay', payload, session_id)


def _normalised_bbox(location, frame_width, frame_height):
    """face_recognition gives (top, right, bottom, left) in pixels; the browser wants x, y,
    width, height as fractions (0-1) of the frame"""
    top, right, bottom, left = location

    def clamp(value):
        return max(0.0, min(1.0, float(value)))

    x = clamp(left / frame_width)
    y = clamp(top / frame_height)
    return {
        'x': x,
        'y': y,
        'width': clamp((right - left) / frame_width),
        'height': clamp((bottom - top) / frame_height)
    }


def _class_roster(class_id):
    """
    Active students of a class by the lecturer-panel rule (Class.students: the class's
    course + year of study). Returns a list of Student, or None if the class is missing.
    """
    from app.models.class_model import Class
    class_obj = Class.query.get(class_id)
    if not class_obj:
        return None
    students = class_obj.students
    if hasattr(students, 'all'):
        students = students.all()
    return [s for s in students if getattr(s, 'is_active', True)]


def _progress_payload(session_id):
    """Counts for the live page in the keys its scripts read (roster-based, Present + Late)"""
    stats = {}
    try:
        from app.services.session_service import SessionService
        stats = SessionService().calculate_session_statistics(session_id) or {}
    except Exception as exc:
        logger.error(f"Could not compute statistics for session {session_id}: {exc}")
    return {
        'session_id': session_id,
        'total_expected': stats.get('total_expected', 0),
        'present': stats.get('present', 0),
        'late': stats.get('late', 0),
        'absent': stats.get('absent', 0),
        'attendance_rate': float(stats.get('attendance_rate', 0) or 0)
    }


def _mark_attendance(
    session_id: int,
    student_id: str,
    confidence: float,
    method: str = Attendance.METHOD_FACE_RECOGNITION
):
    """
    Mark one student Present, once. Used by process_frame_task (inline) and by
    mark_attendance_task. A session that is not ongoing, or a student who is not on the
    class's roster, is refused. The late threshold is applied when the session is ended
    (SessionService.end_session); attendance_count is recomputed there as well.
    """
    try:
        session = ClassSession.query.get(session_id)
        if not session:
            return {'success': False, 'reason': 'session_not_found'}
        if session.status != 'ongoing':
            return {'success': False, 'reason': 'session_not_ongoing'}

        roster = _class_roster(session.class_id)
        if roster is None or student_id not in {s.student_id for s in roster}:
            return {'success': False, 'reason': 'not_on_roster', 'student_id': student_id}

        existing = Attendance.query.filter_by(
            session_id=session_id,
            student_id=student_id
        ).first()

        if existing and existing.status != Attendance.STATUS_ABSENT:
            # Present, Late or Excused: leave it alone
            return {'success': False, 'reason': 'already_marked', 'student_id': student_id,
                    'existing_status': existing.status}

        if existing and method != Attendance.METHOD_MANUAL:
            # Recognition may only replace the placeholder that SessionService.start_session
            # creates for every student (Absent, method face_recognition, nobody marked it).
            # An Absent that the lecturer set (method manual, marked_by) is a decision.
            is_placeholder = (existing.method == Attendance.METHOD_FACE_RECOGNITION
                              and not existing.marked_by)
            if not is_placeholder:
                return {'success': False, 'reason': 'absent_set_by_lecturer',
                        'student_id': student_id, 'existing_status': existing.status}

        if existing:
            # The row is the Absent placeholder (or a lecturer is marking by hand):
            # the student becomes Present.
            attendance = existing
            attendance.status = Attendance.STATUS_PRESENT
            attendance.method = method
            attendance.confidence_score = float(confidence)
            attendance.timestamp = datetime.now()
        else:
            attendance = Attendance(
                student_id=student_id,
                session_id=session_id,
                status=Attendance.STATUS_PRESENT,
                method=method,
                confidence_score=float(confidence),
                timestamp=datetime.now()
            )
            db.session.add(attendance)

        try:
            db.session.commit()
        except IntegrityError:
            # Another worker marked the same student first (UNIQUE student_id + session_id)
            db.session.rollback()
            return {'success': False, 'reason': 'already_marked', 'student_id': student_id,
                    'existing_status': 'unknown (race)'}

        student = Student.query.get(student_id)
        student_name = f"{student.fname} {student.lname}" if student else "Unknown"
        marked_at = attendance.timestamp.isoformat()

        if method == Attendance.METHOD_FACE_RECOGNITION:
            _emit('student_recognized', {
                'session_id': session_id,
                'student_id': student_id,
                'student_name': student_name,
                'confidence': float(confidence),
                'status': Attendance.STATUS_PRESENT,
                'timestamp': marked_at
            }, session_id)

        _emit('attendance_marked', {
            'session_id': session_id,
            'student_id': student_id,
            'student_name': student_name,
            'status': Attendance.STATUS_PRESENT,
            'method': method,
            'confidence': float(confidence),
            'timestamp': marked_at
        }, session_id)

        _emit('session_progress', _progress_payload(session_id), session_id)

        return {
            'success': True,
            'student_id': student_id,
            'attendance_id': attendance.id
        }

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error marking attendance: {e}", exc_info=True)
        return {
            'success': False,
            'reason': 'database_error',
            'error': str(e)
        }


# ==================== TASKS ====================

def _process_frame(session_id: int, frame_data: str, class_id: str):
    """
    Process a single frame: detect faces, match them against the class roster, mark the
    matched students and send the boxes to the lecturer's browser.

    Always ends by emitting one face_detection_overlay (see _emit_overlay), also when the
    frame is rejected or nothing is found. Unknown faces are drawn by the browser as red
    boxes and are never stored. There is no retry: a live frame is worthless once old.

    Args:
        session_id: Attendance session ID
        frame_data: Base64 encoded frame
        class_id: Class ID for filtering students
    """
    frame_width = frame_height = None
    started = time.perf_counter()
    try:
        # Settings: the validated sensitivity from Admin > Settings (default 50),
        # read on every call so a change applies to the next frame
        settings = {'face_recognition_sensitivity': get_setting('face_recognition_sensitivity')}

        # Initialize services
        face_service = FaceRecognitionService(settings)

        # Decode frame
        frame = camera_service.decode_frame(frame_data)
        if frame is None:
            _emit_overlay(session_id, [], error='decode_failed')
            return {'error': 'failed_to_decode_frame'}

        frame_height, frame_width = frame.shape[:2]

        # Reject frames that are unusable (wrong size, too dark/bright). Sharpness is NOT a
        # reason to reject: the blur score of an ordinary webcam frame is often below the
        # strict limit in CameraService.validate_frame, and the face detector itself decides
        # whether there is a face to find.
        quality = camera_service.validate_frame(frame)
        if not (quality.get('resolution_ok') and quality.get('brightness_ok')):
            _emit_overlay(session_id, [], frame_width, frame_height,
                          error='poor_quality',
                          details={'brightness': float(quality.get('brightness', 0)),
                                   'resolution': list(quality.get('resolution', []))})
            return {'error': 'poor_quality'}

        # Load known faces for this class (use cache if available)
        cache_key = class_id or 'all'
        cached_data = _face_encoding_cache.get(cache_key)

        known_faces = student_ids = None
        if cached_data:
            cached_faces, cached_ids, cache_time = cached_data
            if (datetime.now() - cache_time).total_seconds() < _CACHE_TIMEOUT:
                known_faces, student_ids = cached_faces, cached_ids
            else:
                logger.info(f"Cache expired for class {class_id}, reloading encodings")
                del _face_encoding_cache[cache_key]

        if known_faces is None:
            logger.info(f"Loading encodings for class {class_id}")
            known_faces, student_ids = face_service.load_known_faces(class_id)
            if known_faces:
                _face_encoding_cache[cache_key] = (known_faces, student_ids, datetime.now())

        if not known_faces:
            error_msg = (f'No face encodings found for class {class_id}. '
                         f'Please ensure students have registered their faces.')
            logger.error(error_msg)
            _emit('recognition_error', {
                'session_id': session_id,
                'error': 'no_registered_faces',
                'message': error_msg
            }, session_id)
            _emit_overlay(session_id, [], frame_width, frame_height, error='no_registered_faces')
            return {'error': 'no_registered_faces', 'message': error_msg}

        prepared = time.perf_counter()

        # Detect and recognise
        results = face_service.process_frame(
            frame,
            known_faces,
            student_ids,
            float(settings.get('face_recognition_sensitivity', 50)) / 100
        )

        recognised = time.perf_counter()

        # The service reports a frame-level problem (for example low light) as a single
        # item with an 'error' key and no face
        frame_error = next((r.get('error') for r in results if r.get('error')), None)

        # One box per face: normalised coordinates, green (matched) or red (unknown)
        faces = []
        for result in results:
            location = result.get('location')
            if not location:
                continue
            bbox = _normalised_bbox(location, frame_width, frame_height)
            if result.get('recognized') and result.get('student_id'):
                faces.append({
                    'bbox': bbox,
                    'recognized': True,
                    'student_id': result['student_id'],
                    'name': result.get('name'),
                    'confidence': round(float(result.get('confidence', 0.0)), 3)
                })
            else:
                face = {'bbox': bbox, 'recognized': False}
                if result.get('reason'):
                    face['reason'] = result['reason']
                faces.append(face)

        extra = {'error': frame_error} if frame_error else {}
        _emit_overlay(session_id, faces, frame_width, frame_height, **extra)

        # Mark each matched student once (the first frame that sees them)
        marked_now = _marked_in_session.setdefault(session_id, set())
        for face in faces:
            if not face['recognized']:
                continue
            student_id = face['student_id']
            if student_id in marked_now:
                continue
            outcome = _mark_attendance(
                session_id, student_id, face['confidence'], Attendance.METHOD_FACE_RECOGNITION
            )
            if outcome.get('success') or outcome.get('reason') == 'already_marked':
                marked_now.add(student_id)
            logger.info(f"Mark {student_id} in session {session_id}: {outcome}")

        done = time.perf_counter()
        # Where the detect+recognise time went: wall seconds, and the process's own CPU
        # seconds in brackets (CPU far below wall = waiting / not given the processor)
        steps = ', '.join(
            f"{name} {wall:.2f}s (cpu {cpu:.2f}s)"
            for name, (wall, cpu) in (getattr(face_service, 'last_timing', None) or {}).items()
        )
        logger.info(
            f"Frame timing session {session_id}: setup+decode {prepared - started:.2f}s, "
            f"detect+recognise {recognised - prepared:.2f}s [{steps}], "
            f"emit+mark {done - recognised:.2f}s, "
            f"total {done - started:.2f}s, faces {len(faces)}, frame {frame_width}x{frame_height}"
        )

        return {
            'success': True,
            'faces_detected': len(faces),
            'faces_recognized': sum(1 for f in faces if f['recognized'])
        }

    except Exception as e:
        logger.error(f"Error processing frame: {e}", exc_info=True)
        # Release the browser's frame gate; the next frame will be tried
        _emit_overlay(session_id, [], frame_width, frame_height, error='processing_failed')
        return {'error': 'processing_failed', 'message': str(e)}


@shared_task
def process_frame_task(session_id: int, frame_data: str, class_id: str, collect_events: bool = False):
    """
    Celery entry point for one live frame (see _process_frame).

    collect_events=True: the events are returned in the result (key 'events') instead of
    being emitted from the worker; the live socket handler delivers them. With the default
    False the worker emits them itself through the queue (REST route and other callers).
    """
    return _collect_events(collect_events, _process_frame, session_id, frame_data, class_id)


@shared_task
def mark_attendance_task(
    session_id: int,
    student_id: str,
    confidence: float,
    method: str = 'face_recognition',
    collect_events: bool = False
):
    """
    Mark student attendance (async to avoid blocking). Used for manual marks and by the
    REST route; live recognition marks inline in process_frame_task.

    Args:
        session_id: Attendance session ID
        student_id: Student ID
        confidence: Recognition confidence score
        method: Attendance marking method (an Attendance.VALID_METHODS value)

    Returns:
        Dictionary with marking result
    """
    if method not in Attendance.VALID_METHODS:
        return {'success': False, 'reason': 'invalid_method', 'method': method}
    return _collect_events(collect_events, _mark_attendance, session_id, student_id, confidence, method)


@shared_task
def save_unknown_face_task(
    session_id: int,
    frame_data: str,
    face_location: List[int]
):
    """
    Save unknown face for review (async)
    
    Args:
        session_id: Attendance session ID
        frame_data: Base64 encoded frame
        face_location: Face bounding box coordinates
        
    Returns:
        Path to saved image
    """
    try:
        # Decode frame
        frame = camera_service.decode_frame(frame_data)
        if frame is None:
            return None
        
        # Initialize face service
        face_service = FaceRecognitionService()
        
        # Save unknown face
        filepath = face_service.save_unknown_face(
            frame,
            tuple(face_location),
            session_id
        )
        
        if filepath:
            # Emit notification
            socketio.emit('unknown_face_detected', {
                'session_id': session_id,
                'timestamp': datetime.now().isoformat(),
                'image_path': filepath
            }, room=f'session_{session_id}')
        
        return filepath
        
    except Exception as e:
        print(f"❌ Error saving unknown face: {e}")
        return None


@shared_task
def batch_process_frames_task(
    session_id: int,
    frames_data: List[str],
    class_id: str
):
    """
    Process multiple frames in batch for efficiency
    
    Args:
        session_id: Attendance session ID
        frames_data: List of base64 encoded frames
        class_id: Class ID
        
    Returns:
        List of processing results
    """
    try:
        # Settings: the validated sensitivity from Admin > Settings (default 50),
        # read on every call so a change applies to the next frame
        settings = {'face_recognition_sensitivity': get_setting('face_recognition_sensitivity')}
        
        # Initialize services
        face_service = FaceRecognitionService(settings)
        
        # Decode frames
        frames = []
        for frame_data in frames_data:
            frame = camera_service.decode_frame(frame_data)
            if frame is not None:
                frames.append(frame)
        
        if not frames:
            return {'error': 'no_valid_frames'}
        
        # Load known faces
        known_faces, student_ids = face_service.load_known_faces(class_id)
        
        # Batch process
        results = face_service.batch_process_faces(
            frames,
            known_faces,
            student_ids
        )
        
        return {
            'success': True,
            'frames_processed': len(frames),
            'results': results
        }
        
    except Exception as e:
        print(f"❌ Error batch processing frames: {e}")
        return {'error': str(e)}


@shared_task
def preload_class_faces_task(class_id: str):
    """
    Preload and cache face encodings for a class
    
    Args:
        class_id: Class ID
        
    Returns:
        Number of faces loaded
    """
    try:
        face_service = FaceRecognitionService()
        known_faces, student_ids = face_service.load_known_faces(class_id)
        
        return {
            'success': True,
            'faces_loaded': len(known_faces),
            'class_id': class_id
        }
        
    except Exception as e:
        print(f"❌ Error preloading faces: {e}")
        return {
            'success': False,
            'error': str(e)
        }


@shared_task
def cleanup_old_unknown_faces_task(days: int = 30):
    """
    Clean up old unknown face images
    
    Args:
        days: Delete files older than this many days
        
    Returns:
        Number of files deleted
    """
    try:
        from pathlib import Path
        from config.config import Config
        import time
        
        unknown_faces_dir = Path(Config.UPLOAD_FOLDER) / 'unknown_faces'
        
        if not unknown_faces_dir.exists():
            return 0
        
        cutoff_time = time.time() - (days * 24 * 60 * 60)
        deleted = 0
        
        for filepath in unknown_faces_dir.glob('*.jpg'):
            if filepath.stat().st_mtime < cutoff_time:
                filepath.unlink()
                deleted += 1
        
        print(f"🗑️ Deleted {deleted} old unknown face images")
        return deleted
        
    except Exception as e:
        print(f"❌ Error cleaning up unknown faces: {e}")
        return 0


@shared_task
def generate_face_encoding_task(student_id: str, image_path: str):
    """
    Generate and save face encoding for a student
    
    Args:
        student_id: Student ID
        image_path: Path to student's image
        
    Returns:
        Success status
    """
    try:
        face_service = FaceRecognitionService()
        
        # Extract encoding
        encoding = face_service.extract_face_encoding(image_path)
        
        if encoding is None:
            return {
                'success': False,
                'reason': 'no_face_detected'
            }
        
        # Save to database
        student = Student.query.get(student_id)
        if student:
            student.face_encoding = encoding.tobytes()
            db.session.commit()
            
            return {
                'success': True,
                'student_id': student_id
            }
        else:
            return {
                'success': False,
                'reason': 'student_not_found'
            }
        
    except Exception as e:
        db.session.rollback()
        print(f"❌ Error generating face encoding: {e}")
        return {
            'success': False,
            'error': str(e)
        }


@shared_task
def update_session_statistics_task(session_id: int):
    """
    Update session statistics after attendance session
    
    Args:
        session_id: Session ID
        
    Returns:
        Updated statistics
    """
    try:
        session = ClassSession.query.get(session_id)
        if not session:
            return None
        
        # Calculate statistics
        stats = session.get_statistics()
        
        # Update session
        session.attendance_count = stats['present_count']
        db.session.commit()
        
        # Emit update
        socketio.emit('session_statistics_updated', {
            'session_id': session_id,
            'statistics': stats
        }, room=f'session_{session_id}')
        
        return stats
        
    except Exception as e:
        print(f"❌ Error updating session statistics: {e}")
        return None