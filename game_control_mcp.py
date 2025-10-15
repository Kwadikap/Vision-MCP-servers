# game_control_mcp.py
# Windows 11 MCP server for local game control + capture (WGC + DXGI).
from __future__ import annotations
import asyncio, time, base64, io, ctypes, ctypes.wintypes as wt
from typing import List, Optional, Dict, Any, Tuple
import threading

from mcp.server.fastmcp import FastMCP
import pygetwindow as gw
from PIL import Image
import numpy as np
import cv2
import dxcam

# ---- optional WGC backend ----
try:
    from wgc_capture import WgcGrabber
    _has_wgc = True
except Exception:
    WgcGrabber = None
    _has_wgc = False

app = FastMCP("game-control")

# ---- Safety / policy ----
ALLOWED_WINDOWS: List[str] = []
MAX_EVENTS_PER_SEC = 120
_last_tick = 0.0

def _rate_limit(hz: int = MAX_EVENTS_PER_SEC):
    global _last_tick
    now = time.time()
    min_dt = 1.0 / hz
    if now - _last_tick < min_dt:
        time.sleep(min_dt - (now - _last_tick))
    _last_tick = time.time()

def _active_window_title() -> str:
    try: 
        w = gw.getActiveWindow()
        return w.title if w else ""
    except Exception:
        return ""

def _is_allowed() -> bool:
    if not ALLOWED_WINDOWS:
        return False
    title = (_active_window_title() or "").lower()
    return any(s.lower() in title for s in ALLOWED_WINDOWS)

# ---- Window helpers ----
@app.tool("set_allowlist", "Set allowed window title substrings; input only fires when a matching window is focused.")
def set_allowlist(titles: List[str]) -> Dict[str, Any]:
    ALLOWED_WINDOWS[:] = [t for t in titles if t]
    return {"ok": True, "allowlist": ALLOWED_WINDOWS}

@app.tool("focus_window", "Focus a window by title substring.")
def focus_window(title_substring: str) -> Dict[str, Any]:
    cands = [w for w in gw.getAllWindows() if title_substring.lower() in (w.title or "").lower()]
    if not cands:
        return {"ok": False, "reason": "No matching window"}
    w = cands[0]
    try:
        w.activate(); time.sleep(0.1)
        return {"ok": True, "focused": w.title}
    except Exception as e:
        return {"ok": False, "reason": f"{type(e).__name__}: {e}"}

@app.tool("get_active_window", "Return the active window title.")
def get_active_window() -> Dict[str, Any]:
    return {"title": _active_window_title()}

@app.tool("get_window_bounds", "Return x,y,w,h for the first window whose title contains substring.")
def get_window_bounds(title_substring: str) -> Dict[str, Any]:
    for w in gw.getAllWindows():
        t = (w.title or "")
        if title_substring.lower() in t.lower():
            return {"ok": True, "title": t, "x": w.left, "y": w.top, "w": w.width, "h": w.height}
    return {"ok": False, "reason": "No matching window"}

# ---- Keyboard/Mouse via Win32 SendInput ----
user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_KEYUP    = 0x0002

MOUSEEVENTF_MOVE      = 0x0001
MOUSEEVENTF_LEFTDOWN  = 0x0002
MOUSEEVENTF_LEFTUP    = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP   = 0x0010
MOUSEEVENTF_MIDDLEDOWN= 0x0020
MOUSEEVENTF_MIDDLEUP  = 0x0040
MOUSEEVENTF_WHEEL     = 0x0800

class MOUSEINPUT(ctypes.Structure):
    _fields_ = (("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", wt.ULONG_PTR))

class KEYBDINPUT(ctypes.Structure):
    _fields_ = (("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", wt.ULONG_PTR))

class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD))

