# wgc_capture.py
# Windows Graphics Capture (WGC) helper for Python.
# Requires: winrt, comtypes, pywin32, numpy, pillow
#
# Provides a simple class WgcGrabber with:
#   - start_from_window_title(title_substring) -> (x,y,w,h)
#   - grab(region=None) -> numpy RGB array (H, W, 3)
#   - stop()
#
# Notes:
# - Works best with borderless/windowed games.
# - We default to duplicated frames; the code does a blocking "get next frame"
#   with a small timeout and copies to CPU via staging texture.

from __future__ import annotations
import ctypes
import ctypes.wintypes as wt
import time
from typing import Optional, Tuple

import numpy as np

import winrt.windows.graphics.capture as wgc
import winrt.windows.graphics.directx as wgd
import winrt.windows.graphics.directx.direct3d11 as d3d11interop
import winrt.windows.foundation as wf

import comtypes
import comtypes.client
from comtypes import GUID
from comtypes.automation import IDispatch
import pygetwindow as gw

# --- D3D11 setup ---

D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7

# HRESULT check helper
def _check(hr, msg="D3D11 call failed"):
    if hr < 0:
        raise RuntimeError(f"{msg}: HRESULT=0x{hr & 0xFFFFFFFF:08X}")

# ID3D11 interfaces
class ID3D11Device(comtypes.IUnknown):
    _iid_ = GUID("{db6f6ddb-ac77-4e88-8253-819df9bbf140}")

class ID3D11DeviceContext(comtypes.IUnknown):
    _iid_ = GUID("{c0bfa96c-e089-44fb-8eaf-26f8796190da}")

class ID3D11Texture2D(comtypes.IUnknown):
    _iid_ = GUID("{6f15aaf2-d208-4e89-9ab4-489535d34f9c}")

# D3D11CreateDevice
d3d11 = ctypes.windll.d3d11
try:
    D3D11CreateDevice = d3d11.D3D11CreateDevice
except AttributeError as e:
    raise RuntimeError("D3D11 not available") from e

# DXGI formats
DXGI_FORMAT_B8G8R8A8_UNORM = 87

# D3D11 enums/structs
D3D_FEATURE_LEVEL_11_0 = 0xb000

class D3D_FEATURE_LEVEL(ctypes.c_uint):
    pass

# Staging resource copy
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000

class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint),
        ("Height", ctypes.c_uint),
        ("MipLevels", ctypes.c_uint),
        ("ArraySize", ctypes.c_uint),
        ("Format", ctypes.c_uint),
        ("SampleDesc_Count", ctypes.c_uint),
        ("SampleDesc_Quality", ctypes.c_uint),
        ("Usage", ctypes.c_uint),
        ("BindFlags", ctypes.c_uint),
        ("CPUAccessFlags", ctypes.c_uint),
        ("MiscFlags", ctypes.c_uint),
    ]

class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", ctypes.c_uint),
        ("DepthPitch", ctypes.c_uint),
    ]

# Obtain Direct3D device & context
def _create_d3d_device():
    pDevice = ctypes.POINTER(ID3D11Device)()
    pContext = ctypes.POINTER(ID3D11DeviceContext)()
    hr = D3D11CreateDevice(
        None,
        D3D_DRIVER_TYPE_HARDWARE,
        None,
        D3D11_CREATE_DEVICE_BGRA_SUPPORT,
        ctypes.byref(D3D_FEATURE_LEVEL(D3D_FEATURE_LEVEL_11_0)),
        1,
        D3D11_SDK_VERSION,
        ctypes.byref(pDevice),
        None,
        ctypes.byref(pContext),
    )
    _check(hr, "D3D11CreateDevice")
    return pDevice, pContext

# WinRT interop: wrap ID3D11Device in a WinRT object
def _dxgi_device_to_winrt(device: ctypes.POINTER(ID3D11Device)):
    # get ID3D11Device as IInspectable via interop
    from comtypes import IUnknown
    iunknown = device.QueryInterface(IUnknown)
    return d3d11interop.create_direct3d_device_from_dxgi_device(iunknown)

def _wrap_dxgi_surface(surface_obj):
    return d3d11interop.create_direct3d_surface_from_dxgi_surface(surface_obj)

