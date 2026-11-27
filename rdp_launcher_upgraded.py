#!/usr/bin/env python3
"""
RDP Batch Launcher  v4.2
------------------------
Launch many RDP sessions at once, scan who is logged in, and shut down /
restart remote machines.  Pure standard library (Tkinter) - no pip installs.

Rebuild of the original v3.2 tool.  Same tabs, same features, same
rdp_config.json keys (your old config loads and the old base64 password is
migrated to Windows DPAPI encryption on the first save).

Build an .exe:  run build_exe.bat   (needs Python + PyInstaller)
"""
import base64
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox, ttk

APP_NAME = "RDP Batch Launcher"
APP_VERSION = "v4.2"
IS_WIN = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0

# --------------------------------------------------------------------------
#  Paths / config location
# --------------------------------------------------------------------------
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _pick_config_path():
    """Config lives next to the launcher (portable).  If that folder is not
    writable (e.g. Program Files) fall back to %APPDATA% / ~/.config."""
    local = os.path.join(APP_DIR, "rdp_config.json")
    try:
        if os.path.exists(local):
            if os.access(local, os.W_OK):
                return local
        elif os.access(APP_DIR, os.W_OK):
            return local
    except OSError:
        pass
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    folder = os.path.join(base, "RDPLauncher")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "rdp_config.json")


CONFIG_FILE = _pick_config_path()

# --------------------------------------------------------------------------
#  Theme
# --------------------------------------------------------------------------
BG = "#0f1117"
SURFACE = "#1a1d27"
SURFACE2 = "#21253a"
BORDER = "#2e3347"
TEXT = "#dde1f0"
TEXT_MUTED = "#606880"
PRIMARY = "#5b8dee"
PRIMARY_H = "#7aa5f5"
SUCCESS = "#4ecb8d"
ERROR = "#f0637a"
WARNING = "#f0a854"
ACCENT_BG = "#1e2640"

FONT_BODY = ("Segoe UI", 10)
FONT_SM = ("Segoe UI", 9)
FONT_MONO = ("Consolas", 9)
FONT_LABEL = ("Segoe UI", 9)

# --------------------------------------------------------------------------
#  Presets
# --------------------------------------------------------------------------
DISPLAY_PRESETS = [
    ("Fullscreen", None),
    ("1920 \u00d7 1080", (1920, 1080)),
    ("1680 \u00d7 1050", (1680, 1050)),
    ("1600 \u00d7 900", (1600, 900)),
    ("1440 \u00d7 900", (1440, 900)),
    ("1366 \u00d7 768", (1366, 768)),
    ("1280 \u00d7 1024", (1280, 1024)),
    ("1280 \u00d7 800", (1280, 800)),
    ("1280 \u00d7 768", (1280, 768)),
    ("1280 \u00d7 720", (1280, 720)),
    ("1024 \u00d7 768", (1024, 768)),
    ("800 \u00d7 600", (800, 600)),
]
PRESET_LABELS = [p[0] for p in DISPLAY_PRESETS]
PRESET_MAP = dict(DISPLAY_PRESETS)

# conn_type is mstsc's "connection type": 1 modem, 2 low-speed broadband,
# 3 satellite, 4 high-speed broadband, 5 WAN, 6 LAN, 7 auto-detect.
EXPERIENCE_PRESETS = {
    "Auto-detect":           dict(conn_type=7, wallpaper=1, font_smoothing=1, desktop_comp=1, themes=1, animations=1, cursor_bitmaps=1),
    "LAN (Best quality)":    dict(conn_type=6, wallpaper=1, font_smoothing=1, desktop_comp=1, themes=1, animations=1, cursor_bitmaps=1),
    "WAN (10 Mbps+)":        dict(conn_type=5, wallpaper=0, font_smoothing=1, desktop_comp=0, themes=1, animations=0, cursor_bitmaps=1),
    "Broadband (2-10 Mbps)": dict(conn_type=4, wallpaper=0, font_smoothing=0, desktop_comp=0, themes=1, animations=0, cursor_bitmaps=0),
    "Satellite":             dict(conn_type=3, wallpaper=0, font_smoothing=0, desktop_comp=0, themes=0, animations=0, cursor_bitmaps=0),
    "Low-speed (256k-2M)":   dict(conn_type=2, wallpaper=0, font_smoothing=0, desktop_comp=0, themes=0, animations=0, cursor_bitmaps=0),
    "Modem (Lowest)":        dict(conn_type=1, wallpaper=0, font_smoothing=0, desktop_comp=0, themes=0, animations=0, cursor_bitmaps=0),
}
EXPERIENCE_LABELS = list(EXPERIENCE_PRESETS.keys())
XFREERDP_NETWORK = [None, "modem", "broadband", "satellite", "broadband-high", "wan", "lan", "auto"]

IP_PLACEHOLDER = "Paste IPs here, one per line\n192.168.1.10\n10.0.0.5:3390"

TERMINAL_CLIENT_KEY = r"Software\Microsoft\Terminal Server Client"
TS_POLICY_KEY = r"Software\Policies\Microsoft\Windows NT\Terminal Services\Client"


# ==========================================================================
#  Pure helpers (no GUI - easy to test)
# ==========================================================================
_HOST_RE = re.compile(r"^[A-Za-z0-9_]([A-Za-z0-9_.\-]*[A-Za-z0-9_])?$")


def _is_ipv6(text):
    try:
        import ipaddress
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False


def parse_target(line, default_port="3389"):
    """'host', 'host:port', '[ipv6]:port' -> (host, port:int).  Raises ValueError."""
    s = line.strip()
    port = str(default_port).strip() or "3389"
    host = s
    m = re.match(r"^\[([^\]]+)\](?::(\d+))?$", s)
    if m:
        host = m.group(1)
        port = m.group(2) or port
    elif s.count(":") == 1:
        host, port = s.rsplit(":", 1)
    if not (_HOST_RE.match(host) or _is_ipv6(host)):
        raise ValueError(f"invalid address '{line.strip()}'")
    if not str(port).isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(f"invalid port '{port}' in '{line.strip()}'")
    return host, int(port)


def parse_targets(raw, default_port="3389"):
    """Parse the whole IP box.  '#' starts a comment; commas/semicolons/spaces
    also separate entries; duplicates removed.  Returns (targets, errors)."""
    targets, errors, seen = [], [], set()
    for line in raw.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        for item in re.split(r"[,;\s]+", line):
            if not item:
                continue
            try:
                t = parse_target(item, default_port)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            if t not in seen:
                seen.add(t)
                targets.append(t)
    return targets, errors


def format_address(host, port):
    if ":" in host:                      # IPv6 literal
        return f"[{host}]" if port == 3389 else f"[{host}]:{port}"
    return host if port == 3389 else f"{host}:{port}"


def full_username(user, domain):
    user = user.strip()
    domain = domain.strip()
    if domain and "\\" not in user and "@" not in user:
        return f"{domain}\\{user}"
    return user


def experience_lines(preset_name, wallpaper, font_smooth, desktop_comp, themes, animations, cursor_bmp):
    """.rdp lines for the Experience tab (checkboxes = 'allow this feature')."""
    conn_type = EXPERIENCE_PRESETS.get(preset_name, EXPERIENCE_PRESETS["Auto-detect"])["conn_type"]
    auto = 1 if conn_type == 7 else 0
    return [
        f"connection type:i:{conn_type}",
        f"disable wallpaper:i:{0 if wallpaper else 1}",
        f"allow font smoothing:i:{int(bool(font_smooth))}",
        f"allow desktop composition:i:{int(bool(desktop_comp))}",
        f"disable themes:i:{0 if themes else 1}",
        f"disable menu anims:i:{0 if animations else 1}",
        f"bitmapcachepersistenable:i:{int(bool(cursor_bmp))}",
        f"bandwidthautodetect:i:{auto}",
        f"networkautodetect:i:{auto}",
    ]


def build_rdp(address, username, display, nla, multimon, admin, exp_lines, suppress_cert, clipboard=True):
    """Return the text of an .rdp file.  The password is NEVER written here -
    it is supplied through the Windows credential store instead."""
    lines = []
    if display is None:
        lines.append("screen mode id:i:2")
    else:
        w, h = display
        lines += ["screen mode id:i:1", f"desktopwidth:i:{w}", f"desktopheight:i:{h}",
                  "smart sizing:i:1"]
    lines += [
        "session bpp:i:32",
        f"full address:s:{address}",
        f"username:s:{username}",
        "prompt for credentials:i:0",
        "negotiate security layer:i:1",
        f"enablecredsspsupport:i:{1 if nla else 0}",
        "use redirection server name:i:0",
        "gatewayusagemethod:i:0",
        # 2 = warn if server auth fails, 0 = connect without warning
        # (this is the setting that silences certificate prompts)
        f"authentication level:i:{0 if suppress_cert else 2}",
        "prompt for credentials on client:i:0",
        f"use multimon:i:{1 if multimon else 0}",
        # Explicitly enable/disable clipboard redirection for copy/paste.
        f"redirectclipboard:i:{1 if clipboard else 0}",
    ]
    if admin:
        lines.append("administrative session:i:1")
    lines += exp_lines
    return "\r\n".join(lines) + "\r\n"


