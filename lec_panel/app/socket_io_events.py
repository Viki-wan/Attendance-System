"""
Socket.IO Event Handlers for Real-time Face Recognition
Handles WebSocket communication for live attendance sessions
Implements Phase 6 requirements from Flask Migration Plan

This module is imported by app/__init__.py (_load_socket_events) BEFORE socketio.init_app,
so its handlers are registered on every server that create_app builds.

How a frame travels:
    browser --process_frame--> handle_process_frame --apply_async--> Redis --> Celery worker
    worker: process_frame_task --socketio.emit (through the shared message queue)-->
    this server --> browser room "session_<id>" (face_detection_overlay, attendance_marked, ...)
"""

from flask_socketio import emit, join_room, leave_room, disconnect
from flask import request, session
from flask_login import current_user
from app import socketio, db
from app.services.camera_service import CameraService
from app.services.face_recognition_service import FaceRecognitionService
from app.tasks.face_processing import (
    process_frame_task,
    mark_attendance_task,
    save_unknown_face_task,
    batch_process_frames_task
)
from app.models import ClassSession, Attendance, Student
from app.services.session_service import SessionService
from datetime import datetime
import logging
import time

logger = logging.getLogger(__name__)

# Initialize services
camera_service = CameraService()
session_service = SessionService()

# Active sessions tracking
active_sessions = {}  # session_id -> {user_id, room, socket_id, started_at, ...}

# A frame is a JPEG data URL of the 640x480 camera canvas (about 50 KB). Anything much
# larger is not a camera frame.
MAX_FRAME_CHARS = 3 * 1024 * 1024

# A queued frame that the worker has not started within this many seconds is dropped
# (live frames are worthless once they are old). The browser sends one frame at a time, so
# normally nothing waits; this only matters after a browser-side timeout. Recognition on a
# slow machine takes several seconds per frame, so it must be well above that.
FRAME_TASK_EXPIRES_SECONDS = 20

# How long the server waits for a task's result before giving up on delivering it, and how
# often it looks (a Redis GET each time)
TASK_RESULT_TIMEOUT_SECONDS = 25
TASK_RESULT_POLL_SECONDS = 0.1

# A worker that is still running an older face_processing.py rejects the keyword arguments
# this server sends (collect_events) with a TypeError. That is a deployment mismatch, not a
# bad frame, so it gets one clear message instead of a stream of identical errors.
STALE_WORKER_MESSAGE = ('The Celery worker is running an older version of the face recognition '
                        'code than this server. Stop every Celery worker and start it again '
                        '(start_celery.bat), then reload the live page.')
STALE_WORKER_REPEAT_SECONDS = 30
_last_stale_worker_report = 0.0


def _is_stale_worker_error(result):
    """True when a task failed because the worker's task does not accept our arguments"""
    return isinstance(result, TypeError) and 'unexpected keyword argument' in str(result)


# ==================== ACCESS CONTROL ====================

