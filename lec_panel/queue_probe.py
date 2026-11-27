"""
Probe for the path  Celery worker -> Redis -> Flask server -> browser.

Run from the lec_panel folder, with the venv active, Redis running and the Flask
server running (python run.py). Two modes:

  python queue_probe.py watch
      Listens on the Socket.IO channel in Redis and prints every message that anybody
      publishes (event name, room, number of faces). Start it, then start recognition on
      the live page. If lines appear, the worker IS publishing.

  python queue_probe.py emit 5150
      Publishes a fake face_detection_overlay (one matched, one unknown face) to the room
      of session 5150 ten times, one per second, the same way the worker does. Open the
      live page of that session first and click Start. If a green and a red box appear,
      the Flask server and the browser are fine.

Nothing here touches the database.
"""

import pickle
import sys
import time

REDIS_URL = 'redis://127.0.0.1:6379/0'
CHANNEL = 'flask-socketio'


def watch():
    import redis
    client = redis.Redis.from_url(REDIS_URL)
    pubsub = client.pubsub()
    pubsub.subscribe(CHANNEL)
    print(f'Watching channel "{CHANNEL}" on {REDIS_URL} (Ctrl+C to stop)...')
    count = 0
    for message in pubsub.listen():
        if message.get('type') != 'message':
            continue
        count += 1
        try:
            # python-socketio publishes a pickled dict; this is Redis on your own machine
            data = pickle.loads(message['data'])
            payload = data.get('data')
            faces = len(payload.get('faces', [])) if isinstance(payload, dict) and 'faces' in payload else '-'
            print(f"#{count} {time.strftime('%H:%M:%S')} event={data.get('event')} "
                  f"room={data.get('room')} faces={faces} method={data.get('method')}")
        except Exception as exc:
            print(f'#{count} message received but could not be read: {exc}')


def emit(session_id):
    from flask_socketio import SocketIO
    sio = SocketIO(message_queue=REDIS_URL, channel=CHANNEL)   # write-only emitter, like the worker
    room = f'session_{session_id}'
    payload = {
        'session_id': int(session_id),
        'frame_width': 640,
        'frame_height': 480,
        'faces': [
            {'bbox': {'x': 0.20, 'y': 0.20, 'width': 0.25, 'height': 0.40},
             'recognized': True, 'student_id': 'S00/00000/00', 'name': 'Probe Student', 'confidence': 0.91},
            {'bbox': {'x': 0.60, 'y': 0.25, 'width': 0.22, 'height': 0.35},
             'recognized': False},
        ],
    }
    print(f'Publishing 10 test overlays to room {room} ...')
    for i in range(10):
        sio.emit('face_detection_overlay', payload, to=room)
        print(f'  sent {i + 1}/10')
        time.sleep(1)
    print('Done. A green box (S00/00000/00 Probe Student) and a red "Unknown" box should have appeared.')


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == 'watch':
        watch()
    elif len(sys.argv) >= 3 and sys.argv[1] == 'emit':
        emit(sys.argv[2])
    else:
        print(__doc__)