class INPUT_UNION(ctypes.Union):
    _fields_ = (("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT))

class INPUT(ctypes.Structure):
    _fields_ = (("type", wt.DWORD), ("union", INPUT_UNION))

def _send_input(inputs: list[INPUT]) -> int:
    arr = (INPUT * len(inputs))(*inputs)
    return user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))

SCAN = {
    "w": 0x11, "a": 0x1E, "s": 0x1F, "d": 0x20,
    "space": 0x39, "enter": 0x1C, "esc": 0x01,
    "left": 0x4B, "right": 0x4D, "up": 0x48, "down": 0x50,
    "e": 0x12, "q": 0x10, "f": 0x21, "r": 0x13, "shift": 0x2A, "ctrl": 0x1D, "alt": 0x38,
}

def _key_event(scan: int, up: bool=False) -> INPUT:
    flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)
    return INPUT(type=INPUT_KEYBOARD, union=INPUT_UNION(ki=KEYBDINPUT(0, scan, flags, 0, None)))

def _mouse_move(dx: int, dy: int) -> INPUT:
    return INPUT(type=INPUT_MOUSE, union=INPUT_UNION(mi=MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, None)))

def _mouse_wheel(delta: int) -> INPUT:
    return INPUT(type=INPUT_MOUSE, union=INPUT_UNION(mi=MOUSEINPUT(0, 0, delta, MOUSEEVENTF_WHEEL, 0, None)))

def _resolve_scan(key: str) -> Optional[int]:
    k = key.lower()
    if len(k) == 1 and 'a' <= k <= 'z':
        return SCAN.get(k)
    return SCAN.get(k)

@app.tool("key_tap", "Tap a key by name (e.g., 'w','space','esc').")
def key_tap(key: str, hold_ms: int = 30) -> Dict[str, Any]:
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    sc = _resolve_scan(key)
    if sc is None: return {"ok": False, "reason": f"Unknown key: {key}"}
    _send_input([_key_event(sc, False)]); _rate_limit()
    time.sleep(max(0, hold_ms)/1000.0)
    _send_input([_key_event(sc, True)]); _rate_limit()
    return {"ok": True}

@app.tool("key_down", "Hold a key down until key_up.")
def key_down(key: str) -> Dict[str, Any]:
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    sc = _resolve_scan(key)
    if sc is None: return {"ok": False, "reason": f"Unknown key: {key}"}
    _send_input([_key_event(sc, False)]); _rate_limit()
    return {"ok": True}

@app.tool("key_up", "Release a key previously held with key_down.")
def key_up(key: str) -> Dict[str, Any]:
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    sc = _resolve_scan(key)
    if sc is None: return {"ok": False, "reason": f"Unknown key: {key}"}
    _send_input([_key_event(sc, True)]); _rate_limit()
    return {"ok": True}

@app.tool("mouse_move_rel", "Move mouse by relative dx, dy.")
def mouse_move_rel(dx: int, dy: int) -> Dict[str, Any]:
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    _send_input([_mouse_move(dx, dy)]); _rate_limit(240)
    return {"ok": True}

@app.tool("mouse_click", "Click mouse: button left|right|middle, count.")
def mouse_click(button: str = "left", count: int = 1) -> Dict[str, Any]:
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    flags = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}.get(button, (0x0002,0x0004))
    for _ in range(max(1,count)):
        _send_input([INPUT(type=0, union=INPUT_UNION(mi=MOUSEINPUT(0,0,0,flags[0],0,None)))])
        _rate_limit()
        _send_input([INPUT(type=0, union=INPUT_UNION(mi=MOUSEINPUT(0,0,0,flags[1],0,None)))])
        _rate_limit()
    return {"ok": True}

@app.tool("mouse_wheel", "Vertical scroll (positive=up/away, negative=down/towards).")
def mouse_wheel(delta: int) -> Dict[str, Any]:
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    _send_input([_mouse_wheel(int(delta))]); _rate_limit()
    return {"ok": True}