def _as_int(value):
    """Session ids arrive from the browser as numbers or numeric strings"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _authorize_session(session_id):
    """
    Who may drive a live session over the socket.

    The logged-in lecturer (from the login session, never from a value the
    browser sends) must be assigned to the session's class, which is the same
    rule as the owns_session decorator on the HTTP routes. Sessions generated
    from the timetable have created_by = the class's primary lecturer, so
    created_by is NOT used: SessionService._instructor_owns_session selects
    through class_instructors.

    Returns (session, None) or (None, error message).
    """
    if not current_user.is_authenticated or not getattr(current_user, 'instructor_id', None):
        return None, 'Authentication required'
    session_id = _as_int(session_id)
    if not session_id:
        return None, 'Session ID is required'
    session_obj = ClassSession.query.get(session_id)
    if not session_obj:
        return None, 'Session not found'
    if not session_service._instructor_owns_session(current_user.instructor_id, session_id):
        return None, 'Unauthorized: You are not assigned to this session'
    return session_obj, None


def _emit_to_room(event, data, room):
    """
    Deliver an event to the browsers of a room from this process. ignore_queue sends it
    straight to the sockets this server holds, without a round trip through Redis.
    """
    try:
        socketio.server.emit(event, data, to=room, namespace='/', ignore_queue=True)
    except TypeError:
        socketio.emit(event, data, to=room)


def _deliver_task_events(async_result, session_id):
    """
    Background thread: wait for a Celery task started with collect_events=True, then emit
    the events it returned (face_detection_overlay, student_recognized, attendance_marked,
    session_progress, ...) to the session's room.

    The worker does not emit: its result travels through Redis, which this server already
    reads, so no worker-to-server Socket.IO message is needed.
    """
    room = f'session_{session_id}'
    try:
        deadline = time.time() + TASK_RESULT_TIMEOUT_SECONDS
        while not async_result.ready():
            if time.time() > deadline:
                logger.warning(f"No result for task {async_result.id} (session {session_id}) "
                               f"after {TASK_RESULT_TIMEOUT_SECONDS}s; is the Celery worker running?")
                return
            time.sleep(TASK_RESULT_POLL_SECONDS)

        result = async_result.result
        if isinstance(result, dict):
            for item in result.get('events', []):
                _emit_to_room(item['event'], item['data'], item.get('room', room))
        else:
            global _last_stale_worker_report
            stale = _is_stale_worker_error(result)
            if stale:
                # Say it once per interval (frames arrive every 0.5 s), not on every frame
                if time.time() - _last_stale_worker_report >= STALE_WORKER_REPEAT_SECONDS:
                    _last_stale_worker_report = time.time()
                    logger.error(f"Task {async_result.id} failed: {result}. {STALE_WORKER_MESSAGE}")
                    _emit_to_room('recognition_error', {
                        'session_id': session_id,
                        'error': 'worker_out_of_date',
                        'message': STALE_WORKER_MESSAGE
                    }, room)
            else:
                logger.error(f"Task {async_result.id} failed: {result!r}")
            # Either way release the browser's frame gate so that it can send the next frame
            _emit_to_room('face_detection_overlay', {
                'session_id': session_id, 'faces': [],
                'error': 'worker_out_of_date' if stale else 'processing_failed'
            }, room)
    except Exception as exc:
        logger.error(f"Could not deliver the result of task {getattr(async_result, 'id', '?')}: {exc}",
                     exc_info=True)
        # Never leave the browser waiting in silence: release its frame gate and say why
        try:
            _emit_to_room('recognition_error', {
                'session_id': session_id,
                'error': 'result_unreadable',
                'message': f'Could not read the face recognition result: {exc}'
            }, room)
            _emit_to_room('face_detection_overlay', {
                'session_id': session_id, 'faces': [], 'error': 'result_unreadable'
            }, room)
        except Exception:
            pass
    finally:
        try:
            async_result.forget()       # remove the stored result from Redis
        except Exception:
            pass


def _camera_stats_payload(session_id):
    """
    Camera statistics of a session in a form Socket.IO can send.
    CameraService keeps started_at as a datetime, which JSON cannot carry (emitting it
    raised a TypeError), so it is converted here.
    """
    stats = camera_service.get_session_stats(session_id)
    if not stats:
        return None
    payload = dict(stats)
    started = payload.get('started_at')
    if isinstance(started, datetime):
        payload['started_at'] = started.isoformat()
    return payload


def _session_stats_payload(session_id):
    """
    Counts for the live page, in the keys its scripts read
    (present, late, absent, total_expected, attendance_rate). They come from
    SessionService.calculate_session_statistics: the roster is Class.students and
    Present + Late count as attended. The stored total_students / attendance_count are
    0 or stale on generated sessions and are not used.
    """
    stats = session_service.calculate_session_statistics(session_id) or {}
    return {
        'session_id': session_id,
        'total_expected': stats.get('total_expected', 0),
        'present': stats.get('present', 0),
        'late': stats.get('late', 0),
        'absent': stats.get('absent', 0),
        'attendance_rate': float(stats.get('attendance_rate', 0) or 0)
    }


# ==================== CONNECTION MANAGEMENT ====================

@socketio.on('connect')
def handle_connect():
    """Handle client connection (anonymous sockets are refused)"""
    if not current_user.is_authenticated:
        logger.warning(f"Socket connection refused (not logged in): {request.sid}")
        return False
    logger.info(f"Client connected: {request.sid}")
    emit('connection_response', {
        'status': 'connected',
        'session_id': request.sid,
        'timestamp': datetime.now().isoformat(),
        'server_version': '1.0.0'
    })


@socketio.on('disconnect')
def handle_disconnect():
    """Handle client disconnection - cleanup resources"""
    logger.info(f"Client disconnected: {request.sid}")

    # Clean up any active sessions for this client
    sessions_to_remove = []
    for session_id, info in active_sessions.items():
        if info.get('socket_id') == request.sid:
            sessions_to_remove.append(session_id)

    for session_id in sessions_to_remove:
        camera_service.unregister_session(session_id)
        del active_sessions[session_id]
        logger.info(f"Cleaned up session {session_id} on disconnect")

        # Notify room about disconnection
        emit('instructor_disconnected', {
            'session_id': session_id,
            'timestamp': datetime.now().isoformat()
        }, room=f'session_{session_id}')


@socketio.on('test_connection')
def handle_test_connection():
    """Test WebSocket connection"""
    emit('connection_test_response', {
        'status': 'success',
        'message': 'WebSocket connection is working',
        'timestamp': datetime.now().isoformat(),
        'latency': 0  # Client should calculate round-trip
    })


# ==================== SESSION MANAGEMENT ====================

@socketio.on('join_session')
def handle_join_session(data):
    """
    Join an attendance session room
    Real-Time Event: Establish WebSocket connection for session

    Expected data:
        session_id: Attendance session ID
        user_id: ignored (the logged-in lecturer is used)
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        # Access: the logged-in lecturer must be assigned to this session's class
        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        # Frames are only accepted while the session is ongoing
        if session_obj.status != 'ongoing':
            emit('error', {'message': 'Session is not ongoing'})
            return

        user_id = current_user.instructor_id

        # Join Socket.IO room
        room = f'session_{session_id}'
        join_room(room)

        # Register camera session
        camera_service.register_session(session_id, user_id)

        # Initial counts from the roster, not from the stored total_students column
        stats = _session_stats_payload(session_id)

        # Track active session
        active_sessions[session_id] = {
            'user_id': user_id,
            'room': room,
            'socket_id': request.sid,
            'started_at': datetime.now(),
            'class_id': session_obj.class_id,
            'total_students': stats['total_expected'],
            'present_count': stats['present'],
            'last_heartbeat': datetime.now()
        }

        logger.info(f"User {user_id} joined session {session_id}")

        emit('joined_session', {
            'session_id': session_id,
            'room': room,
            'status': session_obj.status,
            'class_id': session_obj.class_id,
            'total_students': stats['total_expected'],
            'present_count': stats['present'],
            'message': 'Successfully joined session'
        })

        # Broadcast to room that instructor joined
        emit('instructor_joined', {
            'user_id': user_id,
            'timestamp': datetime.now().isoformat()
        }, room=room, skip_sid=request.sid)

    except Exception as e:
        logger.error(f"Error joining session: {e}")
        emit('error', {'message': f'Failed to join session: {str(e)}'})


