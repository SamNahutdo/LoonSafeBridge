"""LoonSafe Bridge: one-file local Arduino serial + laptop shake detector."""

from __future__ import annotations

import hmac
import os
import secrets
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from functools import wraps
from typing import Callable, Optional

import cv2
import serial
from flask import Flask, Response, jsonify, make_response, request
from flask_cors import CORS
from serial.tools import list_ports


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


ACCESS_TOKEN = os.environ.get("LOONSAFE_API_TOKEN", "").strip() or secrets.token_urlsafe(32)
ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get(
        "LOONSAFE_ALLOWED_ORIGINS",
        "http://127.0.0.1:5500,http://localhost:5500",
    ).split(",")
    if origin.strip()
]
BAUD_RATE = 9600
MOTION_THRESHOLD = min(100.0, max(0.1, float(os.environ.get("LOONSAFE_MOTION_THRESHOLD", "18"))))
MOTION_PIXEL_THRESHOLD = 25
REQUIRED_FRAMES = max(1, int(os.environ.get("LOONSAFE_MOTION_FRAMES", "3")))
CAMERA_INDEX = int(os.environ.get("LOONSAFE_CAMERA_INDEX", "0"))


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
CORS(
    app,
    resources={r"/api/*": {"origins": ALLOWED_ORIGINS}},
    methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    supports_credentials=False,
    max_age=600,
)

_events = deque(maxlen=200)
_events_lock = threading.Lock()
_latest_event: Optional[dict] = None
_latest_event_lock = threading.Lock()


def add_event(category: str, title: str, details: str = "") -> None:
    row = {
        "id": secrets.token_hex(8),
        "category": category,
        "title": title,
        "details": details,
        "timestamp": utc_now(),
    }
    with _events_lock:
        _events.appendleft(row)


def get_events() -> list[dict]:
    with _events_lock:
        return list(_events)


class ArduinoPort:
    """The only owner of the USB or paired HC-05 Windows COM port."""

    LABELS = {"F": "OPEN command sent", "B": "CLOSE command sent", "S": "Motors stopped"}

    def __init__(self):
        self._lock = threading.RLock()
        self._serial: Optional[serial.Serial] = None
        self._mode: Optional[str] = None
        self._port: Optional[str] = None
        self._error: Optional[str] = None
        self._last_command = {"code": None, "label": "No command sent", "timestamp": None}

    @staticmethod
    def ports() -> list[dict]:
        return [
            {
                "device": port.device,
                "description": port.description or "Serial device",
                "manufacturer": port.manufacturer or "",
            }
            for port in list_ports.comports()
        ]

    def status(self) -> dict:
        with self._lock:
            connected = bool(self._serial and self._serial.is_open)
            return {
                "connected": connected,
                "mode": self._mode if connected else None,
                "port": self._port if connected else None,
                "device_name": "HC-05" if connected and self._mode == "bluetooth" else None,
                "baudrate": BAUD_RATE,
                "error": self._error,
            }

    def connect(self, mode: str, port: str, baudrate: int = BAUD_RATE) -> dict:
        mode = (mode or "").strip().lower()
        port = (port or "").strip()
        if mode not in {"usb", "bluetooth"}:
            raise ValueError("Select USB Serial or HC-05 Bluetooth Serial.")
        if not port:
            raise ValueError("Enter the Arduino or paired HC-05 COM port.")
        if int(baudrate) != BAUD_RATE:
            raise ValueError("The provided Arduino sketch uses 9600 baud.")

        with self._lock:
            self._close_unlocked(send_stop=True)
            try:
                self._serial = serial.Serial(
                    port=port,
                    baudrate=BAUD_RATE,
                    timeout=0.25,
                    write_timeout=1.0,
                )
                self._mode = mode
                self._port = port
                self._error = None
            except (serial.SerialException, OSError, ValueError) as exc:
                self._serial = None
                self._mode = None
                self._port = None
                self._error = str(exc)
                raise ConnectionError(f"Could not open {port}: {exc}") from exc
        add_event("connection", "Arduino connected", f"{mode} on {port} at {BAUD_RATE} baud.")
        return self.status()

    def disconnect(self) -> dict:
        with self._lock:
            old_mode, old_port = self._mode, self._port
            connected = self._close_unlocked(send_stop=True)
        if connected:
            add_event("connection", "Arduino disconnected", f"{old_mode} on {old_port} disconnected; stop was attempted.")
        return self.status()

    def send(self, command: str) -> dict:
        command = (command or "").strip().upper()
        if command not in self.LABELS:
            raise ValueError("Allowed commands are F (open), B (close), and S (stop). Do not send L or R: this sketch maps them to backward movement.")
        with self._lock:
            connection = self._serial
            if connection is None or not connection.is_open:
                self._error = "Arduino COM port is not connected."
                raise ConnectionError(self._error)
            try:
                written = connection.write(command.encode("ascii"))
                connection.flush()
                if written != 1:
                    raise serial.SerialTimeoutException("The serial command was not fully written.")
            except (serial.SerialException, OSError) as exc:
                self._error = f"Serial connection lost: {exc}"
                try:
                    connection.close()
                except Exception:
                    pass
                self._serial = None
                self._mode = None
                self._port = None
                raise ConnectionError(self._error) from exc
            self._error = None
            self._last_command = {"code": command, "label": self.LABELS[command], "timestamp": utc_now()}
            return dict(self._last_command)

    def last_command(self) -> dict:
        with self._lock:
            return dict(self._last_command)

    def _close_unlocked(self, send_stop: bool) -> bool:
        connection = self._serial
        if connection is None:
            return False
        connected = bool(connection.is_open)
        if connected and send_stop:
            try:
                if connection.write(b"S") == 1:
                    connection.flush()
                    self._last_command = {"code": "S", "label": self.LABELS["S"], "timestamp": utc_now()}
            except (serial.SerialException, OSError):
                pass
        try:
            connection.close()
        except (serial.SerialException, OSError):
            pass
        self._serial = None
        self._mode = None
        self._port = None
        return connected