# ---- Virtual Gamepad (ViGEm) ----
try:
    import vgamepad as vg
    _pad: Optional[vg.VX360Gamepad] = None
except Exception:
    vg = None
    _pad = None

def _ensure_pad():
    if vg is None: return False, "vgamepad not installed"
    global _pad
    if _pad is None:
        _pad = vg.VX360Gamepad(); time.sleep(0.1)
    return True, "ok"

@app.tool("gamepad_connect", "Create/connect a virtual Xbox controller (ViGEm).")
def gamepad_connect() -> Dict[str, Any]:
    ok, msg = _ensure_pad()
    return {"ok": ok, "reason": None if ok else msg}

@app.tool("gamepad_disconnect", "Disconnect the virtual gamepad.")
def gamepad_disconnect() -> Dict[str, Any]:
    global _pad
    if _pad is not None:
        try: _pad.reset(); _pad.update()
        except Exception: pass
        _pad = None
    return {"ok": True}

@app.tool("gamepad_set_axes", "Set left/right sticks. Range -32768..32767.")
def gamepad_set_axes(lx: int, ly: int, rx: int, ry: int) -> Dict[str, Any]:
    if _pad is None: return {"ok": False, "reason": "gamepad not connected"}
    _pad.left_joystick(x_value=int(lx), y_value=int(ly))
    _pad.right_joystick(x_value=int(rx), y_value=int(ry))
    _pad.update(); _rate_limit(240)
    return {"ok": True}

@app.tool("gamepad_press", "Press a gamepad button (A,B,X,Y,LB,RB,START,BACK,LS,RS).")
def gamepad_press(button: str) -> Dict[str, Any]:
    if _pad is None: return {"ok": False, "reason": "gamepad not connected"}
    mapping = {
        "A": vg.XUSB_BUTTON.XUSB_GAMEPAD_A, "B": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
        "X": vg.XUSB_BUTTON.XUSB_GAMEPAD_X, "Y": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
        "LB": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER, "RB": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "START": vg.XUSB_BUTTON.XUSB_GAMEPAD_START, "BACK": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
        "LS": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB, "RS": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB
    }
    btn = mapping.get(button.upper())
    if not btn: return {"ok": False, "reason": f"Unknown button: {button}"}
    _pad.press_button(btn); _pad.update(); _rate_limit()
    return {"ok": True}

@app.tool("gamepad_release", "Release a gamepad button.")
def gamepad_release(button: str) -> Dict[str, Any]:
    if _pad is None: return {"ok": False, "reason": "gamepad not connected"}
    mapping = {
        "A": vg.XUSB_BUTTON.XUSB_GAMEPAD_A, "B": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
        "X": vg.XUSB_BUTTON.XUSB_GAMEPAD_X, "Y": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
        "LB": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER, "RB": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "START": vg.XUSB_BUTTON.XUSB_GAMEPAD_START, "BACK": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
        "LS": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB, "RS": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB
    }
    btn = mapping.get(button.upper())
    if not btn: return {"ok": False, "reason": f"Unknown button: {button}"}
    _pad.release_button(btn); _pad.update(); _rate_limit()
    return {"ok": True}

@app.tool("gamepad_rumble", "Rumble the gamepad. 0..65535, duration_ms.")
def gamepad_rumble(left_motor: int = 0, right_motor: int = 0, duration_ms: int = 120) -> Dict[str, Any]:
    if _pad is None: return {"ok": False, "reason": "gamepad not connected"}
    _pad.set_vibration(left_motor=int(left_motor), right_motor=int(right_motor)); _pad.update()
    time.sleep(max(0, duration_ms)/1000.0)
    _pad.set_vibration(0,0); _pad.update()
    return {"ok": True}

# ---- Capture backends: WGC & DXGI ----
_cam = dxcam.create(output_idx=0, output_color="RGB")
_wgc: Optional[WgcGrabber] = None
_wgc_region_hint: Optional[Tuple[int,int,int,int]] = None