def parse_qwinsta(output):
    """Parse `qwinsta /server:x` output using the header's column offsets, so
    blank session names, long names and localised headers all work."""
    rows = [l.rstrip() for l in output.splitlines() if l.strip()]
    if len(rows) < 2:
        return []
    header = rows[0]
    cols = [m.start() for m in re.finditer(r"\S+", header)]
    if len(cols) < 3:
        return []
    user_idx = cols[1]
    sessions = []
    for line in rows[1:]:
        if len(line) <= user_idx:
            continue
        name = line[:user_idx].lstrip(">").strip()
        m = re.match(r"\s*(?P<user>.*?)\s+(?P<id>\d+)\s+(?P<state>\S+)", line[user_idx:])
        if not m:
            continue
        sessions.append({"name": name, "user": m.group("user").strip(),
                         "id": int(m.group("id")), "state": m.group("state")})
    return sessions


# --------------------------------------------------------------------------
#  Secrets (Windows DPAPI for storage, Credential Manager for mstsc)
# --------------------------------------------------------------------------
def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(DATA_BLOB),
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    args = (ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if protect:
        ok = fn(args[0], "RDP Launcher", *args[2:])
    else:
        ok = fn(*args)
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def protect_secret(text):
    """Encrypt a password for the config file."""
    if not text:
        return ""
    raw = text.encode("utf-8")
    if IS_WIN:
        # Never fall back to reversible base64 on Windows: if DPAPI fails, do not
        # silently write a recoverable plaintext-equivalent password to disk.
        return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode("ascii")
    return "b64:" + base64.b64encode(raw).decode("ascii")


def unprotect_secret(stored):
    """Inverse of protect_secret.  Returns '' if it cannot be decrypted
    (e.g. config copied to another PC / Windows user)."""
    if not stored:
        return ""
    try:
        if stored.startswith("dpapi:"):
            if not IS_WIN:
                return ""
            return _dpapi(base64.b64decode(stored[6:]), False).decode("utf-8")
        if stored.startswith("b64:"):
            return base64.b64decode(stored[4:]).decode("utf-8")
    except Exception:
        return ""
    return ""


def _cred_write_api(target, username, password, cred_type):
    """Thin CredWriteW wrapper.  cred_type 1 = Generic (what cmdkey /generic
    writes - the type that works with Credential Guard).  Raises on failure."""
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]

    blob = password.encode("utf-16-le")
    buf = (ctypes.c_ubyte * max(len(blob), 1)).from_buffer_copy(blob or b"\0")
    cred = CREDENTIAL()
    cred.Type = cred_type
    cred.TargetName = target
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = 2                       # CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = username
    adv = ctypes.windll.advapi32
    adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    adv.CredWriteW.restype = wintypes.BOOL
    if not adv.CredWriteW(ctypes.byref(cred), 0):
        raise ctypes.WinError()


def _cred_delete_api(target, cred_type):
    """CredDeleteW wrapper.  Silently ignores 'not found'."""
    import ctypes
    from ctypes import wintypes
    adv = ctypes.windll.advapi32
    adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    adv.CredDeleteW.restype = wintypes.BOOL
    if not adv.CredDeleteW(target, cred_type, 0):
        err = ctypes.GetLastError()
        if err != 1168:                    # ERROR_NOT_FOUND
            raise ctypes.WinError(err)


def purge_domain_credential(target_host):
    """Delete any 'Domain Password' type TERMSRV/<host> entry.  mstsc reads
    that type FIRST, and with Credential Guard (default on Windows 11 22H2+)
    it refuses to use it - so a leftover one makes mstsc ask for the password
    even though a working Generic entry exists."""
    try:
        _cred_delete_api(f"TERMSRV/{target_host}", 2)
    except Exception:
        pass


def store_rdp_credential(target_host, username, password):
    """Save the login as a GENERIC credential TERMSRV/<target_host> (the type
    that works with Credential Guard and IP-address targets), after removing any
    Domain Password entry that would shadow it.  Uses the Win32 API directly
    (password never on a command line) and falls back to cmdkey.  RAISES
    RuntimeError on failure so the caller can show it in the log."""
    target = f"TERMSRV/{target_host}"
    purge_domain_credential(target_host)
    api_error = None
    try:
        _cred_write_api(target, username, password, 1)    # 1 = CRED_TYPE_GENERIC
        return
    except Exception as exc:
        api_error = str(exc)
    p = subprocess.run(["cmdkey", f"/generic:{target}", f"/user:{username}", f"/pass:{password}"],
                       capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, check=False)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout or "").strip()
        raise RuntimeError(f"could not save {target}: CredWrite: {api_error}; cmdkey: {detail}")


def forget_rdp_credential(host, lookup_host=None):
    targets = [host]
    if lookup_host and lookup_host != host:
        targets.append(lookup_host)
    for target in targets:
        for cred_type in (1, 2):
            try:
                _cred_delete_api(f"TERMSRV/{target}", cred_type)
            except Exception:
                pass
        subprocess.run(["cmdkey", f"/delete:TERMSRV/{target}"], capture_output=True,
                       creationflags=CREATE_NO_WINDOW, check=False)


CRED_DELEG_KEY = r"SOFTWARE\Policies\Microsoft\Windows\CredentialsDelegation"


def is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def saved_cred_delegation_ok():
    """True if Windows policy already lets mstsc use SAVED credentials with
    NTLM-only (i.e. IP-address) connections.  Both the on/off value AND the
    TERMSRV/* entry must be present."""
    try:
        import winreg
        view = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CRED_DELEG_KEY, 0, view) as k:
            try:
                if int(winreg.QueryValueEx(k, "AllowSavedCredentialsWhenNTLMOnly")[0]) != 1:
                    return False
            except OSError:
                return False
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            CRED_DELEG_KEY + "\\AllowSavedCredentialsWhenNTLMOnly", 0, view) as k:
            i = 0
            while True:
                try:
                    _n, v, _t = winreg.EnumValue(k, i)
                except OSError:
                    return False
                if str(v).strip().upper() in ("TERMSRV/*", "*"):
                    return True
                i += 1
    except OSError:
        return False


def apply_cred_delegation_fix():
    """Allow saved credentials for TERMSRV/* (incl. NTLM-only servers reached by
    IP address).  Without this, mstsc ignores the saved credential for IP
    targets and asks for the password.  Needs Administrator.  Returns (level, msg)."""
    import winreg
    write = winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY
    try:
        for flag, concat, sub in (
                ("AllowSavedCredentialsWhenNTLMOnly", "ConcatenateDefaults_AllowSavedNTLMOnly",
                 "AllowSavedCredentialsWhenNTLMOnly"),
                ("AllowSavedCredentials", "ConcatenateDefaults_AllowSaved", "AllowSavedCredentials")):
            with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, CRED_DELEG_KEY, 0, write) as k:
                winreg.SetValueEx(k, flag, 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(k, concat, 0, winreg.REG_DWORD, 1)
            with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, CRED_DELEG_KEY + "\\" + sub, 0, write) as k:
                winreg.SetValueEx(k, "1", 0, winreg.REG_SZ, "TERMSRV/*")
        return ("dim", "  \u2714  Policy: saved credentials allowed for TERMSRV/* (incl. NTLM-only / IP targets)")
    except OSError as exc:
        return ("warn", f"  \u26a0  Saved-credential policy NOT set ({exc}). Run the launcher as Administrator "
                        "once - without it Windows ignores saved passwords for IP addresses and prompts.")


def run_elevated_fix(timeout=90):
    """Re-launch this program elevated (one UAC prompt) with --apply-policy, which
    writes the credential-delegation policy, then wait for it to appear.
    Returns True if the policy is now in place."""
    import ctypes
    import time
    from ctypes import wintypes
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, "--apply-policy"
    else:
        exe, params = sys.executable, f'"{os.path.abspath(__file__)}" --apply-policy'
    shell = ctypes.windll.shell32
    shell.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                    wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
    shell.ShellExecuteW.restype = ctypes.c_void_p
    rc = shell.ShellExecuteW(None, "runas", exe, params, None, 0)    # 0 = hidden window
    if (rc or 0) <= 32:                                              # UAC refused / failed
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        if saved_cred_delegation_ok():
            return True
        time.sleep(0.5)
    return False


