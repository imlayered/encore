"""Encrypts stored API keys; they are never returned to the client."""
import base64
import sys
from . import db


def _windows(value, decrypt=False):
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    function = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ValueError("Could not access the saved API key. Re-enter it on this server.")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(target.data)


def _fernet():
    from cryptography.fernet import Fernet
    path = db.ROOT / "data" / ".provider-key"
    try:
        with path.open("xb") as file:
            file.write(Fernet.generate_key())
        path.chmod(0o600)
    except FileExistsError:
        pass
    return Fernet(path.read_bytes())


def encrypt(value):
    if not value:
        return ""
    if sys.platform == "win32":
        return "dpapi:" + base64.b64encode(_windows(value.encode())).decode()
    return "fernet:" + _fernet().encrypt(value.encode()).decode()


def decrypt(value):
    if not value:
        return ""
    try:
        if value.startswith("dpapi:"):
            return _windows(base64.b64decode(value[6:]), decrypt=True).decode()
        if value.startswith("fernet:"):
            return _fernet().decrypt(value[7:].encode()).decode()
    except Exception:
        pass
    raise ValueError("Could not decrypt this API key. Re-enter it on this server.")