@socketio.on('leave_session')
def handle_leave_session(data):
    """
    Leave an attendance session room
    Real-Time Event: Disconnect from session

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        room = f'session_{session_id}'
        leave_room(room)

        # Get final stats before cleanup
        stats = _camera_stats_payload(session_id)

        # Unregister camera session
        camera_service.unregister_session(session_id)

        # Remove from active sessions
        if session_id in active_sessions:
            del active_sessions[session_id]

        logger.info(f"Session {session_id} left by {request.sid}")

        emit('left_session', {
            'session_id': session_id,
            'final_stats': stats,
            'message': 'Successfully left session'
        })

        # Broadcast to room
        emit('instructor_left', {
            'timestamp': datetime.now().isoformat()
        }, room=room)

    except Exception as e:
        logger.error(f"Error leaving session: {e}")
        emit('error', {'message': f'Failed to leave session: {str(e)}'})


# ==================== FACE RECOGNITION PROCESSING ====================

@socketio.on('process_frame')
def handle_process_frame(data):
    """
    Queue a frame for face recognition.

    The frame is decoded and checked inside the Celery task (once), not here. The task
    answers with one face_detection_overlay event per frame, also when it has to reject
    the frame, which is what lets the browser send the next one.

    Expected data:
        session_id: Attendance session ID (the socket must have joined it)
        frame_data: Base64 JPEG data URL
        timestamp: Client timestamp
        frame_number: Sequential frame number
    """
    data = data or {}
    frame_number = data.get('frame_number', 0)
    try:
        session_id = _as_int(data.get('session_id'))
        frame_data = data.get('frame_data')

        if not session_id or not isinstance(frame_data, str) or not frame_data:
            emit('frame_error', {
                'error': 'bad_request',
                'message': 'Session ID and frame data are required',
                'frame_number': frame_number
            })
            return

        if len(frame_data) > MAX_FRAME_CHARS:
            emit('frame_error', {
                'error': 'frame_too_large',
                'message': 'Frame is too large',
                'frame_number': frame_number
            })
            return

        # Only the socket that joined the session, and only its lecturer, may send frames
        session_info = active_sessions.get(session_id)
        if (not session_info
                or session_info.get('socket_id') != request.sid
                or session_info.get('user_id') != getattr(current_user, 'instructor_id', None)):
            emit('frame_error', {
                'error': 'not_joined',
                'message': 'Session not active. Please join session first.',
                'frame_number': frame_number
            })
            return

        # A session that has been ended (or never started) must not receive marks
        current = ClassSession.query.get(session_id)
        if not current or current.status != 'ongoing':
            active_sessions.pop(session_id, None)
            emit('frame_error', {
                'error': 'not_ongoing',
                'message': 'Session is not ongoing',
                'frame_number': frame_number
            })
            return

        class_id = session_info.get('class_id')

        if frame_number % 10 == 0:
            logger.info(f"Frame #{frame_number} for session {session_id}, class {class_id}")

        # Submit to Celery. expires drops a frame the worker could not start in time.
        task = process_frame_task.apply_async(
            args=[session_id, frame_data, class_id],
            kwargs={'collect_events': True},
            expires=FRAME_TASK_EXPIRES_SECONDS
        )
        # The result (with the events) is read here and emitted to the browsers by this server
        socketio.start_background_task(_deliver_task_events, task, session_id)

        # Acknowledge frame received
        emit('frame_processing', {
            'task_id': task.id,
            'status': 'queued',
            'frame_number': frame_number,
            'server_timestamp': datetime.now().isoformat()
        })

    except Exception as e:
        logger.error(f"Error processing frame: {e}")
        emit('frame_error', {
            'message': f'Frame processing failed: {str(e)}',
            'frame_number': frame_number
        })


@socketio.on('batch_process_frames')
def handle_batch_process(data):
    """
    Process multiple frames in batch for efficiency
    Real-Time Event: Batch frame processing

    Expected data:
        session_id: Attendance session ID
        frames: List of base64 encoded frames
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))
        frames_data = data.get('frames', [])

        if not session_id or not frames_data or not isinstance(frames_data, list):
            emit('error', {'message': 'Session ID and frames are required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return
        if session_obj.status != 'ongoing':
            emit('error', {'message': 'Session is not ongoing'})
            return

        session_info = active_sessions.get(session_id)
        if not session_info or session_info.get('socket_id') != request.sid:
            emit('error', {'message': 'Session not active'})
            return

        class_id = session_info.get('class_id')

        # Submit batch task
        task = batch_process_frames_task.apply_async(
            args=[session_id, frames_data, class_id],
            countdown=0
        )

        emit('batch_processing', {
            'task_id': task.id,
            'frame_count': len(frames_data),
            'status': 'queued'
        })

    except Exception as e:
        logger.error(f"Error in batch processing: {e}")
        emit('error', {'message': f'Batch processing failed: {str(e)}'})


# ==================== RECOGNITION CONTROL ====================

@socketio.on('start_recognition')
def handle_start_recognition(data):
    """
    Start face recognition for a session.

    The session itself is started from the session page (status 'ongoing');
    this only switches the camera/recognition on and never changes the
    session's status.

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        if session_obj.status != 'ongoing':
            emit('error', {'message': 'Session is not ongoing. Start it from the session page first.'})
            return

        room = f'session_{session_id}'

        logger.info(f"Recognition started for session {session_id}")

        emit('recognition_started', {
            'session_id': session_id,
            'status': 'active',
            'timestamp': datetime.now().isoformat()
        })

        # Broadcast to all in room (for multiple viewers)
        emit('session_status_changed', {
            'session_id': session_id,
            'status': session_obj.status,
            'message': 'Face recognition is now active'
        }, room=room)

    except Exception as e:
        logger.error(f"Error starting recognition: {e}")
        emit('error', {'message': f'Failed to start recognition: {str(e)}'})


@socketio.on('stop_recognition')
def handle_stop_recognition(data):
    """
    Stop face recognition for a session.

    This only stops recognition. It does NOT end the session: ending (absent
    students, late threshold, attendance_count) is done by the End Session
    button through SessionService.end_session.

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        stats = _session_stats_payload(session_id)

        room = f'session_{session_id}'

        logger.info(f"Recognition stopped for session {session_id}")

        final_stats = {
            'total_students': stats['total_expected'],
            'present': stats['present'],
            'late': stats['late'],
            'absent': stats['absent'],
            'attendance_rate': stats['attendance_rate'],
            'camera_stats': _camera_stats_payload(session_id)
        }

        emit('recognition_stopped', {
            'session_id': session_id,
            'status': 'stopped',
            'statistics': final_stats,
            'timestamp': datetime.now().isoformat()
        })

        # Broadcast to all in room; the session status itself is unchanged
        emit('session_status_changed', {
            'session_id': session_id,
            'status': session_obj.status,
            'statistics': final_stats,
            'message': 'Face recognition stopped'
        }, room=room)

    except Exception as e:
        logger.error(f"Error stopping recognition: {e}")
        emit('error', {'message': f'Failed to stop recognition: {str(e)}'})


@socketio.on('pause_recognition')
def handle_pause_recognition(data):
    """
    Pause face recognition temporarily (a notification only).

    It used to set the session's status to 'paused' for any logged-in user. A lecturer's
    pause is a browser-side matter (the page stops sending frames) and 'paused' is not a
    session status, so nothing is written here; the lecturer must own the session.

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        room = f'session_{session_id}'

        emit('recognition_paused', {
            'session_id': session_id,
            'status': 'paused',
            'timestamp': datetime.now().isoformat()
        })

        emit('session_status_changed', {
            'session_id': session_id,
            'status': session_obj.status,
            'message': 'Recognition paused'
        }, room=room)

    except Exception as e:
        logger.error(f"Error pausing recognition: {e}")
        emit('error', {'message': f'Failed to pause recognition: {str(e)}'})


# ==================== ATTENDANCE MANAGEMENT ====================

@socketio.on('mark_attendance_manual')
def handle_manual_attendance(data):
    """
    Manually mark attendance (fallback/correction)
    Real-Time Event: Manual attendance entry

    Expected data:
        session_id: Attendance session ID
        student_id: Student ID
        reason: Reason for manual marking
        status: 'Present', 'Late', 'Excused'
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))
        student_id = data.get('student_id')
        reason = data.get('reason', 'manual_entry')

        if not session_id or not student_id:
            emit('error', {'message': 'Session ID and Student ID are required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return
        if session_obj.status != 'ongoing':
            emit('error', {'message': 'Attendance can only be marked while the session is ongoing'})
            return

        # Check if already marked (an Absent row, created when the session started, is not
        # "marked": the task turns it into Present)
        existing = Attendance.query.filter_by(
            session_id=session_id,
            student_id=student_id
        ).first()

        if existing and existing.status != Attendance.STATUS_ABSENT:
            emit('attendance_error', {
                'message': 'Attendance already marked for this student',
                'student_id': student_id,
                'existing_status': existing.status
            })
            return

        # Submit to Celery (the task checks that the student is on this class's roster)
        task = mark_attendance_task.apply_async(
            args=[session_id, student_id, 1.0, Attendance.METHOD_MANUAL],
            kwargs={'collect_events': True},
            countdown=0
        )
        socketio.start_background_task(_deliver_task_events, task, session_id)

        logger.info(f"Manual attendance queued: {student_id} in session {session_id}")

        emit('attendance_processing', {
            'student_id': student_id,
            'method': 'manual',
            'reason': reason,
            'task_id': task.id
        })

    except Exception as e:
        logger.error(f"Error marking manual attendance: {e}")
        emit('error', {'message': f'Failed to mark attendance: {str(e)}'})


@socketio.on('correct_attendance')
def handle_correct_attendance(data):
    """
    Corrections are NOT made over the socket.

    They go through the Correct Attendance page (SessionService.correct_attendance),
    which enforces ownership, the correction window, the required reason and the
    recomputed attendance_count. This event used to change any attendance row
    with none of those checks.
    """
    emit('error', {'message': 'Corrections are made from the Correct Attendance page.'})


# ==================== SESSION STATISTICS ====================

@socketio.on('request_session_stats')
def handle_stats_request(data):
    """
    Request current session statistics
    Real-Time Event: Stats update request

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        stats = _session_stats_payload(session_id)
        stats.update({
            'status': session_obj.status,
            'camera_stats': _camera_stats_payload(session_id),
            'timestamp': datetime.now().isoformat()
        })

        emit('session_stats', stats)

    except Exception as e:
        logger.error(f"Error getting stats: {e}")
        emit('error', {'message': f'Failed to get statistics: {str(e)}'})


@socketio.on('subscribe_progress')
def handle_subscribe_progress(data):
    """
    Subscribe to session progress updates
    Real-Time Event: Progress tracking subscription

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        # Join progress room
        room = f'progress_{session_id}'
        join_room(room)

        emit('progress_subscribed', {
            'session_id': session_id,
            'message': 'Subscribed to progress updates'
        })

    except Exception as e:
        logger.error(f"Error subscribing to progress: {e}")
        emit('error', {'message': f'Failed to subscribe: {str(e)}'})


# ==================== CAMERA CONTROL ====================

@socketio.on('camera_status')
def handle_camera_status(data):
    """
    Report camera status from client
    Real-Time Event: Camera health monitoring

    Expected data:
        session_id: Attendance session ID
        status: 'active', 'inactive', 'error'
        fps: Current FPS
        resolution: Current resolution
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))
        status = data.get('status')
        fps = data.get('fps', 0)
        resolution = data.get('resolution', {})

        if not session_id:
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        # Update session info
        if session_id in active_sessions:
            active_sessions[session_id].update({
                'camera_status': status,
                'camera_fps': fps,
                'camera_resolution': resolution,
                'last_camera_update': datetime.now()
            })

        # Broadcast camera status
        room = f'session_{session_id}'
        emit('camera_status_update', {
            'session_id': session_id,
            'status': status,
            'fps': fps,
            'resolution': resolution
        }, room=room, include_self=False)

    except Exception as e:
        logger.error(f"Error handling camera status: {e}")


@socketio.on('unknown_face_detected')
def handle_unknown_face(data):
    """
    A client-sent unknown-face report.

    Unknown faces are NOT stored through live recognition: the lecturer sees them as a
    red box and nothing is written to disk or to the database. This event used to hand a
    browser-supplied frame to save_unknown_face_task. It is now accepted and ignored (the
    lecturer must own the session); whether unknown faces should ever be kept (the unread
    save_unknown_faces setting) is a separate decision.

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))
        if not session_id:
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        logger.debug(f"Unknown face report for session {session_id} ignored (not stored)")

    except Exception as e:
        logger.error(f"Error handling unknown face: {e}")