def apply_rdp_warning_fix():
    """Silence the 'Unknown remote connection' dialogs added to mstsc.exe by
    the April 2026 Windows update.  Returns a list of (level, message)."""
    import winreg
    out = []
    try:   # per-user: first-launch consent screen (no admin needed)
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, TERMINAL_CLIENT_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "RdpLaunchConsentAccepted", 0, winreg.REG_DWORD, 1)
        out.append(("dim", "  \u2714  Registry: first-launch RDP consent accepted (current user)"))
    except OSError as exc:
        out.append(("warn", f"  \u26a0  Could not write RdpLaunchConsentAccepted: {exc}"))
    try:   # per-machine: the per-connection security dialog (needs admin)
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, TS_POLICY_KEY, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.SetValueEx(k, "RedirectionWarningDialogVersion", 0, winreg.REG_DWORD, 1)
        out.append(("dim", "  \u2714  Registry: per-connection warning dialog disabled (machine policy)"))
    except OSError:
        out.append(("warn", "  \u26a0  Per-connection dialog needs Administrator rights. Run the launcher "
                            "as Administrator once, or tick 'Direct mode'."))
    return out


def diagnose_saved_login(hosts, username):
    """Read-only checks for the usual reasons mstsc ignores a saved password.
    Returns a list of (level, message)."""
    import winreg
    out = []

    def reg(root, path, name):
        try:
            with winreg.OpenKey(root, path) as k:
                return winreg.QueryValueEx(k, name)[0]
        except OSError:
            return None

    # 1. Is the credential actually stored?
    for h in hosts:
        p = subprocess.run(["cmdkey", f"/list:TERMSRV/{h}"], capture_output=True, text=True,
                           creationflags=CREATE_NO_WINDOW, check=False)
        found = "TERMSRV/" in p.stdout and "Target:" in p.stdout
        user_line = next((l.strip() for l in p.stdout.splitlines() if "User:" in l), "")
        mark = "\u2714" if found else "\u2718"
        state = user_line or ("present" if found else "MISSING")
        out.append(("ok" if found else "err", f"  {mark}  Stored credential TERMSRV/{h}: {state}"))
        if "Domain Password" in p.stdout:
            out.append(("err", f"  \u2718  TERMSRV/{h} has a 'Domain Password' entry - Credential Guard blocks "
                               "it and mstsc prompts. Click Connect once: the launcher now deletes it."))
    out.append(("dim", f"     Username being sent: {username}"))

    # 2. Client policies that block saved passwords
    ts_client = r"SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services\Client"
    v = reg(winreg.HKEY_LOCAL_MACHINE, ts_client, "DisablePasswordSaving")
    out.append(("err" if v == 1 else "ok",
                "  " + ("\u2718  Policy 'Do not allow passwords to be saved' is ENABLED - remove it"
                        if v == 1 else "\u2714  'Do not allow passwords to be saved' not enforced")))

    # 3. Credential delegation policy
    out.append(("dim", f"     Running as Administrator: {'yes' if is_admin() else 'no'}"))
    ok = saved_cred_delegation_ok()
    out.append(("ok" if ok else "err",
                "  " + ("\u2714  Saved credentials allowed for NTLM-only / IP targets" if ok else
                        "\u2718  Saved credentials NOT allowed for NTLM-only / IP targets "
                        "(run launcher as Administrator, then run: gpupdate /force)")))
    for flag in ("DenySavedCredentials", "DenySavedCredentialsWhenNTLMOnly"):
        if reg(winreg.HKEY_LOCAL_MACHINE, CRED_DELEG_KEY, flag):
            out.append(("err", f"  \u2718  A deny policy ({flag}) is configured - it overrides the allow list"))

    # 4. Credential Guard
    lsa = reg(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\LSA", "LsaCfgFlags")
    out.append(("err" if lsa in (1, 2) else "ok",
                "  " + ("\u2718  Credential Guard is enabled - Windows will NOT use saved passwords for IP/NTLM "
                        "connections. Connect by hostname (Kerberos) or disable Credential Guard."
                        if lsa in (1, 2) else "\u2714  Credential Guard not enabled")))
    out.append(("dim", "     Where does the password box appear?  Before the session (mstsc dialog) = client side "
                       "(checks above).  Inside the remote screen (Windows logon) = the SERVER enforces "
                       "'Always prompt for password upon connection'; fix it on the server."))
    return out


def set_username_hint(host, username):
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, TERMINAL_CLIENT_KEY + "\\Servers\\" + host,
                                0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "UsernameHint", 0, winreg.REG_SZ, username)
    except Exception:
        pass


# ==========================================================================
#  Reusable widgets
# ==========================================================================
class FlatButton(tk.Label):
    """Label-based button with hover colour and an enabled flag."""

    def __init__(self, parent, text, command, bg=SURFACE2, fg=TEXT, hover=None, **kw):
        kw.setdefault("padx", 16)
        kw.setdefault("pady", 7)
        super().__init__(parent, text=text, font=FONT_BODY, bg=bg, fg=fg, cursor="hand2", **kw)
        self._bg, self._fg, self._hover, self._cmd, self._enabled = bg, fg, hover or bg, command, True
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", lambda _e: self._enabled and self.config(bg=self._hover))
        self.bind("<Leave>", lambda _e: self.config(bg=self._bg))

    def _click(self, _e):
        if self._enabled and self._cmd:
            self._cmd()

    def set_enabled(self, on):
        self._enabled = on
        self.config(cursor="hand2" if on else "arrow", fg=self._fg if on else TEXT_MUTED, bg=self._bg)


class CollapsibleSection(tk.Frame):
    """Windows-RDP-style collapsible section with an arrow toggle."""

    def __init__(self, parent, title, bg=SURFACE, border=BORDER):
        super().__init__(parent, bg=bg, highlightbackground=border, highlightthickness=1)
        self._bg, self._expanded = bg, False
        self._hdr = tk.Frame(self, bg=bg, cursor="hand2")
        self._hdr.pack(fill="x")
        self._arrow = tk.Label(self._hdr, text="\u25b6", font=("Segoe UI", 8), bg=bg, fg=PRIMARY)
        self._arrow.pack(side="left", padx=(10, 4), pady=8)
        self._title_lbl = tk.Label(self._hdr, text=title, font=("Segoe UI Semibold", 10),
                                   bg=bg, fg=PRIMARY, anchor="w")
        self._title_lbl.pack(side="left", pady=8)
        self._body = tk.Frame(self, bg=bg)
        for w in (self._hdr, self._arrow, self._title_lbl):
            w.bind("<Button-1>", self._toggle)
            w.bind("<Enter>", lambda _e: self._paint(ACCENT_BG))
            w.bind("<Leave>", lambda _e: self._paint(self._bg))

    def _paint(self, colour):
        for w in (self._hdr, self._arrow, self._title_lbl):
            w.config(bg=colour)

    def _toggle(self, _e=None):
        self._expanded = not self._expanded
        if self._expanded:
            self._arrow.config(text="\u25bc")
            self._body.pack(fill="x")
        else:
            self._arrow.config(text="\u25b6")
            self._body.pack_forget()

    def expand(self):
        if not self._expanded:
            self._toggle()

    def collapse(self):
        if self._expanded:
            self._toggle()

    @property
    def body(self):
        return self._body


class ScrollFrame(tk.Frame):
    """Vertically scrolling container.  Mouse-wheel routing is done by the app
    (it finds the ScrollFrame under the pointer), so it keeps working while the
    pointer is over child widgets."""

    def __init__(self, parent, bg=BG):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0)
        self.sb = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview, bg=SURFACE2,
                               troughcolor=BG, activebackground=BORDER, relief="flat", bd=0)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win, width=e.width))

    def scroll(self, units):
        bbox = self.canvas.bbox("all")
        if bbox and (bbox[3] - bbox[1]) > self.canvas.winfo_height():
            self.canvas.yview_scroll(units, "units")