# Helper: copy a ID3D11Texture2D to numpy array (BGRA -> RGB)
def _texture_to_numpy(device_ctx, tex_ptr: ctypes.POINTER(ID3D11Texture2D)):
    # Get tex desc
    get_desc = ctypes.WINFUNCTYPE(None, ctypes.POINTER(D3D11_TEXTURE2D_DESC))(tex_ptr.lpVtbl[5])
    desc = D3D11_TEXTURE2D_DESC()
    get_desc(tex_ptr, ctypes.byref(desc))
    w, h = desc.Width, desc.Height

    # Create staging texture
    # ID3D11Device::CreateTexture2D vtbl index 5
    pDevice = ctypes.POINTER(ID3D11Device)()
    get_dev = ctypes.WINFUNCTYPE(None, ctypes.POINTER(ctypes.POINTER(ID3D11Device)))(tex_ptr.lpVtbl[7])
    get_dev(tex_ptr, ctypes.byref(pDevice))

    desc2 = D3D11_TEXTURE2D_DESC()
    desc2.Width = w
    desc2.Height = h
    desc2.MipLevels = 1
    desc2.ArraySize = 1
    desc2.Format = DXGI_FORMAT_B8G8R8A8_UNORM
    desc2.SampleDesc_Count = 1
    desc2.SampleDesc_Quality = 0
    desc2.Usage = D3D11_USAGE_STAGING
    desc2.BindFlags = 0
    desc2.CPUAccessFlags = D3D11_CPU_ACCESS_READ
    desc2.MiscFlags = 0

    CreateTexture2D = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.POINTER(D3D11_TEXTURE2D_DESC),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(ID3D11Texture2D))
    )(pDevice.lpVtbl[5])
    staging = ctypes.POINTER(ID3D11Texture2D)()
    hr = CreateTexture2D(pDevice, ctypes.byref(desc2), None, ctypes.byref(staging))
    _check(hr, "CreateTexture2D staging")

    # CopyResource: ID3D11DeviceContext::CopyResource vtbl index 47
    CopyResource = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(device_ctx.lpVtbl[47])
    CopyResource(device_ctx, staging, tex_ptr)

    # Map: ID3D11DeviceContext::Map vtbl index 14
    Map = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
        ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE)
    )(device_ctx.lpVtbl[14])
    Unmap = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint)(device_ctx.lpVtbl[15])

    sub = D3D11_MAPPED_SUBRESOURCE()
    hr = Map(device_ctx, staging, 0, 1, 0, ctypes.byref(sub))  # D3D11_MAP_READ=1
    _check(hr, "Map staging")
    try:
        buf_ptr = sub.pData
        pitch = sub.RowPitch
        arr = (ctypes.c_ubyte * (pitch * h)).from_address(buf_ptr)
        frame = np.frombuffer(arr, dtype=np.uint8).reshape(h, pitch)
        # frame currently BGRA with row padding; strip to width*4 then convert to RGB
        frame = np.frombuffer(arr, dtype=np.uint8, count=h*pitch).reshape(h, pitch)
        frame = frame[:, :w*4].reshape(h, w, 4)
        # BGRA -> RGB
        rgb = frame[:, :, :3][:, :, ::-1].copy()
        return rgb
    finally:
        Unmap(device_ctx, staging, 0)

class WgcGrabber:
    def __init__(self):
        self.device, self.ctx = _create_d3d_device()
        self.winrt_device = _dxgi_device_to_winrt(self.device)
        self.item = None
        self.pool = None
        self.session = None
        self.size = None

    def start_from_window_title(self, title_substring: str) -> Tuple[int, int, int, int]:
        # find window
        for w in gw.getAllWindows():
            t = (w.title or "")
            if title_substring.lower() in t.lower():
                # GraphicsCaptureItem for this HWND
                hwnd = w._hWnd  # pygetwindow stores Win32 handle
                interop = wgc.GraphicsCaptureItem.try_create_from_window_id(
                    wgc.create_windowid_from_hwnd(hwnd)
                )
                if not interop:
                    # fallback: try entire monitor (first)
                    interop = wgc.GraphicsCaptureItem.try_create_from_display_id(
                        wgc.create_displayid_from_monitor(0)
                    )
                self.item = interop
                self.size = self.item.size
                # frame pool
                # format: B8G8R8A8UIntNormalized
                self.pool = wgc.Direct3D11CaptureFramePool.create(
                    self.winrt_device,
                    wgd.DirectXPixelFormat.B8G8R8A8UIntNormalized,
                    2,  # buffer count
                    self.size
                )
                self.session = self.pool.create_capture_session(self.item)
                self.session.start_capture()
                return (w.left, w.top, w.width, w.height)
        raise RuntimeError("No matching window for WGC")

    def grab(self, region: Optional[Tuple[int,int,int,int]] = None, timeout_ms: int = 33):
        if not self.pool:
            raise RuntimeError("WGC not started")
        # Acquire the next frame (this can block a bit)
        # winrt's TryGetNextFrame pattern via event is more complex; we do a small retry loop.
        t0 = time.time()
        frame = None
        while (time.time() - t0) * 1000 < timeout_ms:
            try:
                frame = self.pool.try_get_next_frame()
            except Exception:
                pass
            if frame:
                break
            time.sleep(0.001)

        if frame is None:
            return None

        # Get the D3D surface
        surface = frame.surface
        # Convert WinRT surface to DXGI surface -> ID3D11Texture2D
        # Using as IUnknown and QueryInterface via comtypes
        # The interop helper can hand us a DXGI surface object we can QI.
        # This is a bit hacky, but works.
        unknown = comtypes.cast(surface, comtypes.IUnknown)
        tex = unknown.QueryInterface(ID3D11Texture2D)

        rgb = _texture_to_numpy(self.ctx, tex)
        # Optional crop to region
        if region is not None:
            x,y,w,h = region
            rgb = rgb[y:y+h, x:x+w, :].copy()

        # cleanup frame
        frame.close()
        return rgb

    def stop(self):
        try:
            if self.session: self.session.close()
        except Exception: pass
        try:
            if self.pool: self.pool.close()
        except Exception: pass
        self.session = None
        self.pool = None
        self.item = None
        self.size = None