@app.tool("wgc_start", "Start Windows Graphics Capture for a window (title substring). Returns window bounds.")
def wgc_start(title_substring: str) -> Dict[str, Any]:
    global _wgc
    if not _has_wgc:
        return {"ok": False, "reason": "winrt/WGC not available (install winrt/comtypes/pywin32)"}
    if _wgc is not None:
        return {"ok": True, "note": "already started"}
    grab = WgcGrabber()
    try:
        x,y,w,h = grab.start_from_window_title(title_substring)
        _wgc = grab
        return {"ok": True, "x":x, "y":y, "w":w, "h":h}
    except Exception as e:
        return {"ok": False, "reason": f"{type(e).__name__}: {e}"}

@app.tool("wgc_stop", "Stop Windows Graphics Capture.")
def wgc_stop() -> Dict[str, Any]:
    global _wgc
    if _wgc:
        try: _wgc.stop()
        except Exception: pass
        _wgc = None
    return {"ok": True}

@app.tool("capture_backend", "Return active capture backend.")
def capture_backend() -> Dict[str, Any]:
    return {"backend": "wgc" if _wgc else "dxgi/dxcam"}

@app.tool("screenshot", "Capture screen/region. If WGC started, it uses WGC; otherwise DXGI. Args: x,y,w,h, downscale.")
def screenshot(x: Optional[int]=None, y: Optional[int]=None, w: Optional[int]=None, h: Optional[int]=None, downscale: int = 1) -> Dict[str, Any]:
    region = None
    if all(v is not None for v in (x, y, w, h)):
        region = (int(x), int(y), int(w), int(h))

    if _wgc:
        try:
            rgb = _wgc.grab(region=None if region is None else (x,y,w,h))
            if rgb is None:
                return {"ok": False, "reason": "wgc frame none"}
            if downscale and downscale > 1:
                rgb = rgb[::downscale, ::downscale, :]
            im = Image.fromarray(rgb)
        except Exception as e:
            return {"ok": False, "reason": f"WGC grab failed: {type(e).__name__}: {e}"}
    else:
        rect = None
        if region:
            # dxcam expects (x1,y1,x2,y2)
            rect = (region[0], region[1], region[0]+region[2], region[1]+region[3])
        frame = _cam.grab(region=rect)
        if frame is None:
            return {"ok": False, "reason": "dxgi capture failed (use borderless/windowed)"}
        if downscale and downscale > 1:
            frame = frame[::downscale, ::downscale, :]
        im = Image.fromarray(frame)

    buf = io.BytesIO(); im.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return {"ok": True, "mime": "image/png", "base64": b64, "width": im.width, "height": im.height}

# ---- Color tracker (aim assist demo) ----
_tracker_thread: Optional[threading.Thread] = None
_tracker_stop = threading.Event()
_tracker_status: Dict[str, Any] = {"running": False}

def _clamp(n, lo, hi): return max(lo, min(hi, n))

def _read_frame(region_xywh):
    if _wgc:
        rgb = _wgc.grab(region=None if region_xywh is None else region_xywh)
        return rgb
    else:
        rect = None
        if region_xywh:
            x,y,w,h = region_xywh
            rect = (x, y, x+w, y+h)
        return _cam.grab(region=rect)