# ==================== UTILITY HANDLERS ====================

@socketio.on('session_heartbeat')
def handle_heartbeat(data):
    """
    Keep-alive heartbeat from client
    Real-Time Event: Connection health check

    Expected data:
        session_id: Attendance session ID
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))
        info = active_sessions.get(session_id) if session_id else None

        if info and info.get('socket_id') == request.sid:
            info['last_heartbeat'] = datetime.now()
            emit('heartbeat_ack', {
                'timestamp': datetime.now().isoformat()
            })

    except Exception as e:
        logger.error(f"Error handling heartbeat: {e}")


@socketio.on('get_student_list')
def handle_get_students(data):
    """
    Get the roster of a session's class (course + year, as Class.students)
    Real-Time Event: Student roster request

    Expected data:
        session_id: Attendance session ID (the lecturer must own it)
    """
    try:
        data = data or {}
        session_id = _as_int(data.get('session_id'))

        if not session_id:
            emit('error', {'message': 'Session ID is required'})
            return

        session_obj, error = _authorize_session(session_id)
        if error:
            emit('error', {'message': error})
            return

        from app.models.class_model import Class
        class_obj = Class.query.get(session_obj.class_id)

        if not class_obj:
            emit('error', {'message': 'Class not found'})
            return

        students = class_obj.students
        if hasattr(students, 'all'):
            students = students.all()

        student_list = [{
            'student_id': s.student_id,
            'name': f"{s.fname} {s.lname}",
            'has_face_encoding': s.face_encoding is not None,
            'photo_url': s.face_only_path if s.face_only_path else None
        } for s in students if getattr(s, 'is_active', True)]

        emit('student_list', {
            'class_id': session_obj.class_id,
            'students': student_list,
            'total': len(student_list)
        })

    except Exception as e:
        logger.error(f"Error getting student list: {e}")
        emit('error', {'message': f'Failed to get students: {str(e)}'})


@socketio.on('get_active_sessions')
def handle_get_active_sessions():
    """
    Get the live sessions of the logged-in lecturer (not of everybody)
    Real-Time Event: Active session monitoring
    """
    try:
        instructor_id = getattr(current_user, 'instructor_id', None)
        if not current_user.is_authenticated or not instructor_id:
            emit('error', {'message': 'Authentication required'})
            return

        sessions_info = []
        for session_id, info in active_sessions.items():
            if info.get('user_id') != instructor_id:
                continue
            session_obj = ClassSession.query.get(session_id)
            if session_obj:
                sessions_info.append({
                    'session_id': session_id,
                    'class_id': info['class_id'],
                    'user_id': info['user_id'],
                    'status': session_obj.status,
                    'duration': (datetime.now() - info['started_at']).total_seconds(),
                    'present_count': info.get('present_count', 0),
                    'total_students': info.get('total_students', 0)
                })

        emit('active_sessions_list', {
            'sessions': sessions_info,
            'total': len(sessions_info)
        })

    except Exception as e:
        logger.error(f"Error getting active sessions: {e}")
        emit('error', {'message': f'Failed to get active sessions: {str(e)}'})


# ==================== ERROR HANDLING ====================

@socketio.on_error_default
def default_error_handler(e):
    """Handle Socket.IO errors"""
    logger.error(f"Socket.IO error: {e}")
    emit('error', {
        'message': 'An error occurred',
        'details': str(e),
        'timestamp': datetime.now().isoformat()
    })


# ==================== BROADCAST HELPERS ====================
# These are called from Celery tasks, not directly from clients

def broadcast_student_recognized(session_id, student_data):
    """Broadcast when a student is recognized (called from Celery)"""
    socketio.emit('student_recognized', student_data, room=f'session_{session_id}')


def broadcast_attendance_marked(session_id, attendance_data):
    """Broadcast when attendance is marked (called from Celery)"""
    socketio.emit('attendance_marked', attendance_data, room=f'session_{session_id}')


def broadcast_session_progress(session_id, progress_data):
    """Broadcast session progress updates (called from Celery)"""
    socketio.emit('session_progress', progress_data, room=f'session_{session_id}')
    socketio.emit('session_progress', progress_data, room=f'progress_{session_id}')