# ==========================================================================
#  Main application
# ==========================================================================
class RDPLauncher(tk.Tk):
    def __init__(self):
        super().__init__()
        if IS_WIN:
            try:   # crisp text on HiDPI screens
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
        self.title(f"{APP_NAME}  {APP_VERSION}")
        self.configure(bg=BG)
        h = min(980, max(600, self.winfo_screenheight() - 90))
        self.geometry(f"820x{h}")
        self.minsize(680, 560)
        self.resizable(True, True)

        self._ui_queue = queue.Queue()
        self._launching = False
        self._placeholder_on = False
        self._sessions = {}
        self._sess_checkboxes = {}
        self._cfg = {}
        self._elev_declined = True      # no UAC popup by default: Generic credentials do not need it

        self._load_config()
        self._build_ui()
        self._restore_fields()
        self.bind_all("<MouseWheel>", self._on_wheel)
        self.bind_all("<Button-4>", lambda e: self._on_wheel(e, 1))
        self.bind_all("<Button-5>", lambda e: self._on_wheel(e, -1))
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._drain_ui_queue)

    # ------------------------------------------------------------- threading
    def ui(self, fn, *a, **kw):
        """Run fn on the Tk thread (safe to call from worker threads)."""
        self._ui_queue.put((fn, a, kw))

    def _drain_ui_queue(self):
        try:
            while True:
                fn, a, kw = self._ui_queue.get_nowait()
                try:
                    fn(*a, **kw)
                except tk.TclError:
                    pass
        except queue.Empty:
            pass
        self.after(50, self._drain_ui_queue)

    # --------------------------------------------------------------- config
    def _load_config(self):
        self._cfg = {}
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._cfg = data
        except Exception:
            self._cfg = {}

    def _save_config(self):
        pw = self.password_var.get() if self.save_pw_var.get() else ""
        try:
            pw_blob = protect_secret(pw)
        except Exception as exc:       # DPAPI failure must not block connecting
            pw_blob = ""
            self._log(f"  \u26a0  Could not encrypt the password for the config file: {exc}", "warn")
        cfg = {
            "username": self.username_var.get().strip(),
            "domain": self.domain_var.get().strip(),
            "port": self.port_var.get().strip(),
            "display": self.display_var.get(),
            "experience": self.experience_var.get(),
            "nla": self.nla_var.get(),
            "multimon": self.multimon_var.get(),
            "admin": self.admin_var.get(),
            "save_pw": self.save_pw_var.get(),
            "settings_migrated": True,
            "clipboard": self.clipboard_var.get(),
            "suppress_cert": self.suppress_cert_var.get(),
            "suppress_publisher": self.suppress_publisher_var.get(),
            "direct_mode": self.direct_var.get(),
            "pw": pw_blob,
            "targets": self._raw_ip_text(),
        }
        try:
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
            os.replace(tmp, CONFIG_FILE)
        except Exception as exc:
            print("Config save error:", exc)

    def _restore_fields(self):
        c = self._cfg
        self.username_var.set(c.get("username", "Administrator"))
        self.domain_var.set(c.get("domain", ""))
        self.port_var.set(str(c.get("port", "3389")) or "3389")
        label = c.get("display", "Fullscreen")
        if label not in PRESET_LABELS:
            label = "Fullscreen"
        self.display_var.set(label)
        self._disp_idx.set(PRESET_LABELS.index(label))
        self._on_slider()
        exp = c.get("experience", "Auto-detect")
        if exp not in EXPERIENCE_LABELS:
            exp = "Auto-detect"
        self.experience_var.set(exp)
        self._on_experience_change(exp)
        self.nla_var.set(bool(c.get("nla", True)))
        self.multimon_var.set(bool(c.get("multimon", False)))
        self.admin_var.set(bool(c.get("admin", False)))
        self.save_pw_var.set(bool(c.get("save_pw", True)))
        self.suppress_cert_var.set(bool(c.get("suppress_cert", False)))
        self.suppress_publisher_var.set(bool(c.get("suppress_publisher", True)))
        # One-time migration: make remembering passwords and direct mstsc launch
        # the defaults for existing v4 configs as requested.
        if not c.get("settings_migrated", False):
            self.save_pw_var.set(True)
            self.direct_var.set(True)
        else:
            self.direct_var.set(bool(c.get("direct_mode", True)))
        self.clipboard_var.set(bool(c.get("clipboard", True)))
        if self.save_pw_var.get():
            if c.get("pw"):
                restored = unprotect_secret(c["pw"])
                self.password_var.set(restored)
                if not restored:
                    self._log("  \u26a0  A saved password exists but could not be decrypted (config copied from "
                              "another PC/Windows user?). Re-enter it once and it will be saved again.", "warn")
            elif c.get("pw_b64"):          # migrate password from the old v3 config
                try:
                    self.password_var.set(base64.b64decode(c["pw_b64"]).decode("utf-8"))
                except Exception:
                    pass
        targets = c.get("targets", "")
        if targets and targets.strip():
            self.ip_text.delete("1.0", "end")
            self.ip_text.insert("1.0", targets)
            self.ip_text.config(fg=TEXT)
            self._placeholder_on = False
        else:
            self._show_placeholder()

    def _on_close(self):
        self._save_config()
        self.destroy()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        style = ttk.Style(self)
        style.theme_use("default")
        style.configure("D.TNotebook", background=BG, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("D.TNotebook.Tab", background=SURFACE2, foreground=TEXT_MUTED,
                        padding=(18, 10), font=FONT_BODY, borderwidth=0)
        style.map("D.TNotebook.Tab", background=[("selected", SURFACE)], foreground=[("selected", PRIMARY)])

        hdr = tk.Frame(self, bg=BG)
        hdr.pack(fill="x", padx=20, pady=(14, 4))
        row = tk.Frame(hdr, bg=BG)
        row.pack(anchor="w")
        tk.Label(row, text="RDP", font=("Segoe UI Black", 22), bg=BG, fg=PRIMARY).pack(side="left")
        tk.Label(row, text=" Batch Launcher", font=("Segoe UI Light", 22), bg=BG, fg=TEXT).pack(side="left")
        tk.Label(row, text=APP_VERSION, font=FONT_SM, bg=BORDER, fg=TEXT_MUTED, padx=6, pady=1
                 ).pack(side="left", padx=(10, 0), pady=(10, 0))
        tk.Label(hdr, text="Launch \u00b7 Manage \u00b7 Control remote sessions", font=("Segoe UI", 8),
                 bg=BG, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 6))
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x", padx=20, pady=(0, 10))

        self._nb = ttk.Notebook(self, style="D.TNotebook")
        self._nb.pack(fill="both", expand=True, padx=20, pady=(0, 16))
        launch = tk.Frame(self._nb, bg=BG)
        sess = tk.Frame(self._nb, bg=BG)
        self._nb.add(launch, text="  Launch  ")
        self._nb.add(sess, text="  Session Manager  ")
        self._build_launch_tab(launch)
        self._build_session_tab(sess)

    # -- small factories ----------------------------------------------------
    def _card(self, parent, title):
        outer = tk.Frame(parent, bg=SURFACE, bd=0, highlightbackground=BORDER, highlightthickness=1)
        outer.pack(fill="x", pady=(0, 14))
        tk.Label(outer, text=title, font=("Segoe UI Semibold", 10), bg=SURFACE, fg=PRIMARY
                 ).pack(anchor="w", padx=12, pady=(8, 0))
        body = tk.Frame(outer, bg=SURFACE)
        body.pack(fill="x", padx=12, pady=(6, 12))
        return body

    def _lbl(self, parent, text):
        return tk.Label(parent, text=text, font=FONT_LABEL, bg=SURFACE, fg=TEXT_MUTED)

    def _ent(self, parent, var, show=None, width=None):
        kw = dict(textvariable=var, bg=SURFACE2, fg=TEXT, insertbackground=TEXT, relief="flat",
                  highlightthickness=1, highlightbackground=BORDER, highlightcolor=PRIMARY, font=FONT_BODY)
        if show:
            kw["show"] = show
        if width:
            kw["width"] = width
        e = tk.Entry(parent, **kw)
        return e

    def _check(self, parent, text, var, **kw):
        return tk.Checkbutton(parent, text=text, variable=var, bg=SURFACE, fg=TEXT, selectcolor=SURFACE2,
                              activebackground=SURFACE, activeforeground=TEXT, font=FONT_SM, bd=0,
                              cursor="hand2", highlightthickness=0, anchor="w", **kw)

    def _log_widget(self, parent, height):
        frame = tk.Frame(parent, bg=SURFACE)
        frame.pack(fill="both", expand=True)
        w = tk.Text(frame, height=height, font=FONT_MONO, bg=ACCENT_BG, fg=TEXT, state="disabled",
                    relief="flat", bd=0, selectbackground=PRIMARY, wrap="word")
        sb = tk.Scrollbar(frame, command=w.yview, bg=SURFACE2, troughcolor=BG, relief="flat", bd=0)
        w.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        w.pack(side="left", fill="both", expand=True)
        for tag, colour in (("ok", SUCCESS), ("err", ERROR), ("warn", WARNING), ("info", PRIMARY),
                            ("dim", TEXT_MUTED)):
            w.tag_config(tag, foreground=colour)
        return w

    # -- Launch tab -----------------------------------------------------------
    def _build_launch_tab(self, parent):
        sf = ScrollFrame(parent)
        sf.pack(fill="both", expand=True)
        self._launch_scroll = sf
        body = tk.Frame(sf.inner, bg=BG)
        body.pack(fill="both", expand=True, pady=(12, 0), padx=(0, 6))

        # credentials
        cred = self._card(body, "  Credentials")
        cred.columnconfigure(1, weight=1)
        self.username_var = tk.StringVar(value="Administrator")
        self.password_var = tk.StringVar()
        self.domain_var = tk.StringVar()
        self.port_var = tk.StringVar(value="3389")
        self.show_pw = tk.BooleanVar(value=False)
        self.save_pw_var = tk.BooleanVar(value=True)

        self._lbl(cred, "Username").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=(0, 6))
        self._ent(cred, self.username_var).grid(row=0, column=1, sticky="ew", pady=(0, 6), ipady=4, columnspan=2)
        self._lbl(cred, "Password").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=(0, 6))
        self._pw_entry = self._ent(cred, self.password_var, show="\u25cf")
        self._pw_entry.grid(row=1, column=1, sticky="ew", pady=(0, 6), ipady=4)
        tk.Checkbutton(cred, text="Show", variable=self.show_pw, command=self._toggle_pw, bg=SURFACE,
                       fg=TEXT_MUTED, selectcolor=SURFACE2, activebackground=SURFACE, font=FONT_SM,
                       bd=0, cursor="hand2").grid(row=1, column=2, padx=(8, 0), pady=(0, 6))
        self._lbl(cred, "Domain").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=(0, 6))
        self._ent(cred, self.domain_var).grid(row=2, column=1, sticky="ew", pady=(0, 6), ipady=4, columnspan=2)
        self._lbl(cred, "RDP Port").grid(row=3, column=0, sticky="w", padx=(0, 10))
        self._ent(cred, self.port_var, width=8).grid(row=3, column=1, sticky="w", ipady=4)
        self._check(cred, "Remember password  (encrypted with Windows DPAPI in rdp_config.json)",
                    self.save_pw_var).grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))

        # targets
        tgt = self._card(body, "  Target IP Addresses")
        tk.Label(tgt, text="One per line  \u00b7  Custom port: 10.0.0.5:3390  \u00b7  # lines are ignored",
                 font=("Segoe UI", 8), bg=SURFACE, fg=TEXT_MUTED).pack(anchor="w", pady=(0, 6))
        tf = tk.Frame(tgt, bg=SURFACE)
        tf.pack(fill="x")
        self.ip_text = tk.Text(tf, height=8, font=FONT_MONO, bg=SURFACE2, fg=TEXT, insertbackground=TEXT,
                               relief="flat", bd=0, selectbackground=PRIMARY, selectforeground="#fff",
                               wrap="none", undo=True)
        sb = tk.Scrollbar(tf, command=self.ip_text.yview, bg=SURFACE2, troughcolor=BG,
                          activebackground=BORDER, relief="flat", bd=0)
        self.ip_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.ip_text.pack(side="left", fill="x", expand=True)
        self.ip_text.bind("<FocusIn>", self._on_ip_focus_in)
        self.ip_text.bind("<FocusOut>", self._on_ip_focus_out)
        self.ip_text.bind("<Control-Return>", lambda _e: (self._connect_all(), "break")[1])
        btns = tk.Frame(tgt, bg=SURFACE)
        btns.pack(fill="x", pady=(10, 0))
        self._connect_btn = FlatButton(btns, "  Connect All", self._connect_all, bg=PRIMARY, fg="#fff", hover=PRIMARY_H)
        self._connect_btn.pack(side="left")
        FlatButton(btns, "Clear", self._clear_ips, bg=SURFACE2, hover=BORDER).pack(side="left", padx=(8, 0))
        FlatButton(btns, "Load File\u2026", self._load_file, bg=SURFACE2, hover=BORDER).pack(side="left", padx=(8, 0))
        FlatButton(btns, "Forget saved logins", self._forget_logins, bg=SURFACE2, hover=BORDER
                   ).pack(side="left", padx=(8, 0))
        FlatButton(btns, "Diagnose", self._diagnose, bg=SURFACE2, hover=BORDER
                   ).pack(side="left", padx=(8, 0))
        self.status_var = tk.StringVar(value="Ready")
        tk.Label(tgt, textvariable=self.status_var, font=FONT_SM, bg=SURFACE, fg=TEXT_MUTED
                 ).pack(anchor="w", pady=(8, 0))

        # collapsible sections
        self._disp_section = CollapsibleSection(body, "  Display Configuration")
        self._disp_section.pack(fill="x", pady=(0, 8))
        self._build_display_body(self._disp_section.body)
        self._exp_section = CollapsibleSection(body, "  Experience  (Connection Performance)")
        self._exp_section.pack(fill="x", pady=(0, 14))
        self._build_experience_body(self._exp_section.body)

        # log
        logc = self._card(body, "  Connection Log")
        FlatButton(logc, "Clear Log", self._clear_log, bg=SURFACE2, hover=BORDER, padx=10, pady=3
                   ).pack(anchor="e", pady=(0, 6))
        self.log = self._log_widget(logc, 9)

        self._scroll_text(self.ip_text)
        self._scroll_text(self.log)

    def _build_display_body(self, parent):
        f = tk.Frame(parent, bg=SURFACE)
        f.pack(fill="x", padx=14, pady=8)
        self.display_var = tk.StringVar(value="Fullscreen")
        self._disp_idx = tk.IntVar(value=0)
        top = tk.Frame(f, bg=SURFACE)
        top.pack(fill="x", pady=(0, 4))
        self._disp_label = tk.Label(top, text="Fullscreen", font=("Segoe UI Semibold", 10), bg=SURFACE,
                                    fg=PRIMARY, width=14, anchor="w")
        self._disp_label.pack(side="left", padx=(0, 8))
        # one slider step per preset; 0 = Fullscreen ... end = Small
        tk.Label(top, text="Fullscreen", font=("Segoe UI", 8), bg=SURFACE, fg=TEXT_MUTED).pack(side="left")
        self._slider = tk.Scale(top, variable=self._disp_idx, from_=0, to=len(DISPLAY_PRESETS) - 1,
                                orient="horizontal", showvalue=False, length=300, sliderlength=18,
                                bg=SURFACE, troughcolor=SURFACE2, activebackground=PRIMARY,
                                highlightthickness=0, bd=0, command=self._on_slider)
        self._slider.pack(side="left", padx=8)
        tk.Label(top, text="Small", font=("Segoe UI", 8), bg=SURFACE, fg=TEXT_MUTED).pack(side="left")
        om = tk.OptionMenu(f, self.display_var, *PRESET_LABELS, command=self._on_dropdown)
        om.config(bg=SURFACE2, fg=TEXT, activebackground=ACCENT_BG, activeforeground=TEXT, relief="flat",
                  highlightthickness=0, font=FONT_SM, bd=0, indicatoron=True, cursor="hand2")
        om["menu"].config(bg=SURFACE2, fg=TEXT, font=FONT_SM, activebackground=PRIMARY)
        om.pack(anchor="w", pady=(0, 8))
        self.nla_var = tk.BooleanVar(value=True)
        self.multimon_var = tk.BooleanVar(value=False)
        self.admin_var = tk.BooleanVar(value=False)
        row = tk.Frame(f, bg=SURFACE)
        row.pack(fill="x", pady=(0, 6))
        for text, var in (("NLA (Secure)", self.nla_var), ("Multi-Monitor", self.multimon_var),
                          ("Admin Session", self.admin_var)):
            self._check(row, text, var).pack(side="left", padx=(0, 20))

    def _build_experience_body(self, parent):
        f = tk.Frame(parent, bg=SURFACE)
        f.pack(fill="x", padx=14, pady=8)
        left = tk.Frame(f, bg=SURFACE)
        left.pack(side="left", fill="y", padx=(0, 24))
        self._lbl(left, "Connection speed:").pack(anchor="w", pady=(0, 4))
        self.experience_var = tk.StringVar(value="Auto-detect")
        om = tk.OptionMenu(left, self.experience_var, *EXPERIENCE_LABELS, command=self._on_experience_change)
        om.config(bg=SURFACE2, fg=TEXT, activebackground=ACCENT_BG, activeforeground=TEXT, relief="flat",
                  highlightthickness=0, font=FONT_SM, bd=0, indicatoron=True, cursor="hand2", width=20, anchor="w")
        om["menu"].config(bg=SURFACE2, fg=TEXT, font=FONT_SM, activebackground=PRIMARY)
        om.pack(anchor="w")
        right = tk.Frame(f, bg=SURFACE)
        right.pack(side="left", fill="both", expand=True)
        self._lbl(right, "Allow the following:").pack(anchor="w", pady=(0, 4))
        self.exp_wallpaper_var = tk.BooleanVar()
        self.exp_font_var = tk.BooleanVar()
        self.exp_desktop_comp_var = tk.BooleanVar()
        self.exp_themes_var = tk.BooleanVar()
        self.exp_animations_var = tk.BooleanVar()
        self.exp_cursor_var = tk.BooleanVar()
        grid = tk.Frame(right, bg=SURFACE)
        grid.pack(anchor="w")
        items = [("Desktop background", self.exp_wallpaper_var), ("Font smoothing", self.exp_font_var),
                 ("Desktop composition", self.exp_desktop_comp_var), ("Visual styles (themes)", self.exp_themes_var),
                 ("Menu / window animations", self.exp_animations_var), ("Bitmap caching", self.exp_cursor_var)]
        for i, (text, var) in enumerate(items):
            r, c = divmod(i, 2)
            self._check(grid, text, var).grid(row=r, column=c, sticky="w", padx=(0, 18), pady=1)

        tk.Frame(parent, bg=BORDER, height=1).pack(fill="x", pady=(6, 0))
        w = tk.Frame(parent, bg=SURFACE)
        w.pack(fill="x", padx=14, pady=(10, 8))
        tk.Label(w, text="Connection warnings", font=("Segoe UI", 8, "bold"), bg=SURFACE, fg=TEXT_MUTED
                 ).pack(anchor="w", pady=(0, 2))
        self.suppress_publisher_var = tk.BooleanVar(value=True)
        self.suppress_cert_var = tk.BooleanVar(value=False)
        self.direct_var = tk.BooleanVar(value=True)
        self.clipboard_var = tk.BooleanVar(value=True)
        self._check(w, "Suppress \"Unknown remote connection / publisher\" dialog  "
                       "(registry fix for the April 2026 mstsc update)", self.suppress_publisher_var).pack(anchor="w")
        self._check(w, "Suppress certificate warning  (connect without server-authentication prompt)",
                    self.suppress_cert_var).pack(anchor="w")
        self._check(w, "Enable clipboard redirection in .rdp-file mode (copy/paste)",
                    self.clipboard_var).pack(anchor="w")
        self._check(w, "Direct mode  (recommended: mstsc /v:host avoids the unsigned .rdp warning; "
                       "uses Windows clipboard policy and ignores Experience settings)", self.direct_var).pack(anchor="w")
        tk.Label(w, text="The per-connection dialog is a machine-wide policy: it needs the launcher to run as "
                         "Administrator once, or use Direct mode.", font=("Segoe UI", 8), bg=SURFACE,
                 fg=TEXT_MUTED, justify="left", wraplength=640).pack(anchor="w", pady=(4, 6))
        FlatButton(w, "Apply warning fix now", self._apply_fix_now, bg=SURFACE2, hover=BORDER, padx=10, pady=3
                   ).pack(anchor="w")

    def _on_experience_change(self, value):
        p = EXPERIENCE_PRESETS.get(value, EXPERIENCE_PRESETS["Auto-detect"])
        self.exp_wallpaper_var.set(bool(p["wallpaper"]))
        self.exp_font_var.set(bool(p["font_smoothing"]))
        self.exp_desktop_comp_var.set(bool(p["desktop_comp"]))
        self.exp_themes_var.set(bool(p["themes"]))
        self.exp_animations_var.set(bool(p["animations"]))
        self.exp_cursor_var.set(bool(p["cursor_bitmaps"]))

    # -- Session tab ----------------------------------------------------------
    def _build_session_tab(self, parent):
        sf = ScrollFrame(parent)
        sf.pack(fill="both", expand=True)
        self._sess_scroll = sf
        body = tk.Frame(sf.inner, bg=BG)
        body.pack(fill="both", expand=True, padx=(0, 6))
        tk.Label(body, text="Scan active RDP sessions on the target machines.\n"
                            "Then send Shutdown or Restart to all or selected hosts.",
                 font=FONT_SM, bg=BG, fg=TEXT_MUTED, justify="left").pack(anchor="w", padx=2, pady=(14, 8))

        card = self._card(body, "  Connected Sessions")
        bar = tk.Frame(card, bg=SURFACE)
        bar.pack(fill="x", pady=(0, 8))
        self._scan_btn = FlatButton(bar, "  Scan Sessions", self._scan_sessions, bg=PRIMARY, fg="#fff", hover=PRIMARY_H)
        self._scan_btn.pack(side="left")
        FlatButton(bar, "Refresh", self._scan_sessions, bg=SURFACE2, hover=BORDER).pack(side="left", padx=(8, 0))
        self.scan_status_var = tk.StringVar(value="Press Scan to detect active sessions")
        tk.Label(bar, textvariable=self.scan_status_var, font=FONT_SM, bg=SURFACE, fg=TEXT_MUTED
                 ).pack(side="right")
        self._session_frame = tk.Frame(card, bg=SURFACE2, highlightbackground=BORDER, highlightthickness=1)
        self._session_frame.pack(fill="x")
        self._show_sess_placeholder()

        cmd = self._card(body, "  Send Command")
        row = tk.Frame(cmd, bg=SURFACE)
        row.pack(fill="x")
        FlatButton(row, "  Shutdown Selected", lambda: self._send_command("shutdown"), bg="#8b3a3a",
                   hover=ERROR).pack(side="left")
        FlatButton(row, "  Restart Selected", lambda: self._send_command("restart"), bg="#3a5a8b",
                   hover=PRIMARY).pack(side="left", padx=(8, 0))
        row2 = tk.Frame(cmd, bg=SURFACE)
        row2.pack(fill="x", pady=(8, 0))
        FlatButton(row2, "Shutdown ALL", lambda: self._send_command("shutdown", all_hosts=True), bg="#2a1a1a",
                   hover="#8b3a3a", width=14).pack(side="left")
        FlatButton(row2, "Restart ALL", lambda: self._send_command("restart", all_hosts=True), bg="#1a1a2a",
                   hover="#3a5a8b", width=14).pack(side="left", padx=(8, 0))

        logc = self._card(body, "  Command Log")
        self.cmd_log = self._log_widget(logc, 8)
        self._scroll_text(self.cmd_log)

    def _show_sess_placeholder(self):
        for w in self._session_frame.winfo_children():
            w.destroy()
        tk.Label(self._session_frame, text="No sessions found yet. Click Scan Sessions.", font=FONT_SM,
                 bg=SURFACE2, fg=TEXT_MUTED).pack(pady=14)

    # -- mouse wheel ----------------------------------------------------------
    def _scroll_text(self, widget):
        """Let a Text widget scroll itself without also scrolling the page."""
        def wheel(e):
            d = getattr(e, "delta", 0)
            widget.yview_scroll(-1 if d > 0 else 1, "units")
            return "break"
        widget.bind("<MouseWheel>", wheel)
        widget.bind("<Button-4>", lambda e: (widget.yview_scroll(-1, "units"), "break")[1])
        widget.bind("<Button-5>", lambda e: (widget.yview_scroll(1, "units"), "break")[1])

    def _on_wheel(self, event, direction=None):
        w = event.widget
        while isinstance(w, tk.Misc):
            if isinstance(w, ScrollFrame):
                if direction is None:
                    direction = 1 if getattr(event, "delta", 0) > 0 else -1
                w.scroll(-direction)
                return
            w = w.master

    # -- placeholder / small handlers ----------------------------------------
    def _show_placeholder(self):
        self.ip_text.delete("1.0", "end")
        self.ip_text.insert("1.0", IP_PLACEHOLDER)
        self.ip_text.config(fg=TEXT_MUTED)
        self._placeholder_on = True

    def _on_ip_focus_in(self, _e=None):
        if self._placeholder_on:
            self.ip_text.delete("1.0", "end")
            self.ip_text.config(fg=TEXT)
            self._placeholder_on = False

    def _on_ip_focus_out(self, _e=None):
        if not self.ip_text.get("1.0", "end").strip():
            self._show_placeholder()

    def _raw_ip_text(self):
        return "" if self._placeholder_on else self.ip_text.get("1.0", "end").strip()

    def _toggle_pw(self):
        self._pw_entry.config(show="" if self.show_pw.get() else "\u25cf")

    def _log(self, msg, tag="info"):
        self.ui(self._append, self.log, msg, tag)

    def _cmd_log(self, msg, tag="info"):
        self.ui(self._append, self.cmd_log, msg, tag)

    @staticmethod
    def _append(widget, msg, tag):
        widget.config(state="normal")
        widget.insert("end", msg + "\n", tag)
        widget.see("end")
        widget.config(state="disabled")

    def _set_status(self, msg):
        self.ui(self.status_var.set, msg)

    def _clear_ips(self):
        self._show_placeholder()

    def _clear_log(self):
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.config(state="disabled")

    def _load_file(self):
        path = filedialog.askopenfilename(title="Open IP list",
                                          filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                data = f.read()
        except OSError as exc:
            messagebox.showerror("Cannot open file", str(exc))
            return
        self.ip_text.config(fg=TEXT)
        self.ip_text.delete("1.0", "end")
        self.ip_text.insert("1.0", data)
        self._placeholder_on = False
        self._log(f"Loaded: {os.path.basename(path)}", "dim")

    def _on_slider(self, _=None):
        label = PRESET_LABELS[self._disp_idx.get()]
        self.display_var.set(label)
        self._disp_label.config(text=label)

    def _on_dropdown(self, value):
        self._disp_idx.set(PRESET_LABELS.index(value))
        self._disp_label.config(text=value)

    def _get_targets(self):
        return parse_targets(self._raw_ip_text(), self.port_var.get().strip() or "3389")

    def _apply_fix_now(self):
        if not IS_WIN:
            messagebox.showinfo("Windows only", "This fix only applies to Windows.")
            return
        for tag, msg in apply_rdp_warning_fix():
            self._log(msg, tag)
        tag, msg = apply_cred_delegation_fix()
        self._log(msg, tag)

    def _diagnose(self):
        if not IS_WIN:
            messagebox.showinfo("Windows only", "Diagnostics only apply to Windows.")
            return
        targets, _ = self._get_targets()
        hosts = [h for h, _p in targets] or []
        user = full_username(self.username_var.get(), self.domain_var.get())
        self._log("\u2500\u2500 Saved-login diagnostics \u2500\u2500", "info")
        for tag, msg in diagnose_saved_login(hosts, user):
            self._log(msg, tag)

    def _forget_logins(self):
        targets, _ = self._get_targets()
        if not targets:
            messagebox.showinfo("No IPs", "Add the IPs whose saved logins you want to remove.")
            return
        if not messagebox.askyesno("Forget saved logins",
                                   f"Remove the saved Windows credentials for {len(targets)} host(s)?"):
            return
        if IS_WIN:
            for host, _p in targets:
                forget_rdp_credential(format_address(host, _p), lookup_host=host)
        self._log(f"Removed saved logins for {len(targets)} host(s).", "dim")

    # ----------------------------------------------------------- launching
    def _snapshot(self):
        label = self.display_var.get()
        exp_name = self.experience_var.get()
        return {
            "username": self.username_var.get().strip(),
            "password": self.password_var.get().strip("\r\n"),
            "domain": self.domain_var.get().strip(),
            "display": PRESET_MAP.get(label),
            "nla": self.nla_var.get(),
            "multimon": self.multimon_var.get(),
            "admin": self.admin_var.get(),
            "exp_name": exp_name,
            "exp_lines": experience_lines(
                exp_name, self.exp_wallpaper_var.get(), self.exp_font_var.get(),
                self.exp_desktop_comp_var.get(), self.exp_themes_var.get(),
                self.exp_animations_var.get(), self.exp_cursor_var.get()),
            "suppress_cert": self.suppress_cert_var.get(),
            "suppress_publisher": self.suppress_publisher_var.get(),
            "direct": self.direct_var.get(),
            "clipboard": self.clipboard_var.get(),
        }

    def _connect_all(self):
        if self._launching:
            return
        targets, errors = self._get_targets()
        if errors:
            messagebox.showwarning("Check the IP list", "These entries were skipped:\n\n" + "\n".join(errors[:12]))
        if not targets:
            if not errors:
                messagebox.showwarning("No IPs", "Please enter at least one IP address.")
            return
        opts = self._snapshot()
        if not opts["username"]:
            messagebox.showwarning("Missing", "Username cannot be empty.")
            return
        if IS_WIN and not opts["password"]:
            self._log("  \u26a0  Password box is empty - nothing can be saved, so Windows will ask for it.", "warn")
        opts["elevate"] = False
        if (IS_WIN and opts["password"] and not self._elev_declined
                and not is_admin() and not saved_cred_delegation_ok()):
            if messagebox.askyesno(
                    "One-time setup needed",
                    "Windows refuses to use a saved password when you connect by IP address, so every VPS "
                    "would ask for the password again.\n\n"
                    "Fixing it is a one-time Windows setting (\"Allow delegating saved credentials\") and "
                    "needs Administrator approval.\n\n"
                    "Click Yes, then approve the Windows (UAC) prompt."):
                opts["elevate"] = True
            else:
                self._elev_declined = True
        self._save_config()
        self._launching = True
        self._connect_btn.set_enabled(False)
        self._set_status(f"Launching {len(targets)} connection(s)\u2026")
        self._log(f"\u2500\u2500 Launching {len(targets)} RDP session(s) \u2500\u2500", "info")
        threading.Thread(target=self._launch_all, args=(targets, opts), daemon=True).start()

    def _launch_all(self, targets, opts):
        ok = fail = 0
        try:
            if IS_WIN and opts["suppress_publisher"]:
                for tag, msg in apply_rdp_warning_fix():
                    self._log(msg, tag)
            if IS_WIN and not saved_cred_delegation_ok():
                if is_admin():
                    tag, msg = apply_cred_delegation_fix()
                    self._log(msg, tag)
                elif opts.get("elevate"):
                    self._log("  \u2026  Waiting for Administrator approval (UAC prompt)...", "dim")
                    if run_elevated_fix():
                        self._log("  \u2714  Policy: saved credentials allowed for IP/NTLM targets", "ok")
                    else:
                        self._log("  \u2718  Policy was not applied (UAC declined or timed out). Windows will "
                                  "keep asking for the password on IP connections.", "err")
                else:
                    self._log("  \u2139  Optional Windows policy not set (only matters if mstsc still asks: "
                              "run as Administrator once, or use the Diagnose button).", "dim")
            # check all ports in parallel so one dead host doesn't stall the rest
            with ThreadPoolExecutor(max_workers=min(32, len(targets))) as pool:
                reach = list(pool.map(lambda t: self._port_open(*t), targets))
            for (host, port), up in zip(targets, reach):
                addr = format_address(host, port)
                if not up:
                    self._log(f"  \u26a0  {addr}: port {port} not reachable right now (launching anyway)", "warn")
                try:
                    if IS_WIN:
                        self._launch_windows(host, port, opts)
                    else:
                        self._launch_unix(host, port, opts)
                    self._sessions[addr] = {"ip": host, "port": port, "status": "Launched"}
                    self._log(f"  \u2714  {addr}", "ok")
                    ok += 1
                except FileNotFoundError:
                    need = "mstsc" if IS_WIN else "xfreerdp"
                    self._log(f"  \u2718  {addr}  \u2014  '{need}' not found", "err")
                    fail += 1
                except Exception as exc:
                    self._log(f"  \u2718  {addr}  \u2014  {exc}", "err")
                    fail += 1
                threading.Event().wait(0.35)    # stagger so windows don't fight for focus
        except Exception as exc:
            self._log(f"  \u2718  Unexpected error: {exc}", "err")
        finally:
            summary = f"Done: {ok} launched" + (f", {fail} failed" if fail else "")
            self._log(f"\u2500\u2500 {summary} \u2500\u2500", "warn" if fail else "ok")
            self._set_status(summary)
            self.ui(self._finish_launch)

    def _finish_launch(self):
        self._launching = False
        self._connect_btn.set_enabled(True)

    @staticmethod
    def _port_open(host, port, timeout=2.5):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _launch_windows(self, host, port, o):
        addr = format_address(host, port)
        user = full_username(o["username"], o["domain"])
        if o["password"]:
            # mstsc looks up TERMSRV/<host>; some builds include the port, so
            # store both forms when a custom port is used.
            names = [host] if addr == host else [host, addr]
            for name in names:
                try:
                    store_rdp_credential(name, user, o["password"])
                except Exception as exc:
                    self._log(f"  \u26a0  Saved login problem: {exc}", "warn")
        set_username_hint(host, user)
        if o["direct"]:
            cmd = ["mstsc", f"/v:{addr}"]
            if o["display"] is None:
                cmd.append("/f")
            else:
                cmd += [f"/w:{o['display'][0]}", f"/h:{o['display'][1]}"]
            if o["admin"]:
                cmd.append("/admin")
            if o["multimon"]:
                cmd.append("/multimon")
            subprocess.Popen(cmd)
            return
        text = build_rdp(addr, user, o["display"], o["nla"], o["multimon"], o["admin"],
                         o["exp_lines"], o["suppress_cert"], o["clipboard"])
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", addr)
        path = os.path.join(tempfile.gettempdir(), f"rdp_{safe}.rdp")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        subprocess.Popen(["mstsc", path])
        # mstsc reads the file immediately; remove it afterwards
        t = threading.Timer(90, lambda: os.path.exists(path) and os.remove(path))
        t.daemon = True
        t.start()

    def _launch_unix(self, host, port, o):
        exe = shutil.which("xfreerdp3") or "xfreerdp"
        user = full_username(o["username"], o["domain"])
        cmd = [exe, f"/v:{format_address(host, port)}", f"/u:{user}"]
        if o["password"]:
            cmd.append(f"/p:{o['password']}")
        cmd.append("/log-level:OFF")
        if o["suppress_cert"]:
            cmd.append("/cert-ignore")
        if o["display"] is None:
            cmd.append("/f")
        else:
            cmd += [f"/w:{o['display'][0]}", f"/h:{o['display'][1]}"]
        ct = EXPERIENCE_PRESETS.get(o["exp_name"], EXPERIENCE_PRESETS["Auto-detect"])["conn_type"]
        cmd.append(f"/network:{XFREERDP_NETWORK[ct]}")
        if not o["nla"]:
            cmd.append("-sec-nla")
        if o["admin"]:
            cmd.append("/admin")
        if o["multimon"]:
            cmd.append("/multimon")
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ------------------------------------------------------------ sessions
    def _scan_sessions(self):
        targets, _ = self._get_targets()
        if not targets:
            targets = [(v["ip"], v["port"]) for v in self._sessions.values()]
        if not targets:
            messagebox.showinfo("No IPs", "Add IPs in the Launch tab first, or connect to some machines.")
            return
        self._scan_btn.set_enabled(False)
        self.scan_status_var.set("Scanning\u2026")
        threading.Thread(target=self._do_scan, args=(targets,), daemon=True).start()

    def _scan_one(self, target):
        host, port = target
        res = {"address": host, "ip": host, "port": port, "sessions": [], "reachable": False}
        if IS_WIN:
            try:
                p = subprocess.run(["qwinsta", f"/server:{host}"], capture_output=True, text=True,
                                   timeout=12, creationflags=CREATE_NO_WINDOW)
                if p.returncode == 0 and p.stdout.strip():
                    res["sessions"] = parse_qwinsta(p.stdout)
                    res["reachable"] = True
                    return res
                res["error"] = (p.stderr or p.stdout or "").strip().splitlines()[-1:] or ["qwinsta failed"]
                res["error"] = res["error"][0]
            except subprocess.TimeoutExpired:
                res["error"] = "timeout"
            except Exception as exc:
                res["error"] = str(exc)
        # fall back to a plain TCP check of the RDP port
        if self._port_open(host, port, 3):
            res["reachable"] = True
            res.setdefault("error", "rdp port open")
        return res

    def _do_scan(self, targets):
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            results = list(pool.map(self._scan_one, targets))
        self.ui(self._render_sessions, results)

    def _render_sessions(self, results):
        self._scan_btn.set_enabled(True)
        for w in self._session_frame.winfo_children():
            w.destroy()
        self._sess_checkboxes = {}
        up = sum(1 for r in results if r["reachable"])
        self.scan_status_var.set(f"Found {up} reachable host(s) out of {len(results)}" if results else "No results.")
        if not results:
            self._show_sess_placeholder()
            return
        head = tk.Frame(self._session_frame, bg=SURFACE2)
        head.pack(fill="x")
        for text, width in (("", 3), ("Address", 18), ("Sessions", 12), ("Users", 22), ("Status", 10)):
            tk.Label(head, text=text, font=("Segoe UI Semibold", 8), bg=SURFACE2, fg=TEXT_MUTED, width=width,
                     anchor="w").pack(side="left", padx=(6, 0), pady=(4, 2))
        for r in results:
            row = tk.Frame(self._session_frame, bg=SURFACE2, highlightbackground=BORDER, highlightthickness=0)
            row.pack(fill="x", pady=(1, 0))
            var = tk.BooleanVar(value=False)
            self._sess_checkboxes[r["address"]] = (var, r)
            tk.Checkbutton(row, variable=var, bg=SURFACE2, selectcolor=SURFACE, activebackground=SURFACE2,
                           highlightthickness=0, bd=0).pack(side="left", padx=(6, 6))
            tk.Label(row, text=r["address"], font=FONT_MONO, bg=SURFACE2, fg=TEXT, width=18, anchor="w"
                     ).pack(side="left")
            live = [s for s in r["sessions"] if s["user"]]
            count = f"{len(live)} session(s)" if r["sessions"] else ("\u2014" if r.get("error") else "0 session(s)")
            tk.Label(row, text=count, font=FONT_MONO, bg=SURFACE2, fg=TEXT_MUTED, width=12, anchor="w"
                     ).pack(side="left", padx=(6, 0))
            users = ", ".join(sorted({s["user"] for s in live})) or "\u2014"
            tk.Label(row, text=users[:22], font=FONT_MONO, bg=SURFACE2, fg=TEXT_MUTED, width=22, anchor="w"
                     ).pack(side="left", padx=(6, 0))
            tk.Label(row, text="\u25cf " + ("Online" if r["reachable"] else "Unreachable"), font=FONT_MONO,
                     bg=SURFACE2, fg=SUCCESS if r["reachable"] else ERROR, anchor="w").pack(side="left", padx=(6, 0))

    def _send_command(self, action, all_hosts=False):
        if not self._sess_checkboxes:
            messagebox.showinfo("No Sessions", "Scan sessions first from the Session Manager tab.")
            return
        if all_hosts:
            targets = [r["ip"] for _v, r in self._sess_checkboxes.values()]
            if not messagebox.askyesno("Confirm", f"Send {action.upper()} to ALL {len(targets)} host(s)?\n"
                                                  "This cannot be undone."):
                return
        else:
            targets = [r["ip"] for v, r in self._sess_checkboxes.values() if v.get()]
            if not targets:
                messagebox.showwarning("None Selected", "Check at least one host in the session list.")
                return
            if not messagebox.askyesno("Confirm", f"Send {action.upper()} to {len(targets)} selected host(s)?\n"
                                                  "This cannot be undone."):
                return
        threading.Thread(target=self._do_send_command, args=(targets, action, self.username_var.get().strip()),
                         daemon=True).start()

    def _do_send_command(self, targets, action, ssh_user=""):
        for host in targets:
            try:
                if IS_WIN:
                    flag = "/s" if action == "shutdown" else "/r"
                    p = subprocess.run(["shutdown", flag, "/m", f"\\\\{host}", "/t", "0", "/f"],
                                       capture_output=True, text=True, timeout=25,
                                       creationflags=CREATE_NO_WINDOW)
                else:
                    verb = "halt" if action == "shutdown" else "reboot"
                    dest = f"{ssh_user}@{host}" if ssh_user else host
                    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", dest,
                                        "sudo -n " + verb], capture_output=True, text=True, timeout=25)
                if p.returncode == 0:
                    self._cmd_log(f"  \u2714  {action.capitalize()} sent \u2192 {host}", "ok")
                else:
                    msg = (p.stderr or p.stdout or "failed").strip().splitlines()
                    self._cmd_log(f"  \u2718  {host}  \u2014  {msg[0] if msg else 'failed'}", "err")
            except subprocess.TimeoutExpired:
                self._cmd_log(f"  \u2718  {host}  \u2014  timed out", "err")
            except FileNotFoundError as exc:
                self._cmd_log(f"  \u2718  {host}  \u2014  {exc.filename or 'command'} not found", "err")
            except Exception as exc:
                self._cmd_log(f"  \u2718  {host}  \u2014  {exc}", "err")


if __name__ == "__main__":
    if "--apply-policy" in sys.argv:          # elevated helper: no GUI, just set the policies
        if IS_WIN:
            apply_rdp_warning_fix()
            apply_cred_delegation_fix()
        sys.exit(0)
    app = RDPLauncher()
    app.mainloop()