def _run_color_tracker(region, hsv_lower, hsv_upper, control="gamepad", deadzone_px=12, gain=3.0, max_stick=18000, fps=60):
    global _tracker_status
    _tracker_status = {"running": True, "ticks": 0, "last_error": None, "backend": "wgc" if _wgc else "dxgi"}
    interval = 1.0 / max(15, min(240, fps))
    while not _tracker_stop.is_set():
        try:
            frame = _read_frame(region)
            if frame is None:
                _tracker_status["last_error"] = "frame_none"
                time.sleep(interval); continue
            if frame.dtype != np.uint8:
                frame = frame.astype(np.uint8)
            if frame.shape[2] == 4:
                frame = frame[:, :, :3]
            # OpenCV expects BGR
            img = frame if _wgc else frame  # both are RGB; convert to BGR
            img = img[:, :, ::-1]
            hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
            mask = cv2.inRange(hsv, np.array(hsv_lower, dtype=np.uint8), np.array(hsv_upper, dtype=np.uint8))
            cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not cnts:
                if control == "gamepad" and _pad is not None:
                    _pad.right_joystick(x_value=0, y_value=0); _pad.update()
                _tracker_status["ticks"] += 1
                time.sleep(interval); continue
            c = max(cnts, key=cv2.contourArea)
            (cx, cy), radius = cv2.minEnclosingCircle(c)
            cx, cy = int(cx), int(cy)
            ex = cx - (region[2] // 2)
            ey = cy - (region[3] // 2)
            if abs(ex) < deadzone_px: ex = 0
            if abs(ey) < deadzone_px: ey = 0
            if control == "gamepad" and _pad is not None:
                rx = _clamp(int(ex * gain), -max_stick, max_stick)
                ry = _clamp(int(ey * gain), -max_stick, max_stick)
                _pad.right_joystick(x_value=rx, y_value=ry); _pad.update()
            else:
                dx = int(ex * (gain/30.0)); dy = int(ey * (gain/30.0))
                _send_input([INPUT(type=0, union=INPUT_UNION(mi=MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, None)))])
            _tracker_status["ticks"] += 1
        except Exception as e:
            _tracker_status["last_error"] = f"{type(e).__name__}: {e}"
        time.sleep(interval)
    if control == "gamepad" and _pad is not None:
        _pad.right_joystick(x_value=0, y_value=0); _pad.update()
    _tracker_status["running"] = False

@app.tool("start_color_tracker", "Start color tracker: keeps a target (HSV) centered by driving right stick (default) or mouse.")
def start_color_tracker(
    x:int, y:int, w:int, h:int,
    h_lower:int, s_lower:int, v_lower:int,
    h_upper:int, s_upper:int, v_upper:int,
    control:str="gamepad",
    deadzone_px:int=12,
    gain:float=3.0,
    max_stick:int=18000,
    fps:int=60
) -> Dict[str, Any]:
    if control not in ("gamepad","mouse"):
        return {"ok": False, "reason": "control must be 'gamepad' or 'mouse'"}
    if control == "gamepad":
        ok, msg = _ensure_pad()
        if not ok: return {"ok": False, "reason": msg}
    if not _is_allowed(): return {"ok": False, "reason": "Active window not in allowlist"}
    global _tracker_thread, _tracker_stop
    if _tracker_thread and _tracker_thread.is_alive():
        return {"ok": False, "reason": "tracker already running"}
    _tracker_stop.clear()
    region = (int(x), int(y), int(w), int(h))
    hsv_lower = (int(h_lower), int(s_lower), int(v_lower))
    hsv_upper = (int(h_upper), int(s_upper), int(v_upper))
    _tracker_thread = threading.Thread(target=_run_color_tracker, args=(region, hsv_lower, hsv_upper, control, deadzone_px, gain, max_stick, fps), daemon=True)
    _tracker_thread.start()
    return {"ok": True, "running": True, "region": {"x":x,"y":y,"w":w,"h":h}}

@app.tool("stop_color_tracker", "Stop the running color tracker.")
def stop_color_tracker() -> Dict[str, Any]:
    global _tracker_thread
    _tracker_stop.set()
    if _tracker_thread:
        _tracker_thread.join(timeout=1.5)
    return {"ok": True, "running": False}

@app.tool("tracker_status", "Return current tracker status.")
def tracker_status() -> Dict[str, Any]:
    return dict(_tracker_status)

# ---- Run MCP over stdio ----
if __name__ == "__main__":
    asyncio.run(app.run_stdio())
