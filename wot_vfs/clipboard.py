# -*- coding: utf-8 -*-
"""Windows CF_HDROP interoperability: never override newer clipboard data."""
import ctypes
import os
import struct
import time
from ctypes import wintypes

CF_HDROP = 15
GMEM_MOVEABLE = 2
GMEM_ZEROINIT = 0x40


def available():
    return os.name == 'nt'


def sequence():
    if not available():
        return 0
    get_sequence = ctypes.windll.user32.GetClipboardSequenceNumber
    get_sequence.argtypes = []
    get_sequence.restype = wintypes.DWORD
    return int(get_sequence())


def _drop_effect_format():
    register = ctypes.windll.user32.RegisterClipboardFormatW
    register.argtypes = [wintypes.LPCWSTR]
    register.restype = wintypes.UINT
    return register('Preferred DropEffect')


def _open_clipboard(user, write=False):
    """Use an owned real HWND for writes: OpenClipboard(NULL) + EmptyClipboard
    leaves a NULL owner, which Windows documents can make SetClipboardData fail.
    Do not steal or modify clipboard data belonging to another process.
    """
    user.OpenClipboard.argtypes = [wintypes.HWND]
    user.OpenClipboard.restype = wintypes.BOOL
    hwnd = None
    if write:
        user.GetActiveWindow.argtypes = []
        user.GetActiveWindow.restype = wintypes.HWND
        hwnd = user.GetActiveWindow()
        if not hwnd:
            user.GetForegroundWindow.argtypes = []
            user.GetForegroundWindow.restype = wintypes.HWND
            user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user.GetWindowThreadProcessId.restype = wintypes.DWORD
            candidate = user.GetForegroundWindow()
            pid = wintypes.DWORD()
            if candidate:
                user.GetWindowThreadProcessId(candidate, ctypes.byref(pid))
            if candidate and pid.value == os.getpid():
                hwnd = candidate
        if not hwnd:
            raise OSError('No active Blender window for Windows clipboard')
    for attempt in range(3):
        if user.OpenClipboard(hwnd):
            return
        if attempt < 2:
            time.sleep(.01)
    raise OSError('Windows clipboard is busy; try again')


def put_files(paths, cut=False):
    """Install file list into Windows Explorer-compatible clipboard.

    Clipboard owns HGLOBAL after SetClipboardData; never free on success.
    """
    if not available():
        return False
    paths = [os.path.abspath(p) for p in paths]
    if not paths or any(not os.path.exists(p) for p in paths):
        raise ValueError('Clipboard paths must exist')
    # DROPFILES: DWORD offset; LONG x,y; BOOL fNC; BOOL fWide
    payload = struct.pack('<IiiII',20,0,0,0,1) + ('\0'.join(paths)+'\0\0').encode('utf-16le')
    k32 = ctypes.windll.kernel32
    user = ctypes.windll.user32
    k32.GlobalAlloc.argtypes=[wintypes.UINT,ctypes.c_size_t]
    k32.GlobalAlloc.restype=wintypes.HGLOBAL
    k32.GlobalLock.argtypes=[wintypes.HGLOBAL]
    k32.GlobalLock.restype=wintypes.LPVOID
    k32.GlobalUnlock.argtypes=[wintypes.HGLOBAL]
    k32.GlobalFree.argtypes=[wintypes.HGLOBAL]
    k32.GlobalFree.restype=wintypes.HGLOBAL
    user.SetClipboardData.argtypes=[wintypes.UINT,wintypes.HANDLE]
    user.SetClipboardData.restype=wintypes.HANDLE
    blocks=[]
    try:
        for buf in (payload,struct.pack('<I',2 if cut else 5)):
            handle=k32.GlobalAlloc(GMEM_MOVEABLE|GMEM_ZEROINIT,len(buf))
            if not handle: raise MemoryError('GlobalAlloc failed')
            ptr=k32.GlobalLock(handle)
            if not ptr:
                k32.GlobalFree(handle)
                raise MemoryError('GlobalLock failed')
            ctypes.memmove(ptr,buf,len(buf))
            k32.GlobalUnlock(handle)
            blocks.append(handle)
        _open_clipboard(user, write=True)
        try:
            if not user.EmptyClipboard():
                raise OSError('Cannot clear Windows clipboard')
            if not user.SetClipboardData(CF_HDROP,blocks[0]):
                raise OSError('Cannot set file clipboard')
            blocks[0] = None
            effect_format = _drop_effect_format()
            if effect_format and user.SetClipboardData(effect_format,blocks[1]):
                blocks[1] = None
            elif cut:
                # CF_HDROP may already be installed, but without the move
                # marker Explorer would treat it as a copy. Never report CUT.
                raise OSError('Windows clipboard could not mark files as Cut')
        finally:
            user.CloseClipboard()
    finally:
        for b in blocks:
            if b: k32.GlobalFree(b)
    return True


def read_files():
    """Read *current* Explorer file clipboard, ignoring text clipboard."""
    if not available():
        return [], False
    user=ctypes.windll.user32
    user.GetClipboardData.argtypes=[wintypes.UINT]
    user.GetClipboardData.restype=wintypes.HANDLE
    shell=ctypes.windll.shell32
    shell.DragQueryFileW.argtypes=[wintypes.HANDLE,wintypes.UINT,wintypes.LPWSTR,wintypes.UINT]
    shell.DragQueryFileW.restype=wintypes.UINT
    k32=ctypes.windll.kernel32
    k32.GlobalLock.argtypes=[wintypes.HGLOBAL]
    k32.GlobalLock.restype=wintypes.LPVOID
    k32.GlobalUnlock.argtypes=[wintypes.HGLOBAL]
    _open_clipboard(user, write=False)
    try:
        handle=user.GetClipboardData(CF_HDROP)
        if not handle:
            return [],False
        count=shell.DragQueryFileW(handle,0xffffffff,None,0)
        if count>2000:
            raise ValueError('Windows clipboard contains more than 2000 files')
        paths=[]
        for i in range(count):
            length=shell.DragQueryFileW(handle,i,None,0)
            buffer=ctypes.create_unicode_buffer(length+1)
            shell.DragQueryFileW(handle,i,buffer,length+1)
            paths.append(buffer.value)
        cut=False
        effect=user.GetClipboardData(_drop_effect_format())
        if effect:
            ptr=k32.GlobalLock(effect)
            if ptr:
                try: cut=bool(ctypes.c_uint32.from_address(ptr).value & 2)
                finally: k32.GlobalUnlock(effect)
        return paths,cut
    finally:
        user.CloseClipboard()