class LaptopShakeDetector:
    """OpenCV frame-difference detector; its score is not seismic magnitude."""

    def __init__(self, on_shake: Callable[[dict], dict]):
        self._on_shake = on_shake
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._enabled = False
        self._camera_available = False
        self._camera_error: Optional[str] = None
        self._motion_score = 0.0
        self._detected = False
        self._armed = True
        self._rearm_pending = False
        self._quiet_frames = 0
        self._active_event_id: Optional[str] = None
        self._last_event: Optional[dict] = None

    def start(self) -> None:
        with self._lock:
            if self._enabled:
                return
            self._enabled = True
            self._camera_error = None
            self._stop.clear()
            self._thread = threading.Thread(target=self._run_guarded, name="loonsafe-opencv", daemon=True)
            self._thread.start()
        add_event("monitoring", "Laptop shake detection started", "OpenCV laptop camera movement detection is active.")

    def status(self) -> dict:
        with self._lock:
            return {
                "enabled": self._enabled,
                "camera_available": self._camera_available,
                "camera_error": self._camera_error,
                "motion_score": round(self._motion_score, 2),
                "threshold": MOTION_THRESHOLD,
                "detected": self._detected,
                "armed": self._armed,
                "rearm_pending": self._rearm_pending,
                "active_event_id": self._active_event_id,
            }

    def _run_guarded(self) -> None:
        try:
            self._run()
        except Exception as exc:
            with self._lock:
                self._enabled = False
                self._camera_available = False
                self._camera_error = f"OpenCV detector error: {exc}"
                self._stop.set()
            add_event("error", "Laptop shake detector failed", str(exc))
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _open_camera(self):
        if hasattr(cv2, "CAP_DSHOW"):
            camera = cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW)
            if camera.isOpened():
                camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 360)
                camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                return camera
            camera.release()
        camera = cv2.VideoCapture(CAMERA_INDEX)
        if not camera.isOpened():
            camera.release()
            return None
        camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 360)
        camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return camera

    def _run(self) -> None:
        camera = None
        previous_gray = None
        hits = 0
        while not self._stop.is_set():
            if camera is None or not camera.isOpened():
                try:
                    camera = self._open_camera()
                except Exception as exc:
                    camera = None
                    with self._lock:
                        self._camera_available = False
                        self._camera_error = f"Could not open webcam: {exc}"
                    self._stop.wait(2.0)
                    continue
                if camera is None:
                    with self._lock:
                        self._camera_available = False
                        self._camera_error = "Could not open the laptop webcam. Check Windows camera permissions or LOONSAFE_CAMERA_INDEX."
                    self._stop.wait(2.0)
                    continue
                with self._lock:
                    self._camera_available = True
                    self._camera_error = None
                previous_gray = None
                hits = 0

            try:
                ok, frame = camera.read()
                if not ok or frame is None:
                    camera.release()
                    camera = None
                    previous_gray = None
                    with self._lock:
                        self._camera_available = False
                        self._camera_error = "Webcam frame read failed; reconnecting."
                    self._stop.wait(0.5)
                    continue
                frame = cv2.resize(frame, (320, 240), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                gray = cv2.GaussianBlur(gray, (5, 5), 0)
                if previous_gray is None:
                    score = 0.0
                else:
                    difference = cv2.absdiff(previous_gray, gray)
                    _, changed = cv2.threshold(
                        difference,
                        MOTION_PIXEL_THRESHOLD,
                        255,
                        cv2.THRESH_BINARY,
                    )
                    total_pixels = changed.shape[0] * changed.shape[1]
                    score = (cv2.countNonZero(changed) / total_pixels) * 100.0
                previous_gray = gray
            except Exception as exc:
                camera.release()
                camera = None
                previous_gray = None
                with self._lock:
                    self._camera_available = False
                    self._camera_error = f"Webcam processing failed; reconnecting: {exc}"
                self._stop.wait(0.5)
                continue

            event = None
            became_armed = False
            with self._lock:
                self._motion_score = score
                if self._rearm_pending:
                    self._quiet_frames = self._quiet_frames + 1 if score < MOTION_THRESHOLD else 0
                    if self._quiet_frames >= 12:
                        self._rearm_pending = False
                        self._detected = False
                        self._armed = True
                        self._active_event_id = None
                        self._quiet_frames = 0
                        hits = 0
                        became_armed = True
                elif self._armed and score >= MOTION_THRESHOLD:
                    hits += 1
                    if hits >= REQUIRED_FRAMES:
                        self._detected = True
                        self._armed = False
                        self._rearm_pending = True
                        self._quiet_frames = 0
                        self._active_event_id = str(uuid.uuid4())
                        event = {
                            "id": self._active_event_id,
                            "detected_at": utc_now(),
                            "magnitude": round(score, 2),
                        }
                        hits = 0
                else:
                    hits = 0

            if became_armed:
                add_event("monitoring", "Shake detector ready", "Camera returned to a quiet baseline; the detector is ready for a new event.")
            if event:
                try:
                    result = self._on_shake(event)
                except Exception as exc:
                    result = {"sent": False, "error": str(exc)}
                event["auto_close"] = result
                with self._lock:
                    self._last_event = dict(event)
            self._stop.wait(0.1)

        if camera is not None:
            camera.release()
        with self._lock:
            self._camera_available = False
            if self._thread is threading.current_thread():
                self._thread = None

    def last_event(self) -> Optional[dict]:
        with self._lock:
            return dict(self._last_event) if self._last_event else None


arduino = ArduinoPort()


def on_shake(event: dict) -> dict:
    global _latest_event
    record = {
        "id": event["id"],
        "detected_at": event["detected_at"],
        "magnitude": event["magnitude"],
        "auto_close": {"sent": False, "error": None},
    }
    add_event("earthquake", "Laptop shake detected", f"Changed camera pixels: {event['magnitude']:.2f}%.")
    try:
        arduino.send("B")
        record["auto_close"] = {"sent": True, "error": None}
        add_event("command", "Automatic close command sent", "Arduino received B. No automatic open command will be sent.")
    except Exception as exc:
        record["auto_close"] = {"sent": False, "error": str(exc)}
        add_event("error", "Automatic close command failed", str(exc))
    with _latest_event_lock:
        _latest_event = dict(record)
    return dict(record["auto_close"])


detector = LaptopShakeDetector(on_shake)
add_event("system", "LoonSafe Bridge initialized", "Configure the Arduino COM port in the controller. Laptop shake detection starts when this Python file runs.")


def authorized(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        if request.method == "OPTIONS":
            return make_response("", 204)
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not supplied or not hmac.compare_digest(supplied, ACCESS_TOKEN):
            return jsonify({"error": "Unauthorized. Enter the local Python access token in the controller settings."}), 401
        return func(*args, **kwargs)
    return wrapped


def body_json() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def write_manual_command(code: str):
    command = arduino.send(code)
    title = {"F": "Manual open command", "B": "Manual close command", "S": "Manual stop command"}[code]
    add_event("command", title, f"Arduino received {code}.")
    return jsonify({"ok": True, "command": command})


@app.get("/api/status")
@authorized
def status():
    with _latest_event_lock:
        latest = dict(_latest_event) if _latest_event else None
    return jsonify({
        "ok": True,
        "connection": arduino.status(),
        "command": arduino.last_command(),
        "detector": detector.status(),
        "last_earthquake": latest,
        "events": get_events(),
    })


@app.get("/api/ports")
@authorized
def serial_ports():
    return jsonify({"ok": True, "ports": ArduinoPort.ports()})


@app.post("/api/connect")
@authorized
def connect():
    data = body_json()
    try:
        result = arduino.connect(data.get("mode", ""), data.get("port", ""), int(data.get("baudrate", BAUD_RATE)))
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    except ConnectionError as exc:
        add_event("error", "Arduino connection failed", str(exc))
        return jsonify({"error": str(exc)}), 503
    return jsonify({"ok": True, "connection": result})


@app.post("/api/disconnect")
@authorized
def disconnect():
    return jsonify({"ok": True, "connection": arduino.disconnect()})


@app.post("/api/command")
@authorized
def command():
    code = str(body_json().get("command", "")).strip().upper()
    if code not in {"F", "B", "S"}:
        return jsonify({"error": "Use F (open), B (close), or S (stop). L and R move backward in the supplied Arduino sketch."}), 400
    try:
        return write_manual_command(code)
    except ConnectionError as exc:
        add_event("error", "Arduino command failed", str(exc))
        return jsonify({"error": str(exc)}), 503


@app.post("/api/open")
@authorized
def open_bridge():
    try:
        return write_manual_command("F")
    except ConnectionError as exc:
        return jsonify({"error": str(exc)}), 503


@app.post("/api/close")
@authorized
def close_bridge():
    try:
        return write_manual_command("B")
    except ConnectionError as exc:
        return jsonify({"error": str(exc)}), 503


@app.post("/api/stop")
@authorized
def stop_bridge():
    try:
        return write_manual_command("S")
    except ConnectionError as exc:
        return jsonify({"error": str(exc)}), 503


@app.errorhandler(413)
def body_too_large(_error):
    return jsonify({"error": "Request body is too large."}), 413


if __name__ == "__main__":
    host = os.environ.get("LOONSAFE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("LOONSAFE_PORT", "8765"))
    startup_port = os.environ.get("LOONSAFE_SERIAL_PORT", "").strip()
    startup_mode = os.environ.get("LOONSAFE_SERIAL_MODE", "usb").strip().lower()
    if startup_port:
        try:
            arduino.connect(startup_mode, startup_port)
        except Exception as exc:
            add_event("error", "Startup serial connection failed", str(exc))
    detector.start()
    print("LOONSAFE BRIDGE local hardware service")
    print(f"Listening on http://{host}:{port}")
    if not os.environ.get("LOONSAFE_API_TOKEN", "").strip():
        print("Generated local access token (paste this into the website controller settings):")
        print(ACCESS_TOKEN)
    print(f"Allowed website origins: {', '.join(ALLOWED_ORIGINS)}")
    app.run(host=host, port=port, threaded=True, use_reloader=False)
