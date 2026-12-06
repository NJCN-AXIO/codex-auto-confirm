#!/usr/bin/env python3
"""
Codex CLI auto confirm.

F9 toggles auto-confirm. F10 exits.
Terminal approvals require a current semantic UIA menu. Recovery requires a
current error snapshot. Window titles alone never authorize an Enter keypress.
"""

from __future__ import annotations

__version__ = "1.4.2"

import copy
import ctypes
import hashlib
import json
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from ctypes import wintypes

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
# HWND-returning APIs must stay pointer-sized on 64-bit Windows.  Leaving
# ctypes' default c_int return type here can truncate a live terminal handle
# before target resolution or foreground checks compare it.
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindow.restype = wintypes.HWND
user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetParent.restype = wintypes.HWND
user32.GetParent.argtypes = (wintypes.HWND,)
user32.GetWindowTextLengthW.restype = wintypes.INT
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextW.restype = wintypes.INT
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, wintypes.INT)
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = (wintypes.HWND,)
user32.GetClassNameW.restype = wintypes.INT
user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, wintypes.INT)
WINDOW_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.restype = wintypes.BOOL
user32.EnumWindows.argtypes = (WINDOW_ENUM_PROC, wintypes.LPARAM)
user32.EnumChildWindows.restype = wintypes.BOOL
user32.EnumChildWindows.argtypes = (wintypes.HWND, WINDOW_ENUM_PROC, wintypes.LPARAM)
user32.PostMessageW.restype = wintypes.BOOL
user32.PostMessageW.argtypes = (
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
)
user32.PeekMessageW.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = (
    ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
)
user32.AttachThreadInput.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
# Win32 HANDLEs are pointer-sized.  ctypes defaults undeclared return values
# to c_int, which truncates CreateMutexW handles on 64-bit Python and can make
# the singleton guard fail to release or distinguish an existing owner.
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.GetLastError.restype = wintypes.DWORD
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
)
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetTickCount.restype = wintypes.DWORD

TARGET_TITLE = os.environ.get("CODEX_AUTO_CONFIRM_TITLE", "codex").lower()
ACTION_REQUIRED_TITLE = os.environ.get("CODEX_AUTO_CONFIRM_ACTION_TITLE", "Action Required").lower()
IDLE_SECONDS = 1.2
LOOP_SECONDS = 0.15
NOT_FOUND_SLEEP_SECONDS = 0.15
retry_enter_seconds_raw = os.environ.get("CODEX_AUTO_CONFIRM_RETRY_SECONDS", "2.0")
RETRY_ENTER_SECONDS = float(retry_enter_seconds_raw) if retry_enter_seconds_raw else None
RECOVERY_POLL_SECONDS = max(
    0.1,
    float(os.environ.get("CODEX_AUTO_CONFIRM_RECOVERY_POLL_SECONDS", "0.25")),
)
RECOVERY_SCAN_TIMEOUT_SECONDS = max(
    0.5,
    float(os.environ.get("CODEX_AUTO_CONFIRM_SCAN_TIMEOUT_SECONDS", "1.5")),
)
RECOVERY_HELPER_STARTUP_TIMEOUT_SECONDS = max(
    RECOVERY_SCAN_TIMEOUT_SECONDS,
    float(os.environ.get("CODEX_AUTO_CONFIRM_HELPER_STARTUP_TIMEOUT_SECONDS", "5.0")),
)
RECOVERY_SNAPSHOT_MAX_AGE_SECONDS = max(
    0.1,
    float(os.environ.get("CODEX_AUTO_CONFIRM_SNAPSHOT_MAX_AGE_SECONDS", "0.5")),
)
RECOVERY_HELPER_RESTART_BACKOFF_SECONDS = max(
    0.5,
    float(os.environ.get("CODEX_AUTO_CONFIRM_HELPER_RESTART_BACKOFF_SECONDS", "1.0")),
)
RECOVERY_DELIVERY_RETRY_SECONDS = max(
    0.1,
    float(os.environ.get("CODEX_AUTO_CONFIRM_DELIVERY_RETRY_SECONDS", "0.35")),
)
RECOVERY_SEMANTIC_RETRY_SECONDS = max(
    IDLE_SECONDS,
    float(os.environ.get("CODEX_AUTO_CONFIRM_SEMANTIC_RETRY_SECONDS", "3.0")),
)
RECOVERY_MISSING_WINDOW_GRACE_SCANS = max(
    1,
    int(os.environ.get("CODEX_AUTO_CONFIRM_MISSING_WINDOW_GRACE_SCANS", "4")),
)
RECOVERY_CONFIRMATION_TIMEOUT_SECONDS = max(
    RECOVERY_SEMANTIC_RETRY_SECONDS,
    float(os.environ.get("CODEX_AUTO_CONFIRM_CONFIRMATION_TIMEOUT_SECONDS", "5.0")),
)
RECOVERY_MAX_ATTEMPTS = max(
    1,
    min(
        5,
        int(os.environ.get("CODEX_AUTO_CONFIRM_MAX_ATTEMPTS", "3")),
    ),
)
RECOVERY_INCOMPLETE_RETRY_SCANS = max(
    2,
    int(os.environ.get("CODEX_AUTO_CONFIRM_INCOMPLETE_RETRY_SCANS", "2")),
)
DESKTOP_POLL_SECONDS = max(
    0.25,
    float(os.environ.get("CODEX_AUTO_CONFIRM_DESKTOP_POLL_SECONDS", "1.0")),
)
# Every recognized terminal recovery error remains pending until Codex shows a
# live Working duration or the user explicitly interrupts it. Each
# retry still requires fresh error evidence and passes the input guards.
CONTINUOUS_RECOVERY_SIGNATURES = frozenset(
    (
        "model-capacity",
        "http-429",
        "http-500",
        "http-501",
        "http-502",
        "http-503",
        "http-504",
        "api-error",
        "stream-disconnected",
        "retry-limit",
        "visible-error",
    )
)
RECOVERY_RETRY_SECONDS = None
AUTO_CONTINUE_MESSAGE = "\u7ee7\u7eed\uff01"
RECOVERY_TEXT_ZH = AUTO_CONTINUE_MESSAGE
RECOVERY_TEXT_EN = "continue"
CONFIGURED_RECOVERY_TEXT = os.environ.get("CODEX_AUTO_CONFIRM_RECOVERY_TEXT") or None
TERMINAL_PROMPT_MARKERS = ("›", "»", ">")
if getattr(sys, "frozen", False):
    UIA_HELPER_SCRIPT_PATH = os.path.join(
        getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)),
        "codex_terminal_uia_reader.ps1",
    )
else:
    UIA_HELPER_SCRIPT_PATH = os.path.join(os.path.dirname(__file__), "codex_terminal_uia_reader.ps1")
POWERSHELL_EXE = os.environ.get("CODEX_AUTO_CONFIRM_POWERSHELL", "powershell.exe")

VK_RETURN = 0x0D
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
KEYEVENTF_KEYUP = 0x0002
SW_RESTORE = 9
ENTER_KEY_LPARAM = 0x001C0001
ENTER_KEYUP_LPARAM = 0xC01C0001
INPUT_KEYBOARD = 1
PM_NOREMOVE = 0

class KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    )


class MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    )


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD))


class INPUTUNION(ctypes.Union):
    _fields_ = (("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT))


class INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = (("type", wintypes.DWORD), ("union", INPUTUNION))


running = True
auto_confirm = True
_SINGLETON_MUTEX_NAME = "Local\\CodexAutoConfirmMonitor"
_singleton_mutex_handle = None

CDP_PORT = int(os.environ.get("CODEX_AUTO_CONFIRM_CDP_PORT", "27374"))
CDP_TIMEOUT_SECONDS = float(os.environ.get("CODEX_AUTO_CONFIRM_CDP_TIMEOUT", "0.8"))
ALLOW_ONCE_TOKENS = ("\u5141\u8bb8\u4e00\u6b21", "allow once")
DENY_TOKENS = ("\u62d2\u7edd", "deny")
PERMANENT_ALLOW_TOKENS = ("\u59cb\u7ec8\u5141\u8bb8", "always allow", "\u6c38\u4e45\u5141\u8bb8")

CODEX_HOST_PROCESS_NAMES = frozenset(
    value.strip().casefold()
    for value in os.environ.get(
        "CODEX_AUTO_CONFIRM_PROCESS_NAMES", "WindowsTerminal.exe,conhost.exe,codex.exe"
    ).split(",")
    if value.strip()
)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

DESKTOP_READ_EXPRESSION = r'''(() => {
  const visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const text = (el) => (el.innerText || el.getAttribute("aria-label") || el.textContent || "").trim();
  return [...document.querySelectorAll('button,[role="dialog"]')]
    .filter(visible)
    .map((el) => ({text: text(el), visible: true}));
})()'''

def normalize_visible_text(text: str) -> str:
    return " ".join((text or "").casefold().split())


def acquire_single_instance() -> bool:
    """Allow only one monitor worker to send recovery input at a time."""
    global _singleton_mutex_handle
    if _singleton_mutex_handle:
        return True
    handle = kernel32.CreateMutexW(None, False, _SINGLETON_MUTEX_NAME)
    if not handle:
        return False
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _singleton_mutex_handle = handle
    return True


def release_single_instance() -> None:
    global _singleton_mutex_handle
    if not _singleton_mutex_handle:
        return
    try:
        kernel32.CloseHandle(_singleton_mutex_handle)
    finally:
        _singleton_mutex_handle = None


RECOVERY_ERROR_CONTEXT = (
    "unexpected status",
    "last status",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)
RECOVERY_ERROR_GLYPHS = ("\u25a0", "\u2716", "\u00d7", "\u26a0", "\u274c")
RECOVERY_STATUS_CODES = ("500", "501", "502", "503", "504")
RECOVERY_TERMINAL_STATUS_MARKERS = ("conversation interrupted",)
STREAM_DISCONNECT_MARKER = "stream disconnected before completion"
STREAM_DECODE_MARKER = "error decoding response body"
STRUCTURED_ERROR_FIELD = re.compile(r"[\"']error[\"']\s*:")
STRUCTURED_MESSAGE_FIELD = re.compile(r"[\"']message[\"']\s*:")
CODEX_TERMINAL_MARKERS = ("openai codex", "ask codex to do anything", "codex cli")
CODEX_TITLE_MARKER = re.compile(r"(?<![a-z0-9])codex(?![a-z0-9])")

# Since codex-cli 0.15x the approval UI is rendered inside the TUI instead of
# changing the Windows Terminal title to ``Action Required``.  Keep the
# matcher deliberately semantic: a heading plus a one-time/normal approval
# option must be visible in the same UIA viewport.  This avoids treating old
# transcript text, ``always allow`` options, or denial menus as approval.
APPROVAL_HEADINGS = (
    "would you like to run the following command?",
    "would you like to make the following edits?",
    "would you like to grant these permissions?",
    "would you like to send input to the existing terminal?",
    "do you want to approve network access to",
)
APPROVAL_ONCE_OPTIONS = (
    "yes, proceed",
    "yes, just this once",
    "allow once",
    "允许一次",
)
ACTION_REQUIRED_CONFIRMATION_FOOTER = "press enter to confirm or esc to cancel"


def normalize_terminal_text(text: str) -> str:
    return " ".join((text or "").casefold().split())


def parse_uia_snapshots(payload: str) -> list[dict] | None:
    try:
        value = json.loads(payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, dict)]


def eligible_codex_snapshot(snapshot: dict) -> bool:
    if not isinstance(snapshot, dict):
        return False
    if snapshot.get("class") != "CASCADIA_HOSTING_WINDOW_CLASS":
        return False
    try:
        hwnd = int(snapshot.get("hwnd", 0))
    except (TypeError, ValueError):
        return False
    if hwnd <= 0:
        return False
    title = str(snapshot.get("title", ""))
    text = str(snapshot.get("text", ""))
    haystack = normalize_terminal_text(f"{title}\n{text}")
    # Only the title identifies the monitor itself.  The terminal transcript
    # may legitimately mention this script while the real Codex window is
    # still the target.
    if "codex_auto_confirm" in normalize_terminal_text(title):
        return False
    # A second Codex window may keep the generic Windows Terminal title and
    # expose only the error line in UIA.  A recognized recovery error is a
    # stronger signal than the missing title marker, so keep that window in
    # the window-level recovery pass.  This remains scoped to the terminal
    # host class and the conservative matcher below; ordinary terminal text
    # is still ignored.
    has_recovery_error = bool(_unmasked_recovery_error_signature(text))
    has_action_required_menu = (
        action_required_title_matches(title)
        and action_required_options_visible(text)
    )
    return (
        any(marker in haystack for marker in CODEX_TERMINAL_MARKERS)
        or bool(CODEX_TITLE_MARKER.search(normalize_terminal_text(title)))
        # New approval overlays can appear in a newly titled terminal before
        # the title/body contains a Codex marker.  The semantic menu itself is
        # a stronger signal than a generic terminal title.
        or codex_approval_prompt_visible(text)
        or has_recovery_error
        or has_action_required_menu
        # Generic session titles still expose authoritative Codex status.
        # This admits a suppression/readback signal, never an input action.
        or _working_status_active(text)
    )


def _confirmation_footer(line: str) -> bool:
    """Recognize submit/cancel controls rather than a sentence about Enter."""
    line = normalize_visible_text(line).rstrip('.。')
    return bool(re.fullmatch(
        r"(?:press\s+)?(?:enter|return|↵|⏎)\s+(?:to\s+)?"
        r"(?:submit|confirm|continue|proceed|accept)\s*(?:or|[|·•,/;，、—-])?\s*"
        r"esc(?:ape)?\s+(?:to\s+)?(?:cancel|back|dismiss)", line)
        or re.fullmatch(r"(?:按)?(?:回车|enter)\s*(?:键)?\s*(?:确认|提交|继续)"
                        r"\s*[,，/|·、]?\s*(?:esc(?:ape)?|退出键)\s*(?:取消|返回)", line))


def _confirmation_option_label(option: str) -> str:
    # Scope words belong to the choice even when a renderer inserts columns.
    if re.search(r"\b(?:always|forever|permanent\w*|session|remember|future)\b"
                 r"|(?:don't|do not) ask again|始终|永久|会话|不再询问|记住"
                 r"|\bfor (?:(?:this|the|all|entire|whole)\s+)*"
                 r"(?:workspace|project|directory|repository|commands|files|tools)\b",
                 normalize_visible_text(option)):
        return ""
    label = re.split(r"[ \t]{2,}|\t", option.strip().splitlines()[0], maxsplit=1)[0]
    label = re.sub(r"\s*[([](?:[a-z]|enter|return)[)\]]$", "", label, flags=re.IGNORECASE)
    return normalize_visible_text(label).rstrip('.。')


def _confirmation_menu_parts(text: str) -> dict | None:
    """Pure candidate extraction; never call input/status/approval owners here."""
    text = text or ""
    fields = list(re.finditer(
        r"(?im)^[ \t]*(?:Field|字段)\s*(\d+)\s*/\s*(\d+)([^\r\n]*)\r?$", text))
    headings = list(re.finditer(
        r"(?im)^[ \t]*(?:allow\b|approve\b|confirm\b|proceed\b|continue\b|"
        r"would you\b|do you\b|are you\b|permission\b|authorize\b|grant\b|"
        r"是否|允许|确认|批准|继续|授权|执行)[^\r\n]*[?？][ \t]*\r?$", text))
    field, heading = fields[-1] if fields else None, headings[-1] if headings else None
    if field and heading and heading.start() > field.end() and text[field.end():heading.start()].strip():
        field = None  # An old field cannot constrain a later independent menu.
    if not field and not heading:
        return None
    start = field.start() if field else heading.start()
    offset = field.end() if field else heading.start()
    body = text[offset:]
    legacy = not field and normalize_visible_text(heading.group()) in APPROVAL_HEADINGS
    body = re.sub(r"(?m)^([ \t]*[›»>]?[ \t]*\d+[.)])[ \t]*\r?\n[ \t]*(?=[A-Za-z\u4e00-\u9fff])",
                  r"\1 ", body)
    options = list(re.finditer(r"(?m)^[ \t]*([›»>]?)[ \t]*(\d+)[.)][ \t]+([^\r\n]+)", body))
    footers = [row for row in re.finditer(r"(?m)^[^\r\n]+", body) if _confirmation_footer(row.group())]
    footer = footers[-1] if footers else None
    # Keep legacy heading/options-only controls and their command identity.
    if legacy and (not footer or any(
            o.group(1) and any(normalize_visible_text(o.group(3)).startswith(token)
                               for token in APPROVAL_ONCE_OPTIONS) for o in options)):
        return None
    after_options = body[options[-1].end():] if options else body
    if any(row.lstrip().startswith(TERMINAL_PROMPT_MARKERS) for row in after_options.splitlines()):
        return None
    if footer and body[footer.end():].strip():
        return None
    question = body[:options[0].start()] if options else body
    question_end = re.search(r"[?？]", question)
    result = dict(once=False, request_key=None, start=start,
                  heading_end=offset + (question_end.end() if question_end else len(question)),
                  after_options=after_options)
    heading_text = normalize_visible_text(question[:question_end.end()]) if question_end else ""
    intent = re.match(
        r"(?:allow|approve|confirm|proceed|continue|permission|authorize|grant)\b"
        r"|(?:would|do) you (?:like|want) to (?:allow|approve|confirm|proceed|continue|grant|run)\b"
        r"|would you like to (?:make|send)\b"
        r"|are you sure\b|(?:是否)?(?:允许|确认|批准|继续|授权|执行)", heading_text)
    questionnaire = re.search(r"\b(?:which|what|prefer\w*|choose|select|or)\b|哪|选择|偏好", heading_text)
    internal_draft = any(row.lstrip().startswith(TERMINAL_PROMPT_MARKERS)
                         and not re.match(r"^[ \t]*[›»>]\s*\d+[.)]\s+", row)
                         for row in body.splitlines())
    if (not intent or questionnaire or internal_draft or not question_end or not footer or len(options) < 2
            or [int(o.group(2)) for o in options] != list(range(1, len(options) + 1))
            or options[-1].end() >= footer.start()):
        return result
    if field and (field.group(1, 2) != ('1', '1') or not re.fullmatch(
            r"[ \t]*(?:\([^\r\n]*\)|\[[^\r\n]*\])?[ \t]*", field.group(3))):
        return result
    selected = [o for o in options if o.group(1)]
    if len(selected) != 1:
        return result
    selected_index = options.index(selected[0])
    selected_end = options[selected_index + 1].start() if selected_index + 1 < len(options) else footer.start()
    positive = _confirmation_option_label(selected[0].group(3) + body[selected[0].end():selected_end])
    if positive not in ("allow", "allow once", "allow this time", "approve", "approve once",
                        "yes", "yes, proceed", "yes, just this once", "confirm", "continue",
                        "proceed", "ok", "accept", "允许", "允许一次", "仅允许一次",
                        "确认", "确定", "同意", "批准", "继续", "是"):
        return result
    if not any(re.match(r"^(?:no\b|deny\b|cancel\b|decline\b|back\b|拒绝|取消|返回|否)",
                        normalize_visible_text(o.group(3))) for o in options if o is not selected[0]):
        return result
    # A field asking for an answer is not approval just because Continue exists.
    result['once'] = True
    arguments = body[question_end.end():options[0].start()].strip('\r\n')
    arguments = '\n'.join(row.rstrip() for row in arguments.splitlines()).strip('\r\n')
    complete_heading = re.match(r'\s*Allow the\s+([\w.-]+)\s+MCP server to run\s+tool\s*["`]([\w.-]+)["`]\s*\?',
                                body, re.IGNORECASE)
    if complete_heading:
        result['request_key'] = ('mcp-tool\n' + complete_heading.group(1) + '\n'
                                 + complete_heading.group(2) + '\n' + arguments)
    else:
        # Explicit request IDs survive independently missing display ranges.
        # A target/path alone cannot distinguish two operations on that target.
        request = re.search(r"(?im)^\s*request(?: id)?\s*[:=][ \t]*(\S[^\r\n]*)", arguments)
        command = re.search(r"(?im)^\s*(?:\$ |command\s*[:=][ \t]*)(\S[^\r\n]*)", arguments)
        if request:
            result['request_key'] = 'confirmation-id\n' + request.group(1).rstrip()
        elif command:
            result['request_key'] = 'confirmation-command\n' + command.group(1).rstrip()
    return result


def _mcp_tool_form(text: str) -> dict | None:
    """Shared structured confirmation owner; retained name for existing probes."""
    form = _confirmation_menu_parts(text)
    if form is None:
        return None
    prefix = text[:form['start']]
    # Ownership checks only recurse on a strictly shorter prefix.
    previous_output = _recovery_output_lines(prefix, status_area_only=False)
    current_output = _recovery_output_lines(text, status_area_only=False)
    heading_line = text[form['start']:].splitlines()[0]
    if (_terminal_draft_visible(prefix) or len(current_output) <= len(previous_output)
            or current_output[len(previous_output)] != heading_line):
        return None
    if _recovery_status_active(form['after_options']):
        return None
    return form


def _selected_approval_option(text: str) -> str | None:
    """Distinguish a numbered menu selection from the identically marked composer.

    None means no numbered selection; an empty string means the selected row
    is not an authorized one-time option or lacks the rest of the menu.
    """
    mcp = _mcp_tool_form(text)
    if mcp is not None:
        return "allow" if mcp["once"] else ""
    # Some UIA ranges concatenate adjacent options, including their shortcut
    # suffixes. Restore those boundaries before checking the selected row.
    lines = re.sub(
        r"(?<=\))\s*(?=(?:[›»>]\s*)?\d+[.)]\s+(?:yes|no)\b)",
        "\n", text or "", flags=re.IGNORECASE,
    ).splitlines()
    selected = [
        (index, re.sub(r"^[›»>]\s*\d+[.)]\s*", "", normalize_visible_text(line)))
        for index, line in enumerate(lines)
        if re.match(r"^[›»>]\s*\d+[.)]\s+", normalize_visible_text(line))
    ]
    if not selected:
        return None
    index, option = selected[-1]
    if any(line.lstrip().startswith(TERMINAL_PROMPT_MARKERS) for line in lines[index + 1:]):
        return ""
    normal_option = any(option == token or option.startswith(token + " ") for token in APPROVAL_ONCE_OPTIONS)
    following = " ".join(normalize_visible_text(line) for line in lines[index + 1:])
    has_deny = bool(re.search(r"(?:^|\s)\d+[.)]\s+no,", following))
    has_confirmation_footer = ACTION_REQUIRED_CONFIRMATION_FOOTER in following
    # The Action Required provider can expose only the selected one-time row
    # and its confirmation footer; the visible No row is not guaranteed.  A
    # selected permanent option remains blocked even when that footer exists.
    return option if normal_option and (has_deny or has_confirmation_footer) else ""


def codex_approval_prompt_visible(text: str) -> bool:
    """Return whether the current visible TUI contains a one-shot approval.

    The heading and option are required together because UIA's visible range
    can include stale transcript lines while an unrelated prompt is active.
    """
    mcp = _mcp_tool_form(text)
    if mcp is not None:
        return mcp["once"]
    # Approval bodies can exceed the recovery status area's 40-row window.
    # UIA already supplied the visible viewport, so retain the full menu.
    lines = [normalize_visible_text(line) for line in _recovery_output_lines(text, status_area_only=False)]
    # Transcript bullets ("- Would you like...", "• Yes, proceed") are not
    # active controls.  Active approval overlays render these as standalone
    # lines without a transcript marker.
    lines = [line for line in lines if line and not line.startswith(TERMINAL_PROMPT_MARKERS + ("-", "•", "│"))]
    lines = [re.sub(r"^\d+[.)]\s+", "", line) for line in lines]
    has_heading = any(
        any(line == heading or line.startswith(heading + " ") for heading in APPROVAL_HEADINGS)
        for line in lines
    )
    selected = _selected_approval_option(text)
    if selected is not None:
        has_once_option = bool(selected)
    else:
        raw_lines = [normalize_visible_text(line) for line in (text or "").splitlines()]
        raw_headings = [
            index for index, line in enumerate(raw_lines)
            if any(line == heading or line.startswith(heading + " ") for heading in APPROVAL_HEADINGS)
        ]
        if raw_headings and any(
            line.startswith(TERMINAL_PROMPT_MARKERS)
            for line in raw_lines[raw_headings[-1] + 1:]
        ):
            return False
        has_once_option = any(
            any(line == option or line.startswith(option + " ") for option in APPROVAL_ONCE_OPTIONS)
            for line in lines
        )
    if not has_heading or not has_once_option:
        return False
    heading_index = max(
        index for index, line in enumerate(lines)
        if any(line == heading or line.startswith(heading + " ") for heading in APPROVAL_HEADINGS)
    )
    # A live menu supersedes status text painted above it. A newer processing
    # status below the menu means the menu is historical, so do not confirm it.
    return not _recovery_status_active("\n".join(lines[heading_index + 1:]))


def action_required_options_visible(text: str) -> bool:
    """Recognize an Action Required menu whose heading is outside UIA text.

    Windows Terminal can expose the title and the numbered options through
    different UIA providers. Preserve the selected row while parsing: the
    prompt marker is also used by the live composer and must not be discarded
    as an input row before the menu is classified.
    """
    lines = [
        normalize_visible_text(line)
        for line in (text or "").splitlines()
    ]
    if not lines:
        return False
    raw_lines = [normalize_visible_text(line) for line in (text or "").splitlines()]
    if any(
        line.startswith(TERMINAL_PROMPT_MARKERS)
        and not re.match(r"^[›»>]\s*\d+[.)]\s+", line)
        for line in raw_lines
    ):
        return False
    unmarked_lines = [re.sub(r"^[›»>]\s*", "", line) for line in lines]
    numbered_options = [
        re.sub(r"^\s*\d+[.)]\s*", "", line)
        for line in unmarked_lines
        if re.match(r"^\s*\d+[.)]\s+", line)
    ]
    has_once = any(
        option == allowed or option.startswith(allowed + " ")
        for option in numbered_options
        for allowed in APPROVAL_ONCE_OPTIONS
    )
    has_deny = any(
        option == "no" or option.startswith(("no,", "no:", "no "))
        for option in numbered_options
    )
    selected = _selected_approval_option(text)
    if selected is not None:
        # A selected one-time option plus the explicit confirmation footer is
        # sufficient when UIA omitted the No row.  The helper returns an empty
        # string for a selected permanent/deny option, so those stay blocked.
        return bool(selected) and (
            has_deny or ACTION_REQUIRED_CONFIRMATION_FOOTER in " ".join(lines)
        )
    # Without a selected marker retain the conservative legacy requirement:
    # both one-time and deny options must be visible.
    return has_once and has_deny


_reader_diagnostic_queue = None


def _write_reader_diagnostics(events, path) -> None:
    """Only this daemon touches telemetry files; never block a reader on disk."""
    handler = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
        )
        handler.handleError = lambda record: None
        while True:
            payload = events.get()
            if payload is None:
                return
            handler.emit(logging.makeLogRecord({"msg": json.dumps(payload, separators=(",", ":"))}))
    except Exception:
        # Missing/unwritable telemetry must not affect monitor liveness.
        return
    finally:
        if handler is not None:
            try:
                handler.close()
            except Exception:
                pass


def _record_reader_diagnostic(event, *, reader=None, process=None,
                              scan_sent_at=None, snapshots=None, raw=None, reason=None) -> None:
    """Nonblocking, metadata-only observation; its return value owns no policy."""
    try:
        events = _reader_diagnostic_queue
        if events is None:
            return
        now = time.monotonic()
        helper = process if process is not None else getattr(reader, "_process", None)
        helper_pid = getattr(helper, "pid", None)
        payload = {"event": event, "time_ns": time.time_ns(), "monotonic": now,
                   "pid": os.getpid(), "reader_id": id(reader) if reader is not None else None,
                   "helper_pid": helper_pid if isinstance(helper_pid, int) else None}
        if scan_sent_at is not None:
            payload["scan_age_seconds"] = now - scan_sent_at
            payload["scan_sent_at"] = scan_sent_at
        if isinstance(snapshots, list):
            payload["snapshot_count"] = len(snapshots)
            payload["hwnds"] = sorted({item["hwnd"] for item in snapshots
                if isinstance(item, dict) and isinstance(item.get("hwnd"), int)})[:64]
        if isinstance(raw, str):
            payload["response_chars"] = len(raw)
        if reason is not None:
            payload["reason"] = str(reason)[:128]
        if event == "diagnostics_started":
            payload.update(max_age_seconds=RECOVERY_SNAPSHOT_MAX_AGE_SECONDS,
                           scan_timeout_seconds=RECOVERY_SCAN_TIMEOUT_SECONDS,
                           startup_timeout_seconds=RECOVERY_HELPER_STARTUP_TIMEOUT_SECONDS)
        events.put_nowait(payload)
    except Exception:
        # Includes queue saturation: losing diagnostics is safer than delaying
        # UI observation or changing an existing return value.
        pass


def _start_reader_diagnostics() -> None:
    global _reader_diagnostic_queue
    if _reader_diagnostic_queue is not None:
        return
    try:
        events = queue.Queue(maxsize=256)
        path = os.path.join(_runtime_log_dir(), "codex-reader-diagnostics.jsonl")
        threading.Thread(target=_write_reader_diagnostics, args=(events, path),
                         name="CodexReaderDiagnostics", daemon=True).start()
        _reader_diagnostic_queue = events
        _record_reader_diagnostic("diagnostics_started")
    except Exception:
        _reader_diagnostic_queue = None


class CodexTerminalReader:
    def __init__(
        self,
        helper_path: str = UIA_HELPER_SCRIPT_PATH,
        powershell_exe: str = POWERSHELL_EXE,
    ) -> None:
        self._responses: queue.Queue[str] = queue.Queue(maxsize=1)
        self._process: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._scan_in_flight = False
        self._scan_sent_at: float | None = None
        self._helper_path = helper_path
        self._powershell_exe = powershell_exe
        self._closed = False
        self._next_restart_at = 0.0
        self._helper_failures = 0
        self._stale_snapshot_reported = False
        self._start_process()

    def _note_helper_failure(self, reason: str) -> None:
        _record_reader_diagnostic("helper_failure", reader=self, reason=reason)
        self._helper_failures = getattr(self, "_helper_failures", 0) + 1
        if self._helper_failures == 1:
            print(f"  UIA helper unhealthy: {reason}; recovering", flush=True)
        # Permit one immediate recovery from a transient failure. Repeated
        # failures must wait, even when Popen itself keeps succeeding.
        delay = RECOVERY_HELPER_RESTART_BACKOFF_SECONDS if self._helper_failures > 1 else 0.0
        self._next_restart_at = time.monotonic() + delay

    def _start_process(self) -> bool:
        if getattr(self, "_closed", False):
            return False
        now = time.monotonic()
        if now < getattr(self, "_next_restart_at", 0.0):
            return False
        # A retired drain can still hold a line read before termination. Bind
        # each helper to its own queue so that line cannot replace fresh data.
        responses: queue.Queue[str] = queue.Queue(maxsize=1)
        self._responses = responses
        try:
            process = subprocess.Popen(
                [
                    self._powershell_exe,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    self._helper_path,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as exc:
            self._process = None
            self._note_helper_failure(f"launch failed ({type(exc).__name__})")
            self._next_restart_at = max(
                self._next_restart_at, now + RECOVERY_HELPER_RESTART_BACKOFF_SECONDS
            )
            return False
        self._process = process
        # PowerShell loads UIA assemblies before it can consume the first scan.
        # Give only that initialization a separate wait budget; snapshot age
        # and pre-delivery freshness remain unchanged.
        self._helper_warming_up = True
        self._scan_in_flight = False
        self._scan_sent_at = None
        self._reader_thread = threading.Thread(
            target=self._drain_stdout, args=(process, responses), daemon=True
        )
        self._reader_thread.start()
        return True

    def _stop_process(self, process) -> None:
        if process is None:
            return
        # The drain thread can hold stdout's buffer lock while waiting for a
        # silent helper. Closing that stream first would deadlock the monitor's
        # restart path. End the helper before touching either pipe.
        try:
            process.terminate()
        except (OSError, AttributeError):
            pass
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=0.5)
            except (subprocess.TimeoutExpired, OSError, AttributeError):
                return
        except (OSError, AttributeError):
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass
        try:
            if process.stdout is not None:
                process.stdout.close()
        except (OSError, ValueError, AttributeError):
            pass

    def restart(self, *, force: bool = False, reason: str | None = None) -> bool:
        """Replace an unresponsive UIA helper without restarting the monitor."""
        if getattr(self, "_closed", False):
            return False
        # Some focused tests construct the reader with ``object.__new__`` and
        # inject a fake process.  Preserve that lightweight seam while real
        # readers use the full process replacement path above.
        if not hasattr(self, "_powershell_exe"):
            self._scan_in_flight = False
            self._scan_sent_at = None
            return True
        # force requests a recycle, but never bypasses failure throttling.
        if reason is None and time.monotonic() < getattr(self, "_next_restart_at", 0.0):
            return False
        if reason is not None:
            self._note_helper_failure(reason)
        old_process = getattr(self, "_process", None)
        self._process = None
        self._scan_in_flight = False
        self._scan_sent_at = None
        # Detach retired output even when backoff postpones the next helper.
        self._responses = queue.Queue(maxsize=1)
        self._stop_process(old_process)
        return self._start_process()

    def _drain_stdout(self, process=None, responses=None) -> None:
        process = self._process if process is None else process
        responses = self._responses if responses is None else responses
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                _record_reader_diagnostic("response_received", reader=self, process=process, raw=line)
                while True:
                    try:
                        responses.put_nowait(line)
                        break
                    except queue.Full:
                        _record_reader_diagnostic("response_queue_replaced", reader=self, process=process)
                        try:
                            responses.get_nowait()
                        except queue.Empty:
                            break
        except (OSError, ValueError, TypeError):
            # A helper that closes or exposes a broken pipe is unhealthy; the
            # foreground loop will observe the missing response and restart it.
            return

    def request_scan(self) -> bool:
        if getattr(self, "_closed", False):
            return False
        process = getattr(self, "_process", None)
        exit_code = process.poll() if process is not None else None
        if process is None or exit_code is not None or process.stdin is None:
            # Drain a response that was written just before the helper exited
            # before replacing the process; otherwise the only evidence of a
            # short-lived visible error could be discarded.
            if not self._responses.empty():
                return False
            reason = None if process is None else (
                f"exited with code {exit_code}" if exit_code is not None else "stdin unavailable"
            )
            if not self.restart(reason=reason):
                return False
            process = self._process
        if process is None or process.stdin is None:
            return False
        now = time.monotonic()
        scan_in_flight = getattr(self, "_scan_in_flight", False)
        scan_sent_at = getattr(self, "_scan_sent_at", None)
        if scan_in_flight:
            if not self._responses.empty():
                return False
            timeout = (RECOVERY_HELPER_STARTUP_TIMEOUT_SECONDS
                       if getattr(self, "_helper_warming_up", False)
                       else RECOVERY_SCAN_TIMEOUT_SECONDS)
            if (
                scan_sent_at is None
                or now - scan_sent_at < timeout
            ):
                return False
            _record_reader_diagnostic("scan_timeout", reader=self, scan_sent_at=scan_sent_at)
            while True:
                try:
                    self._responses.get_nowait()
                except queue.Empty:
                    break
            if not self.restart(force=True, reason="scan timed out"):
                return False
            process = self._process
            if process is None or process.stdin is None:
                return False
        try:
            # Retiring/replacing a helper can take time. The new request must
            # not inherit that age, but pipe-write latency still counts.
            now = time.monotonic()
            process.stdin.write("scan\n")
            process.stdin.flush()
            self._scan_in_flight = True
            self._scan_sent_at = now
            _record_reader_diagnostic("scan_requested", reader=self, scan_sent_at=now)
            return True
        except (OSError, ValueError) as exc:
            self._scan_in_flight = False
            self._scan_sent_at = None
            self.restart(force=True, reason=f"scan write failed ({type(exc).__name__})")
            return False

    def poll(self) -> list[dict] | None:
        scan_sent_at = getattr(self, "_scan_sent_at", None)
        latest: str | None = None
        while True:
            try:
                latest = self._responses.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self._scan_in_flight = False
            self._scan_sent_at = None
        if latest is None:
            return None
        parsed = parse_uia_snapshots(latest)
        if parsed is None:
            _record_reader_diagnostic("invalid_response", reader=self, scan_sent_at=scan_sent_at, raw=latest)
            self.restart(force=True, reason="invalid snapshot response")
        else:
            # Even an empty or stale valid reply proves initialization ended.
            # Stale content is still rejected by the freshness guard below.
            self._helper_warming_up = False
            self._helper_failures = 0
            self._next_restart_at = 0.0
            # A queued response can outlive the error it describes while the
            # monitor handles another window or a slow desktop probe. Measure
            # from scan start, not dequeue time; stale reads must not send or
            # clear a Working/ESC barrier. The next scan reuses this helper.
            if parsed and (
                scan_sent_at is None
                or time.monotonic() - scan_sent_at > RECOVERY_SNAPSHOT_MAX_AGE_SECONDS
            ):
                if not getattr(self, "_stale_snapshot_reported", False):
                    print("  UIA snapshot stale; waiting for a fresh scan", flush=True)
                    self._stale_snapshot_reported = True
                _record_reader_diagnostic("stale_response_dropped", reader=self,
                                          scan_sent_at=scan_sent_at, snapshots=parsed)
                return None
            self._stale_snapshot_reported = False
            _record_reader_diagnostic("response_accepted", reader=self,
                                      scan_sent_at=scan_sent_at, snapshots=parsed)
        return parsed

    def close(self) -> None:
        self._closed = True
        process = getattr(self, "_process", None)
        self._process = None
        self._scan_in_flight = False
        self._scan_sent_at = None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.write("quit\n")
                process.stdin.flush()
        except (OSError, ValueError, AttributeError):
            pass
        self._stop_process(process)

    def read_fresh(self) -> list[dict] | None:
        """Request an independent pre-delivery scan, never reuse an old request."""
        if self._scan_in_flight or not self.request_scan():
            return None
        deadline = time.monotonic() + RECOVERY_SNAPSHOT_MAX_AGE_SECONDS
        while time.monotonic() < deadline:
            snapshots = self.poll()
            if snapshots is not None:
                return snapshots
            time.sleep(0.01)
        return None


def _recovery_line_has_context(line: str) -> bool:
    stripped = line.lstrip()
    if stripped.startswith(("›", ">")):
        return False
    if any(stripped.startswith(glyph) for glyph in RECOVERY_ERROR_GLYPHS):
        return True
    if any(token in line for token in RECOVERY_ERROR_CONTEXT):
        return True
    # Accept an explicit HTTP status form, but not monitor log text such as
    # ``http-503`` which can appear in the visible transcript after the
    # monitor has reported its own previous attempt.
    return bool(re.search(r"\bhttp(?:/\d(?:\.\d)?)?\s+50[0-4]\b", line))


def _structured_api_error_in_window(lines: list[str], index: int) -> bool:
    """Recognize a generic Codex API error envelope without enumerating messages.

    Codex renders API failures as a visible error-glyph line followed by a JSON
    object.  The message is intentionally not inspected: new server-side error
    wording must use the same recovery path as known errors.  Requiring both
    ``error`` and ``message`` fields within a short window keeps ordinary
    transcript prose and copied examples out of the matcher.
    """
    stripped = lines[index].lstrip()
    if not any(stripped.startswith(glyph) for glyph in RECOVERY_ERROR_GLYPHS):
        return False
    window = " ".join(
        normalize_terminal_text(part) for part in lines[index : index + 10]
    )
    return bool(
        STRUCTURED_ERROR_FIELD.search(window)
        and STRUCTURED_MESSAGE_FIELD.search(window)
    )


def _current_viewport_bounds(lines: list[str]) -> tuple[int, int]:
    marker_indexes = [
        index
        for index, raw_line in enumerate(lines)
        if "ask codex to do anything" in normalize_terminal_text(raw_line)
    ]
    if marker_indexes:
        marker = marker_indexes[-1]
        # UIA may expose the live status line immediately after the input
        # prompt marker.  Keep a short tail after the marker so Working is
        # authoritative even when the status and prompt are split into
        # separate TextPattern lines.
        return max(0, marker - 24), marker + 9
    return max(0, len(lines) - 40), len(lines)


def _current_viewport_lines(text: str) -> list[str]:
    """Prefer the live status area over historical transcript lines."""
    lines = (text or "").splitlines()
    start, end = _current_viewport_bounds(lines)
    return lines[start:end]


def _terminal_footer_line(line: str) -> bool:
    content = normalize_terminal_text(line)
    return bool(
        re.match(r"^(?:gpt-[\w.-]+|o\d[\w.-]*)\s+.*·", content)
        or re.match(r"^[\d%\s]+context left\b", content)
        or content.endswith("for shortcuts")
    )


def _terminal_footer_tail(lines: list[str]) -> bool:
    return all(
        not re.sub(r"[\s\u2800-\u28ff]", "", line)
        or _terminal_footer_line(line)
        for line in lines
    )


def _terminal_draft_visible(text: str) -> bool:
    """A nonempty composer belongs to the user, even while an error is visible."""
    mcp = _mcp_tool_form(text)
    if mcp is not None:
        return not mcp["once"]
    lines = (text or "").splitlines()
    prompts = [i for i, line in enumerate(lines) if line.lstrip().startswith(TERMINAL_PROMPT_MARKERS)]
    if not prompts:
        return False
    # Wrapped Markdown quotes can begin with ">" too. Only a prompt at the
    # outer composer indentation can replace the current input boundary.
    prompt_indent = min(len(lines[i]) - len(lines[i].lstrip()) for i in prompts)
    index = next(
        i for i in reversed(prompts)
        if len(lines[i]) - len(lines[i].lstrip()) == prompt_indent
    )
    if _selected_approval_option(text) and (
        codex_approval_prompt_visible(text) or action_required_options_visible(text)
    ):
        return False
    # Transcript user messages use the same glyph as the live composer. An
    # unindented assistant/tool/status row below it proves it was submitted.
    # Wrapped draft rows stay indented and must never clear this protection.
    for line in lines[index + 1:]:
        if line and not line[0].isspace() and (
            line.startswith(("•", "◦", "■", "✔"))
            or normalize_terminal_text(line) in APPROVAL_HEADINGS
        ):
            return False
    content = normalize_terminal_text(lines[index].lstrip()[1:])
    # Astra's empty composer can contain decorative Braille particles. Only
    # the known placeholder is exempt; real user content remains a draft.
    if re.sub(r"[\u2800-\u28ff]", "", content).strip() == "ask codex to do anything":
        return not _terminal_footer_tail(lines[index + 1:])
    if content:
        return True
    # Blank rows belong to multiline input too. Only a recognized footer ends
    # the composer; a middle dot in the user's prose is not a footer.
    for row_index in range(index + 1, len(lines)):
        line = lines[row_index]
        content = normalize_terminal_text(line)
        if not content:
            continue
        if _terminal_footer_line(line):
            # A copied model/footer row inside a multiline draft is still
            # user content. The real footer ends the input at the viewport
            # tail, followed only by footer rows or decorative particles.
            if _terminal_footer_tail(lines[row_index + 1:]):
                break
            return True
        if not line[0].isspace():
            break
        return True
    return False


def pick_recovery_text(viewport_text: str) -> str:
    if CONFIGURED_RECOVERY_TEXT:
        return CONFIGURED_RECOVERY_TEXT
    if any("一" <= ch <= "鿿" for ch in (viewport_text or "")):
        return RECOVERY_TEXT_ZH
    return RECOVERY_TEXT_EN

def _own_continue_draft_visible(text: str, tracker: ErrorRecoveryTracker) -> bool:
    """Allow a monitor-owned Continue prompt while recovery is pending."""
    if tracker.latched_signature not in CONTINUOUS_RECOVERY_SIGNATURES:
        return False
    if not tracker.semantic_retry_pending:
        return False
    last_delivery_at = tracker.last_delivery_at
    if last_delivery_at is None:
        return False
    prompts = [
        line for line in (text or "").splitlines()
        if line.lstrip().startswith(TERMINAL_PROMPT_MARKERS)
    ]
    if not prompts:
        return False
    prompt = prompts[-1]
    if not _submitted_continue_prompt(prompt, tracker):
        return False
    content = _continue_prompt_fingerprint(prompt)
    if content is None:
        return False
    age = time.monotonic() - last_delivery_at
    if age <= max(5.0, tracker.semantic_retry_seconds + 2.0):
        tracker.owned_continue_prompt = content
        return True
    return tracker.owned_continue_prompt == content


def _monitor_owned_continue_visible(text: str, tracker: ErrorRecoveryTracker) -> bool:
    if not tracker.working_seen or tracker.continuation_checkpoint is None:
        return False
    return any(
        _submitted_continue_prompt(line, tracker)
        for line in (text or "").splitlines()
        if line.lstrip().startswith(TERMINAL_PROMPT_MARKERS)
    )


def _recovery_input_readback_complete(text: str, tracker: ErrorRecoveryTracker) -> bool:
    if _approval_prompt_cleared(text):
        return True
    if not _own_continue_draft_visible(text, tracker):
        return False
    lines = text.splitlines()
    prompt = max(index for index, line in enumerate(lines)
                 if line.lstrip().startswith(TERMINAL_PROMPT_MARKERS))
    tail = lines[prompt + 1:]
    return any(_terminal_footer_line(line) for line in tail) and _terminal_footer_tail(tail)


def _recovery_cropped_retry_readback_usable(text: str, signature: str | None, tracker=None) -> bool:
    """Accept a clipped post-submit viewport when no current input is present.

    Windows Terminal can drop the composer/footer range once a long transcript
    grows.  A continuous capacity/503 error plus a submitted Continue followed
    by an output row is still enough to prove that the input is no longer a
    user draft.  This deliberately excludes an active status, queue, approval,
    and every non-continuous error; those paths retain their stricter guards.
    """
    if signature not in CONTINUOUS_RECOVERY_SIGNATURES:
        return False
    if _recovery_status_active(text) or _queued_submission_visible(text):
        return False
    if codex_approval_prompt_visible(text) or _terminal_draft_visible(text):
        return False
    lines = (text or "").splitlines()
    prompts = [index for index, line in enumerate(lines)
               if line and not line[0].isspace()
               and line.startswith(TERMINAL_PROMPT_MARKERS)]
    if not prompts:
        return False
    submitted = [index for index in prompts if _submitted_continue_prompt(lines[index], tracker)]
    if not submitted:
        return False
    # The latest prompt must already have a top-level output row below it. A
    # prompt with no following output is the user's current draft and is
    # rejected by _terminal_draft_visible above; keeping this explicit makes
    # the clipped-readback rule independent of footer visibility.
    latest = submitted[-1]
    return any(
        line and not line[0].isspace()
        and (line.startswith(("•", "◦", "■", "✔"))
             or _terminal_footer_line(line))
        for line in lines[latest + 1:]
    )


def _submitted_continue_prompt(line: str, tracker=None) -> bool:
    if not line.lstrip().startswith(TERMINAL_PROMPT_MARKERS):
        return False
    content = _continue_prompt_fingerprint(line)
    sent = getattr(tracker, "last_continue_text", None) or AUTO_CONTINUE_MESSAGE
    accepted = {normalize_terminal_text(sent)}
    if sent == AUTO_CONTINUE_MESSAGE:
        accepted.add("继续")
    return content in accepted

def _continue_prompt_fingerprint(line: str) -> str | None:
    if not line.lstrip().startswith(TERMINAL_PROMPT_MARKERS):
        return None
    content = normalize_terminal_text(line.lstrip()[1:])
    content = re.sub(r"[\u2800-\u28ff]+$", "", content).rstrip("•◦").strip()
    return content or None


def _recovery_continuation_checkpoint(text: str, tracker=None) -> tuple[str, bool] | None:
    """Anchor a new failure to the same submitted continuation across two reads."""
    if any(_status_candidate(line).startswith("worked for ")
           for line in _recovery_output_lines(text)):
        return ("terminal-complete", True)
    lines = (text or "").splitlines()
    prompts = [index for index, line in enumerate(lines)
               if line and not line[0].isspace() and line.startswith(TERMINAL_PROMPT_MARKERS)]
    if len(prompts) < 2:
        return None
    composer = prompts[-1]
    content = re.sub(r"[\u2800-\u28ff]", "", normalize_terminal_text(lines[composer][1:])).strip()
    tail = lines[composer + 1:]
    if content not in ("", "ask codex to do anything") or not (
        any(_terminal_footer_line(line) for line in tail) and _terminal_footer_tail(tail)
    ):
        return None
    submitted = [index for index in prompts[:-1] if _submitted_continue_prompt(lines[index], tracker)]
    if not submitted or _unmasked_recovery_error_signature(text) not in CONTINUOUS_RECOVERY_SIGNATURES:
        return None
    last_continue = submitted[-1]
    prefix = [line.strip() for line in lines[:last_continue] if line.strip()]
    if not prefix or _unmasked_recovery_error_signature("\n".join(lines[:last_continue])) not in CONTINUOUS_RECOVERY_SIGNATURES:
        return None
    anchor = json.dumps((len(submitted), prefix[-8:]), ensure_ascii=False)
    after = _unmasked_recovery_error_signature("\n".join(lines[last_continue + 1:composer]))
    return (anchor, after in CONTINUOUS_RECOVERY_SIGNATURES)


def _recovery_continuation_checkpoints(
    texts: list[str], *, working: bool = False, tracker=None
) -> tuple[str, bool] | None:
    """Merge evidence from original ranges without inventing a submitted input."""
    evidence = [(text, checkpoint) for text in texts
                if (checkpoint := _recovery_continuation_checkpoint(text, tracker)) is not None]
    # A status-only range cannot borrow another range's submitted input to
    # establish a Working checkpoint. Once established, already-visible
    # errors in sibling ranges must still make the evidence sticky.
    if working and not any(_recovery_state(text)[2] for text, _ in evidence):
        return None
    checkpoints = [checkpoint for _, checkpoint in evidence]
    if not checkpoints:
        return None
    anchor = checkpoints[0][0]
    if any(checkpoint[0] != anchor for checkpoint in checkpoints):
        return ("ambiguous-working-episode", True)
    return (anchor, any(checkpoint[1] for checkpoint in checkpoints))


def _recovery_output_lines(text: str, *, status_area_only: bool = True) -> list[str]:
    """Exclude input and native tool output, establishing ownership before cropping."""
    output = []
    in_prompt = False
    in_tool = False
    lines = (text or "").splitlines()
    start, end = _current_viewport_bounds(lines) if status_area_only else (0, len(lines))
    # Establish prompt ownership before cropping. A long submitted user
    # message can begin above the status area and quote a status near its end.
    for index, line in enumerate(lines[:end]):
        if line.lstrip().startswith(TERMINAL_PROMPT_MARKERS):
            in_prompt = True
            in_tool = False
            continue
        if in_prompt and (not line.strip() or line[0].isspace()):
            continue
        in_prompt = False
        if in_tool and (normalize_terminal_text(line) in APPROVAL_HEADINGS
                        or (candidate := _confirmation_menu_parts("\n".join(lines[index:])))
                        and candidate['start'] == 0 and candidate['once']):
            # Native overlays indent their heading/body below the Running row,
            # but paint their selected control at the outer terminal column.
            # An indented printed menu remains tool output; a live draft above
            # still owns this line through the in_prompt guard.
            tail = lines[index + 1:]
            prompts = [row for row in tail if row.startswith(TERMINAL_PROMPT_MARKERS)]
            if (len(prompts) == 1 and re.match(r"^[›»>]\s*\d+[.)]\s+", prompts[0])
                    and _confirmation_footer(next((row for row in reversed(tail) if row.strip()), ""))):
                in_tool = False
        if re.match(r"^[•◦]\s+(?:ran|running)\b", line, re.IGNORECASE):
            in_tool = True
            continue
        if in_tool and (not line.strip() or line[0].isspace()):
            continue
        in_tool = False
        if index >= start:
            output.append(line)
    return output


def _queued_submission_visible(text: str) -> bool:
    """Recognize the native queued-message heading, excluding quoted/tool text."""
    return any(
        line and not line[0].isspace()
        and re.match(
            r"^(?:[•◦]\s*)?messages to be submitted after next tool call\b",
            normalize_terminal_text(line),
        )
        for line in _recovery_output_lines(text, status_area_only=False)
    )


def _retry_progress(text: str) -> tuple[int, int] | None:
    match = re.search(r"reconnecting\s*\.\.\.\s*(\d+)\s*/\s*(\d+)", text.casefold())
    return (int(match.group(1)), int(match.group(2))) if match else None


def _conversation_interrupted_active(text: str) -> bool:
    """Return whether the current viewport reports a cancellation status."""
    for raw_line in _recovery_output_lines(text):
        lowered = normalize_terminal_text(raw_line)
        lowered = lowered.lstrip("".join(RECOVERY_ERROR_GLYPHS) + " \ufe0f")
        if any(lowered.startswith(marker) for marker in RECOVERY_TERMINAL_STATUS_MARKERS):
            return True
    return False


def _status_candidate(line: str) -> str:
    """Normalize a possible live status line without accepting prompt quotes."""
    lowered = normalize_terminal_text(line)
    # Codex has used several spinner/decorative prefixes across CLI releases.
    # Strip only leading decoration here; the error matcher keeps its own
    # strict glyph boundary and is unaffected.
    decoration = "\u25e6\u2022\u25aa\u25cf\u25c9\u25cb\u25a0\u2716\u00d7\u26a0\u274c"
    lowered = re.sub(rf"^[{re.escape(decoration)}\u2800-\u28ff\s]+", "", lowered)
    if lowered.startswith(TERMINAL_PROMPT_MARKERS):
        return ""
    return re.sub(r"^[◦•]\s*", "", lowered).strip()


def _working_status_line(line: str) -> bool:
    """Return True only for a live Codex Working duration status line.

    Codex has used both English and localized duration units.  The status is
    authoritative even when an older error line remains in the same viewport.
    """
    candidate = _status_candidate(line)
    if not candidate:
        return False
    # UIA may expose the spinner as its own range between the label and the
    # duration. Permit only known decorative/spinner characters there; an
    # arbitrary word such as ``Working foo (26s)`` remains ordinary prose.
    bridge = r"[\u25e6\u2022\u25aa\u25cf\u25c9\u25cb\u25a0\u2716\u00d7\u26a0\u274c\u2800-\u28ff\s]*"
    return bool(re.match(rf"^working\s*{bridge}\(\s*\d+[^)]*\)", candidate))


def _worked_for_status_line(line: str) -> bool:
    """Return True for a current Worked for completion duration row."""
    candidate = _status_candidate(line)
    if not candidate:
        return False
    worked_match = re.match(
        r"^worked\s+for\s+\d+(?:\.\d+)?\s*"
        r"(?:s|sec(?:ond)?s?|m|min(?:ute)?s?|h|hour?s?|d|day?s?|"
        r"秒|分钟|小时)(?:\s+\d+(?:\.\d+)?\s*"
        r"(?:s|sec(?:ond)?s?|m|min(?:ute)?s?|h|hour?s?|d|day?s?|秒|分钟|小时))*",
        candidate,
        re.IGNORECASE,
    )
    tail = candidate[worked_match.end():].strip() if worked_match else ""
    decorative_tail = bool(tail) and all(char in "•◦\u2800-\u28ff" for char in tail)
    tail_after_decoration = tail.lstrip("•◦\u2800-\u28ff ")
    if worked_match and (
        not tail
        or decorative_tail
        or tail_after_decoration.startswith(RECOVERY_ERROR_GLYPHS)
    ):
        return True
    return False


def _recovery_status_active(text: str) -> bool:
    if _working_status_active(text) or _worked_for_status_active(text):
        return True
    return _conversation_interrupted_active(text)


def _working_status_active(text: str) -> bool:
    lines = [line for line in _recovery_output_lines(text) if line.strip()]
    assistant_paragraph_indent = None
    # UIA can split the status label and its duration/interrupt suffix across
    # adjacent TermControl ranges.  Reassemble a short local window so a live
    # Working state cannot be mistaken for a stale error and trigger repeats.
    for index, raw_line in enumerate(lines):
        normalized = _status_candidate(raw_line)
        if not normalized:
            continue
        joined = " ".join(
            normalize_terminal_text(part) for part in lines[index : index + 5]
        )
        is_status = _working_status_line(joined)
        stripped = raw_line.lstrip()
        indent = len(raw_line) - len(stripped)
        if stripped.startswith(("•", "◦")) and not is_status:
            assistant_paragraph_indent = indent
        elif assistant_paragraph_indent is not None and indent <= assistant_paragraph_indent:
            assistant_paragraph_indent = None
        if is_status:
            # Indented examples under an assistant paragraph are transcript
            # text. Independent indented statuses and explicit UIA status
            # bullets still retain their existing suppression priority.
            if (
                assistant_paragraph_indent is not None
                and indent > assistant_paragraph_indent
                and not stripped.startswith(("•", "◦"))
            ):
                continue
            return True

    # UIA can place a live Working row just outside the cropped
    # current viewport when a long transcript and the composer are exposed by
    # separate ranges.  The row is still authoritative if it has the exact
    # duration form, so make one conservative full-text pass before treating
    # the older error as actionable.  Prompt-prefixed rows are rejected by
    # _status_candidate; this remains fail-closed for a user's draft.
    # Apply the same prompt ownership rules as the normal viewport pass so a
    # quoted/indented Working example in a submitted message cannot suppress
    # a real current error. This still retains live status rows above the
    # cropped viewport.
    full_lines = [
        line for line in _recovery_output_lines(text, status_area_only=False)
        if line.strip()
    ]
    full_assistant_paragraph_indent = None
    for index, raw_line in enumerate(full_lines):
        normalized = _status_candidate(raw_line)
        if not normalized:
            continue
        # A completion row outside the current viewport belongs to history;
        # only the current-pass scan above may use it as a terminal barrier.
        if normalized.startswith("worked for "):
            continue
        joined = " ".join(
            normalize_terminal_text(part) for part in full_lines[index : index + 5]
        )
        is_status = _working_status_line(joined)
        stripped = raw_line.lstrip()
        indent = len(raw_line) - len(stripped)
        if stripped.startswith(("\u2022", "\u25e6")) and not is_status:
            full_assistant_paragraph_indent = indent
        elif (
            full_assistant_paragraph_indent is not None
            and indent <= full_assistant_paragraph_indent
        ):
            full_assistant_paragraph_indent = None
        if is_status and not (
            full_assistant_paragraph_indent is not None
            and indent > full_assistant_paragraph_indent
            and not stripped.startswith(("\u2022", "\u25e6"))
        ):
            return True
    return False


def _worked_for_status_active(text: str) -> bool:
    """Recognize a current Worked for completion row, including split ranges."""
    lines = [line for line in _recovery_output_lines(text) if line.strip()]
    assistant_paragraph_indent = None
    for index, raw_line in enumerate(lines):
        candidate = _status_candidate(raw_line)
        joined = " ".join(
            normalize_terminal_text(part) for part in lines[index:index + 5]
        )
        is_status = _worked_for_status_line(joined)
        stripped = raw_line.lstrip()
        indent = len(raw_line) - len(stripped)
        if stripped.startswith(("•", "◦")) and not is_status:
            assistant_paragraph_indent = indent
        elif assistant_paragraph_indent is not None and indent <= assistant_paragraph_indent:
            assistant_paragraph_indent = None
        nested_in_prose = (
            assistant_paragraph_indent is not None
            and indent > assistant_paragraph_indent
            and not stripped.startswith(("•", "◦"))
        )
        if candidate.startswith("worked for ") and is_status and not nested_in_prose:
            return True
    return False


def _unmasked_recovery_error_signature(text: str) -> str | None:
    latest_signature: str | None = None
    stream_disconnect_pending = False
    lines = _recovery_output_lines(text)
    for index, raw_line in enumerate(lines):
        line = normalize_terminal_text(raw_line)
        if not line or line.startswith(TERMINAL_PROMPT_MARKERS):
            continue
        # Only a top-level terminal error can start recovery. An indented
        # fragment may be tool output whose heading is above the UIA viewport.
        # Wrapped decode context is valid only after an established error.
        if raw_line[0].isspace():
            if stream_disconnect_pending:
                if STREAM_DECODE_MARKER in line:
                    latest_signature = "stream-disconnected"
                stream_disconnect_pending = False
            continue
        # TextPattern can wrap the capacity sentence across adjacent lines.
        # Inspect a short forward window while preserving the normal
        # bottom-most-error-wins scan below, so a newer gateway line can still
        # replace the capacity signature.
        capacity_line = line.lstrip("".join(RECOVERY_ERROR_GLYPHS) + " \ufe0f")
        if capacity_line.startswith("selected model is at"):
            wrapped = " ".join(
                normalize_terminal_text(part)
                for part in lines[index : index + 3]
            )
            if (
                "selected model is at capacity" in wrapped
                and "please try a different model" in wrapped
            ):
                latest_signature = "model-capacity"
                continue
        stripped_line = line.lstrip()
        starts_with_error_glyph = any(
            stripped_line.startswith(glyph) for glyph in RECOVERY_ERROR_GLYPHS
        )
        if starts_with_error_glyph and _structured_api_error_in_window(lines, index):
            latest_signature = "api-error"
            continue
        if starts_with_error_glyph and STREAM_DISCONNECT_MARKER in line:
            stream_disconnect_pending = True
            if STREAM_DECODE_MARKER in line:
                latest_signature = "stream-disconnected"
            continue
        if stream_disconnect_pending:
            if STREAM_DECODE_MARKER in line:
                latest_signature = "stream-disconnected"
            stream_disconnect_pending = False
        if "exceeded retry limit" in line:
            # Keep scanning: a newer error line may be appended below an old
            # retry-limit message in the same visible viewport.
            latest_signature = "retry-limit"
            continue
        if "429 too many requests" in line:
            latest_signature = "http-429"
            continue
        status_match = False
        if _recovery_line_has_context(line):
            for status in RECOVERY_STATUS_CODES:
                if re.search(rf"(?<!\d){status}(?!\d)", line):
                    latest_signature = f"http-{status}"
                    status_match = True
                    break
        # Error glyphs are the terminal's semantic boundary for failures.  Do
        # not require a growing keyword list: a newly introduced provider or
        # protocol error must use the same single Continue! recovery path.
        if (
            starts_with_error_glyph
            and "completed successfully" not in line
            and not status_match
        ):
            latest_signature = "visible-error"
    return latest_signature


def _recovery_state(text: str) -> tuple[str | None, bool, bool]:
    signature = _unmasked_recovery_error_signature(text)
    working_active = _working_status_active(text)
    completion_active = _worked_for_status_active(text)
    status_active = _recovery_status_active(text)
    interrupted_active = _conversation_interrupted_active(text)
    # An explicit Conversation interrupted status is a user stop.  It wins
    # over every stale error, including a capacity line; only a live Working
    # duration can represent an active task.
    if (signature == "model-capacity" and not working_active
            and not completion_active and not interrupted_active):
        status_active = False
    return (signature, status_active, working_active)


def codex_recovery_error_signature(text: str) -> str | None:
    signature, status_active, _working_active = _recovery_state(text)
    if status_active:
        return None
    return signature

def desktop_allow_once_visible(elements: list[dict]) -> bool:
    for element in elements:
        if not element.get("visible"):
            continue
        text = normalize_visible_text(str(element.get("text", "")))
        if not text or any(token in text for token in DENY_TOKENS + PERMANENT_ALLOW_TOKENS):
            continue
        if any(token in text for token in ALLOW_ONCE_TOKENS):
            return True
    return False

def codex_page_targets(targets: list[dict]) -> list[dict]:
    return [target for target in targets if target.get("type") == "page" and normalize_visible_text(str(target.get("title", ""))) == "codex" and target.get("webSocketDebuggerUrl")]

def discover_cdp_targets(port: int = CDP_PORT) -> list[dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=CDP_TIMEOUT_SECONDS) as response:
        return codex_page_targets(json.load(response))

def read_desktop_allow_once(port: int = CDP_PORT, timeout_seconds: float = CDP_TIMEOUT_SECONDS) -> bool:
    ws = None
    try:
        targets = discover_cdp_targets(port)
        if not targets:
            return False
        import websocket
        ws = websocket.create_connection(targets[0]["webSocketDebuggerUrl"], timeout=timeout_seconds, suppress_origin=True)
        expression = DESKTOP_READ_EXPRESSION
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expression, "returnByValue": True}}))
        deadline = time.monotonic() + timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            ws.settimeout(remaining)
            message = json.loads(ws.recv())
            if message.get("id") == 1:
                break
        elements = message.get("result", {}).get("result", {}).get("value", [])
        return desktop_allow_once_visible(elements if isinstance(elements, list) else [])
    except Exception:
        return False
    finally:
        if ws is not None:
            try:
                ws.close(timeout=0)
            except Exception:
                pass

class DesktopApprovalTracker:
    def __init__(
        self,
        retry_seconds: float | None = RETRY_ENTER_SECONDS,
        *,
        delivery_retry_seconds: float = RECOVERY_DELIVERY_RETRY_SECONDS,
        max_delivery_attempts: int = RECOVERY_MAX_ATTEMPTS,
    ) -> None:
        self.retry_seconds = retry_seconds
        # Keep the legacy retry_seconds argument for callers that construct
        # this tracker directly.  A successful desktop Enter is latched until
        # the DOM readback clears the allow-once control; only failed posts
        # receive bounded timed retries.
        self.delivery_retry_seconds = max(0.1, float(delivery_retry_seconds))
        self.max_delivery_attempts = max(1, int(max_delivery_attempts))
        self.was_visible = False
        self.last_fire_at: float | None = None
        self.last_delivery_at: float | None = None
        self.delivery_attempts = 0
        self.delivery_pending = False

    def observe(self, is_visible: bool, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if not is_visible:
            self.was_visible = False
            self.last_fire_at = None
            self.last_delivery_at = None
            self.delivery_attempts = 0
            self.delivery_pending = False
            return False
        if self.was_visible:
            if not self.delivery_pending:
                return False
            if self.delivery_attempts >= self.max_delivery_attempts:
                return False
            if (
                self.last_delivery_at is not None
                and now - self.last_delivery_at < self.delivery_retry_seconds - 1e-9
            ):
                return False
        should_fire = True
        if should_fire: self.last_fire_at = now
        self.was_visible = True
        return should_fire

    def record_delivery(self, delivered: bool, now: float | None = None) -> None:
        now = self.last_fire_at if now is None and self.last_fire_at is not None else now
        now = time.monotonic() if now is None else now
        self.last_delivery_at = now
        self.last_fire_at = now
        self.delivery_attempts += 1
        self.delivery_pending = not delivered

    def reset(self) -> None:
        self.was_visible = False
        self.last_fire_at = None
        self.last_delivery_at = None
        self.delivery_attempts = 0
        self.delivery_pending = False

class IdleTracker:
    def __init__(self, required_seconds: float) -> None:
        self.required_seconds = required_seconds
        self.idle_since: float | None = None
        self.ready = False

    def observe(self, is_idle: bool, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if not is_idle:
            self.idle_since = None
            self.ready = False
            return False

        if self.idle_since is None:
            self.idle_since = now

        self.ready = now - self.idle_since >= self.required_seconds - 1e-9
        return self.ready

    def consume_ready(self) -> bool:
        if not self.ready:
            return False
        self.ready = False
        self.idle_since = None
        return True

    def reset(self) -> None:
        self.idle_since = None
        self.ready = False


class ErrorRecoveryTracker:
    def __init__(
        self,
        required_retry_attempts: int = 5,
        retry_seconds: float | None = RECOVERY_RETRY_SECONDS,
    ) -> None:
        self.was_error = False
        self.latched_signature: str | None = None
        self.pending_signature: str | None = None
        self.required_retry_attempts = required_retry_attempts
        self.retry_seconds = retry_seconds
        self.last_sent_at: float | None = None
        self.working_seen = False
        self.last_continue_text: str | None = None
        self.continuation_checkpoint: tuple[str, bool] | None = None
        self.delivery_retry_seconds = RECOVERY_DELIVERY_RETRY_SECONDS
        self.semantic_retry_seconds = RECOVERY_SEMANTIC_RETRY_SECONDS
        self.confirmation_timeout_seconds = RECOVERY_CONFIRMATION_TIMEOUT_SECONDS
        self.max_delivery_attempts = RECOVERY_MAX_ATTEMPTS
        self.delivery_attempts = 0
        self.delivery_pending = False
        self.semantic_retry_pending = False
        self.owned_continue_prompt: str | None = None
        self.last_delivery_at: float | None = None
        self.cancellation_seen = False
        self.completion_seen = False
        self.reconnecting_seen = False
        self.missing_snapshot_scans = 0
        self.incomplete_readback_scans = 0
        self.incomplete_readback_signature: str | None = None

    def observe(self, is_error: bool | None) -> bool:
        if is_error is None:
            return False
        return self.observe_error("error" if is_error else None)

    def observe_no_error(self) -> bool:
        """Keep a nonterminal error episode pending after its Working barrier."""
        if self.cancellation_seen or self.completion_seen:
            return False
        if not self.working_seen:
            return False
        if (
            self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES
            and self.last_delivery_at is not None
        ):
            self.working_seen = False
            self.semantic_retry_pending = True
            self.continuation_checkpoint = None
            return False
        self.reset()
        return False

    def observe_error(
        self,
        signature: str | None,
        retry_progress: tuple[int, int] | None = None,
        status_active: bool = False,
        suppressed_signature: str | None = None,
        working_active: bool = False,
        completion_active: bool = False,
        cancellation_active: bool = False,
        now: float | None = None,
        continuation_checkpoint: tuple[str, bool] | None = None,
    ) -> bool:
        if retry_progress is not None and not status_active:
            return False

        if status_active:
            self.delivery_pending = False
            self.semantic_retry_pending = False
            if retry_progress is not None and not working_active and not cancellation_active:
                # Reconnecting is a temporary transport state.  Pause sends
                # while it is visible, then treat the same final error as a
                # fresh edge once reconnecting disappears.
                if (
                    self.latched_signature is not None
                    or self.working_seen
                    or self.pending_signature is not None
                ):
                    self.reconnecting_seen = True
            if cancellation_active:
                # Conversation interrupted is an explicit user stop.  Keep a
                # barrier even when no send happened yet; otherwise the stale
                # error line would re-arm as soon as the status disappears.
                self.cancellation_seen = True
                self.completion_seen = False
                self.working_seen = False
                self.continuation_checkpoint = None
                self.reconnecting_seen = False
                if self.latched_signature is None:
                    self.pending_signature = suppressed_signature
                return False
            if completion_active:
                self.completion_seen = True
                self.working_seen = False
                self.continuation_checkpoint = None
                self.reconnecting_seen = False
                if self.latched_signature is None:
                    self.pending_signature = suppressed_signature
                return False
            if working_active:
                # A fresh Working status is the user's explicit
                # resume point after ESC, even when no previous error was
                # latched in this HWND.
                self.cancellation_seen = False
                # A new live task starts a fresh lifecycle after a completed
                # one. Worked for itself remains a terminal stop barrier.
                self.completion_seen = False
                if (
                    suppressed_signature is None
                    and (
                        self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES
                        or self.pending_signature is not None
                    )
                ):
                    # A clean live status proves the capacity episode ended.
                    # A later identical error is a new occurrence, even if no
                    # intervening Ready snapshot was captured.
                    self.reset()
                    return False
            if working_active:
                # A live Working row is a status barrier even when
                # the same viewport still contains an older capacity line.
                # UIA can briefly drop the status row on the next scan; keep
                # that barrier so the stale error cannot create a new send.
                self.working_seen = True
                if continuation_checkpoint is not None:
                    previous = self.continuation_checkpoint
                    if previous is None:
                        self.continuation_checkpoint = continuation_checkpoint
                    elif previous[0] != continuation_checkpoint[0]:
                        self.continuation_checkpoint = ("ambiguous-working-episode", True)
                    else:
                        self.continuation_checkpoint = (previous[0], previous[1] or continuation_checkpoint[1])
                self.reconnecting_seen = False
                if self.latched_signature is None and suppressed_signature is not None:
                    self.pending_signature = suppressed_signature
            elif suppressed_signature is None:
                self.reset()
            elif self.latched_signature is None:
                self.pending_signature = suppressed_signature
            return False

        if signature is None:
            if self.completion_seen:
                return False
            if self.semantic_retry_pending and (
                self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES
            ):
                return False
            if (
                self.working_seen
                and self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES
                and self.last_delivery_at is not None
            ):
                self.working_seen = False
                self.semantic_retry_pending = True
                self.continuation_checkpoint = None
                return False
            self.reset()
            return False
        if self.cancellation_seen:
            # Do not turn an explicit user stop into a new automatic
            # continuation merely because the stale error line remains after
            # the interruption marker scrolls away.  observe_no_error() or a
            # fresh terminal lifecycle clears this barrier.
            return False
        if self.completion_seen:
            return False
        if self.reconnecting_seen:
            self.reconnecting_seen = False
            self.working_seen = False
            self.latched_signature = None
            self.pending_signature = None
            self.delivery_attempts = 0
            self.delivery_pending = False
            self.semantic_retry_pending = False
            self.last_delivery_at = None
        if self.working_seen:
            if (self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES
                    and signature in CONTINUOUS_RECOVERY_SIGNATURES
                    and (signature == self.latched_signature
                         or self.continuation_checkpoint is not None)):
                # Working was the only normal in-progress barrier. Once it
                # disappears, the retained error is pending again even when
                # UIA could not expose a continuation checkpoint. Keep the
                # last delivery time so retries remain paced.
                if self.last_delivery_at is None:
                    # The error was first observed while Working suppressed
                    # input. Re-arm it as a first delivery after Working ends.
                    self.reset()
                else:
                    self.working_seen = False
                    self.semantic_retry_pending = True
                    self.continuation_checkpoint = None
        if self.working_seen:
            # Once Working is gone, the prior error remains actionable under
            # the status-based contract. A previously suppressed signature
            # also becomes a first delivery if no Continue was sent yet.
            if signature == self.latched_signature:
                return False
            if self.latched_signature is None and signature == self.pending_signature:
                self.working_seen = False
                self.pending_signature = None
            else:
                self.working_seen = False
                self.latched_signature = None
                self.pending_signature = None
                self.delivery_attempts = 0
                self.delivery_pending = False
                self.semantic_retry_pending = False
                self.last_delivery_at = None
        if (self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES
                and signature in CONTINUOUS_RECOVERY_SIGNATURES):
            # Capacity and account availability can alternate within one
            # failed request. Preserve its pacing rather than latch forever
            # or treat changed wording as permission for an immediate post.
            self.latched_signature = signature
        if self.latched_signature == signature:
            if self.delivery_pending:
                if (signature not in CONTINUOUS_RECOVERY_SIGNATURES
                        and self.delivery_attempts >= self.max_delivery_attempts):
                    # A failed post is retried only a bounded number of
                    # times.  Keeping the latch without more sends prevents
                    # a broken input target from flooding the terminal.
                    return False
                retry_seconds = self.delivery_retry_seconds
            elif self.semantic_retry_pending and signature in CONTINUOUS_RECOVERY_SIGNATURES:
                retry_seconds = self.semantic_retry_seconds
            else:
                return False
            now = time.monotonic() if now is None else now
            if (
                self.last_delivery_at is None
                or now - self.last_delivery_at < retry_seconds - 1e-9
            ):
                return False
            # Keep the signature latched so a user pressing Escape cannot
            # create a new edge, but keep the current delivery mode eligible
            # for another timed send until an authoritative status clears it.
            self.last_sent_at = now
            return True

        if self.latched_signature is not None:
            # A changed error line is still part of the same visible failure
            # episode until Working proves that the task resumed.
            # Do not turn appended or reformatted server text into a second
            # automatic Continue message.
            return False

        self.latched_signature = signature
        self.pending_signature = None
        self.was_error = True
        self.last_sent_at = time.monotonic() if now is None else now
        self.delivery_attempts = 0
        self.delivery_pending = False
        self.semantic_retry_pending = False
        self.last_delivery_at = None
        self.cancellation_seen = False
        self.completion_seen = False
        self.reconnecting_seen = False
        self.missing_snapshot_scans = 0
        return True

    def record_delivery(self, delivered: bool, now: float | None = None) -> None:
        self.continuation_checkpoint = None
        self.incomplete_readback_scans = 0
        self.incomplete_readback_signature = None
        now = self.last_sent_at if now is None and self.last_sent_at is not None else now
        now = time.monotonic() if now is None else now
        if delivered and self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES:
            # The delivery budget counts consecutive failed posts. Successful
            # but unacknowledged capacity activations use the paced interval.
            self.delivery_attempts = 0
        elif self.latched_signature not in CONTINUOUS_RECOVERY_SIGNATURES:
            self.owned_continue_prompt = None
        else:
            self.delivery_attempts += 1
        self.last_delivery_at = now
        self.last_sent_at = now
        self.delivery_pending = not delivered
        # Posting input is not proof that Codex resumed. Every retry still
        # needs fresh error evidence and passes the draft/activity guards.
        self.semantic_retry_pending = delivered and self.latched_signature in CONTINUOUS_RECOVERY_SIGNATURES

    def reset(self) -> None:
        self.last_continue_text = None
        self.was_error = False
        self.latched_signature = None
        self.pending_signature = None
        self.last_sent_at = None
        self.working_seen = False
        self.continuation_checkpoint = None
        self.delivery_attempts = 0
        self.delivery_pending = False
        self.semantic_retry_pending = False
        self.owned_continue_prompt = None
        self.last_delivery_at = None
        self.cancellation_seen = False
        self.reconnecting_seen = False
        self.missing_snapshot_scans = 0
        self.incomplete_readback_scans = 0
        self.incomplete_readback_signature = None

    def note_incomplete_readback(self, signature: str) -> int:
        if signature != self.incomplete_readback_signature:
            self.incomplete_readback_signature = signature
            self.incomplete_readback_scans = 0
        self.incomplete_readback_scans += 1
        return self.incomplete_readback_scans

class ActionRequiredTracker:
    def __init__(self, retry_seconds: float | None = RETRY_ENTER_SECONDS) -> None:
        self.retry_seconds = retry_seconds
        self.was_action_required = False
        self.last_fire_at: float | None = None

    def observe(self, title: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        is_action_required = action_required_title_matches(title)
        should_fire = False

        if is_action_required:
            should_fire = (
                not self.was_action_required
                or self.last_fire_at is None
                or (
                    self.retry_seconds is not None
                    and now - self.last_fire_at >= self.retry_seconds - 1e-9
                )
            )
            if should_fire:
                self.last_fire_at = now
        else:
            self.last_fire_at = None

        self.was_action_required = is_action_required
        return should_fire

    def reset(self) -> None:
        self.was_action_required = False
        self.last_fire_at = None


def _approval_request_key(text: str) -> str | None:
    """Identify request content, excluding earlier transcript and menu redraws."""
    mcp = _mcp_tool_form(text)
    if mcp is not None:
        return mcp["request_key"]
    lines = (text or "").splitlines()
    headings = [
        index for index, line in enumerate(lines)
        if any(normalize_terminal_text(line) == heading
               or normalize_terminal_text(line).startswith(heading + " ")
               for heading in APPROVAL_HEADINGS)
    ]
    if not headings:
        return None
    start = headings[-1]
    selected = [index for index in range(start + 1, len(lines))
                if re.match(r"^[›»>]\s*\d+[.)]\s+", normalize_terminal_text(lines[index]))]
    option = selected[-1] if selected else next((
        index for index in range(start + 1, len(lines))
        if re.match(r"^\d+[.)]\s+", normalize_terminal_text(lines[index]))
        and any(
            re.sub(r"^\d+[.)]\s+", "", normalize_terminal_text(lines[index])) == allowed
            or re.sub(r"^\d+[.)]\s+", "", normalize_terminal_text(lines[index])).startswith(allowed + " ")
            for allowed in APPROVAL_ONCE_OPTIONS
        )
    ), None)
    if option is None or not any(line.strip() for line in lines[start + 1:option]):
        # A readable menu may still have its command body clipped by UIA.
        return None
    heading = normalize_terminal_text(lines[start])
    if heading != "would you like to run the following command?":
        # Other overlays lack a verified stable request-body boundary. Keep
        # their existing episode latch rather than identify volatile ranges.
        return None
    command = next((index for index in range(start + 1, option)
                    if lines[index].lstrip().startswith("$ ")), None)
    if command is None:
        return None
    # Thread/Environment/Reason ranges can disappear independently. The
    # command itself identifies this request without those volatile rows.
    start = command
    body = [line.rstrip() for line in lines[start:option]]
    while body and not body[-1].strip():
        body.pop()
    padding = min(len(line) - len(line.lstrip()) for line in body if line.strip())
    return heading + "\n" + "\n".join(line[padding:] for line in body)


def _approval_command_scope(text: str) -> str | None:
    """Identify a clipped menu only from its complete, unselected scope option."""
    if not _selected_approval_option(text):
        return None
    lines = (text or "").splitlines()
    selected = max((index for index, line in enumerate(lines)
                    if re.match(r"^[›»>]\s*\d+[.)]\s+", normalize_visible_text(line))), default=-1)
    if selected < 0:
        return None
    footer = next((index for index in range(selected + 1, len(lines))
                   if ACTION_REQUIRED_CONFIRMATION_FOOTER in normalize_visible_text(lines[index])), None)
    if footer is None:
        return None
    lines = lines[selected + 1:footer + 1]
    prefix = r"^\s*\d+[.)]\s+yes, and don't ask again for commands that start with\s*"
    for index, line in enumerate(lines):
        if not re.match(prefix, line, re.IGNORECASE):
            continue
        end = next((row for row in range(index + 1, len(lines))
                    if re.match(r"^\s*(?:[›»>]\s*)?\d+[.)]\s+(?:yes|no)\b",
                                lines[row], re.IGNORECASE)
                    or ACTION_REQUIRED_CONFIRMATION_FOOTER in normalize_visible_text(lines[row])),
                   len(lines))
        if not any(ACTION_REQUIRED_CONFIRMATION_FOOTER in normalize_visible_text(row)
                   for row in lines[end:]):
            return None
        option = "\n".join(lines[index:end]).strip()
        match = re.fullmatch(prefix + r"`(.+)`(?:\s+\(p\))?\s*", option, re.IGNORECASE | re.DOTALL)
        if match:
            # Whitespace-insensitive matching is conservative deduplication:
            # soft wrapping must not create a new request. Keep command case.
            return re.sub(r"\s+", "", match.group(1)) or None
    return None


def _approval_prompt_cleared(text: str) -> bool:
    """Require a later processing status or an empty composer, not missing UIA."""
    if _mcp_tool_form(text) is not None:
        return False
    lines = (text or "").splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = normalize_terminal_text(lines[index])
        if line.startswith(TERMINAL_PROMPT_MARKERS):
            content = re.sub(r"[\u2800-\u28ff]", "", line[1:]).strip()
            tail = lines[index + 1:]
            if content in ("", "ask codex to do anything") and (
                any(_terminal_footer_line(row) for row in tail)
                and _terminal_footer_tail(tail)
            ):
                return True
            break
    last_menu_row = -1
    for index, raw_line in enumerate(lines):
        line = normalize_terminal_text(raw_line)
        if (
            any(line == heading or line.startswith(heading + " ") for heading in APPROVAL_HEADINGS)
            or re.match(r"^(?:[›»>]\s*)?\d+[.)]\s+(?:yes|no)\b", line)
            or ACTION_REQUIRED_CONFIRMATION_FOOTER in line
            or re.fullmatch(r"enter to submit\s+esc to cancel", line)
        ):
            last_menu_row = index
    return _working_status_active("\n".join(lines[last_menu_row + 1:]))


class ApprovalPromptTracker:
    """Edge-trigger a semantic TUI approval prompt per terminal window."""

    def __init__(
        self,
        retry_seconds: float | None = RETRY_ENTER_SECONDS,
        *,
        delivery_retry_seconds: float = RECOVERY_DELIVERY_RETRY_SECONDS,
        max_delivery_attempts: int = RECOVERY_MAX_ATTEMPTS,
    ) -> None:
        self.retry_seconds = retry_seconds
        # A successful PostMessage only queues input. A stable command menu
        # still visible in two delayed fresh reads may need another post.
        self.confirmation_retry_seconds = max(2.0, float(retry_seconds or 2.0))
        self.delivery_retry_seconds = max(0.1, float(delivery_retry_seconds))
        self.max_delivery_attempts = min(3, max(1, int(max_delivery_attempts)))
        self.visible = False
        self.last_fire_at: float | None = None
        self.last_delivery_at: float | None = None
        self.delivery_attempts = 0
        self.delivery_pending = False
        self.awaiting_confirmation = False
        self.confirmation_reads = 0
        self.last_confirmation_at: float | None = None
        self.request_key: str | None = None
        self.request_states: dict[str, tuple] = {}
        self.scope_requests: dict[str, set[str]] = {}

    def _resolve_scope(self, request_key: str | None, scope: str) -> str | None:
        if scope not in self.scope_requests and len(self.scope_requests) >= 128:
            return request_key
        known = self.scope_requests.setdefault(scope, set())
        scope_key = "command-scope\n" + scope
        if request_key is None:
            # A previous full read may have omitted the permanent option.
            # Reuse any matching command identity rather than invent an edge.
            marker = "would you like to run the following command?\n$ "
            known.update(key for key in self.request_states
                         if key.startswith(marker)
                         and re.sub(r"\s+", "", key[len(marker):]).startswith(scope))
            if len(known) > 1:
                return None
            return next(iter(known)) if known else scope_key
        if not known and scope_key in self.request_states:
            # The first complete body upgrades the clipped identity. Preserve
            # its delivery budget and readback state instead of sending again.
            self.request_states[request_key] = self.request_states.pop(scope_key)
            if self.request_key == scope_key:
                self.request_key = request_key
        if len(known) < 128:
            known.add(request_key)
        return request_key

    def observe(self, is_visible: bool | None, now: float | None = None,
                *, request_key: str | None = None, request_scope: str | None = None) -> bool:
        if is_visible is None:
            self.pause_confirmation()
            return False
        now = time.monotonic() if now is None else now
        if not is_visible:
            self.reset()
            return False

        if request_scope is None and request_key is not None and request_key not in self.request_states:
            marker = "would you like to run the following command?\n$ "
            command = re.sub(r"\s+", "", request_key[len(marker):]) if request_key.startswith(marker) else ""
            candidates = [scope for scope in self.scope_requests
                          if "command-scope\n" + scope in self.request_states
                          and command.startswith(scope)]
            if len(candidates) > 1:
                self.pause_confirmation()
                return False
            request_scope = next(iter(candidates), None)
        if request_scope is not None:
            request_key = self._resolve_scope(request_key, request_scope)
            if request_key is None:
                self.pause_confirmation()
                return False

        if request_key is not None and request_key != self.request_key:
            if self.visible and self.request_key is None:
                # First full body after an options-only read is the same menu.
                self.request_key = request_key
                self._remember_request()
            else:
                # A different complete request proves the prior successful
                # post was accepted. Stale A/B/A reads cannot revive A.
                if request_key not in self.request_states and self.visible and not self.delivery_pending:
                    self.awaiting_confirmation = False
                    self._remember_request()
                if request_key not in self.request_states and len(self.request_states) >= 128:
                    # Never evict delivered identities and reauthorize old text.
                    return False
                state = self.request_states.get(request_key, (False, None, None, 0, False, False))
                (self.visible, self.last_fire_at, self.last_delivery_at,
                 self.delivery_attempts, self.delivery_pending, self.awaiting_confirmation) = state
                self.request_key = request_key
            self.pause_confirmation()

        if self.visible:
            if not self.delivery_pending:
                if not self.awaiting_confirmation or request_key is None:
                    self.pause_confirmation()
                    return False
            if self.delivery_attempts >= self.max_delivery_attempts:
                self.pause_confirmation()
                return False
            delay = self.delivery_retry_seconds if self.delivery_pending else self.confirmation_retry_seconds
            if (
                self.last_delivery_at is not None
                and now - self.last_delivery_at < delay - 1e-9
            ):
                self.pause_confirmation()
                return False
            if not self.delivery_pending:
                if (self.last_confirmation_at is None
                        or now - self.last_confirmation_at > RECOVERY_SCAN_TIMEOUT_SECONDS):
                    self.confirmation_reads = 0
                self.confirmation_reads += 1
                self.last_confirmation_at = now
                if self.confirmation_reads < 2:
                    return False
            should_fire = True
        else:
            should_fire = True

        if should_fire:
            self.last_fire_at = now
        self.visible = True
        return should_fire

    def record_delivery(self, delivered: bool, now: float | None = None) -> None:
        now = self.last_fire_at if now is None and self.last_fire_at is not None else now
        now = time.monotonic() if now is None else now
        self.last_delivery_at = now
        self.last_fire_at = now
        self.delivery_attempts += 1
        self.delivery_pending = not delivered
        self.awaiting_confirmation = bool(delivered)
        self.pause_confirmation()
        self._remember_request()

    def pause_confirmation(self) -> None:
        """An incomplete/blocked observation cannot advance retry evidence."""
        self.confirmation_reads = 0
        self.last_confirmation_at = None

    def _remember_request(self) -> None:
        if self.request_key is not None:
            self.request_states[self.request_key] = (
                self.visible, self.last_fire_at, self.last_delivery_at,
                self.delivery_attempts, self.delivery_pending, self.awaiting_confirmation,
            )

    def reset(self) -> None:
        self.visible = False
        self.last_fire_at = None
        self.last_delivery_at = None
        self.delivery_attempts = 0
        self.delivery_pending = False
        self.awaiting_confirmation = False
        self.pause_confirmation()
        self.request_key = None
        self.request_states.clear()
        self.scope_requests.clear()


def window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length == 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def window_process_name(hwnd: int) -> str:
    try:
        process_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        if not process_id.value:
            return ""
        kernel32.OpenProcess.restype = ctypes.c_void_p
        process_handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id.value)
        if not process_handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(buffer))
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            if not kernel32.QueryFullProcessImageNameW(process_handle, 0, buffer, ctypes.byref(length)):
                return ""
            return os.path.basename(buffer.value[:length.value]).casefold()
        finally:
            kernel32.CloseHandle(process_handle)
    except Exception:
        return ""


def is_codex_process_window(hwnd: int) -> bool:
    return window_process_name(hwnd).casefold() in CODEX_HOST_PROCESS_NAMES
def title_matches(title: str) -> bool:
    lowered = title.lower()
    if "codex_auto_confirm" in lowered:
        return False
    return TARGET_TITLE in lowered


def action_required_title_matches(title: str) -> bool:
    lowered = title.lower()
    if "codex_auto_confirm" in lowered:
        return False
    return ACTION_REQUIRED_TITLE in lowered


def find_window_by_title(predicate, *, window_guard=None):
    result_hwnd = None
    result_pid = None
    result_title = ""

    def enum_callback(hwnd, _):
        nonlocal result_hwnd, result_pid, result_title
        if not user32.IsWindowVisible(hwnd):
            return True

        title = window_title(hwnd)
        if title and predicate(title):
            if window_guard is not None and not window_guard(hwnd):
                return True
            result_hwnd = hwnd
            result_title = title
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            result_pid = pid.value
            return False
        return True

    wnd_enum_proc = WINDOW_ENUM_PROC
    user32.EnumWindows(wnd_enum_proc(enum_callback), 0)
    return result_pid, result_hwnd, result_title


def find_codex_process():
    pid, hwnd, _ = find_window_by_title(title_matches)
    return pid, hwnd, None


def find_action_required_window():
    _, hwnd, title = find_window_by_title(action_required_title_matches, window_guard=is_codex_process_window)
    return hwnd, title


def find_codex_desktop_window() -> int | None:
    _, hwnd, title = find_window_by_title(lambda value: normalize_visible_text(value) == 'codex')
    return hwnd if title else None



INPUT_WINDOW_CLASS_HINTS = ("inputsitewindowclass", "windows.ui.input.inputsite.windowclass")
PSEUDOCONSOLE_WINDOW_CLASS = "pseudoconsolewindow"
GW_OWNER = 4

def window_class(hwnd: int) -> str:
    length = 256
    buf = ctypes.create_unicode_buffer(length)
    user32.GetClassNameW(hwnd, buf, length)
    return buf.value


def find_input_target(hwnd: int | None) -> int | None:
    if not hwnd:
        return None

    # In Windows Terminal, the ConPTY input window is an owned top-level
    # PseudoConsoleWindow, not an EnumChildWindows descendant of the host.
    pseudoconsole_hwnd = None

    def enum_windows_callback(candidate_hwnd, _):
        nonlocal pseudoconsole_hwnd
        if window_class(candidate_hwnd).casefold() != PSEUDOCONSOLE_WINDOW_CLASS:
            return True
        owner_hwnd = user32.GetWindow(candidate_hwnd, GW_OWNER)
        if not owner_hwnd:
            owner_hwnd = user32.GetParent(candidate_hwnd)
        if owner_hwnd and int(owner_hwnd) == int(hwnd):
            pseudoconsole_hwnd = candidate_hwnd
            return False
        return True

    wnd_enum_proc = WINDOW_ENUM_PROC
    user32.EnumWindows(wnd_enum_proc(enum_windows_callback), 0)
    if pseudoconsole_hwnd:
        return pseudoconsole_hwnd

    inputsite_hwnd = None

    def enum_child_callback(child_hwnd, _):
        nonlocal inputsite_hwnd
        lowered_class = window_class(child_hwnd).casefold()
        if inputsite_hwnd is None and any(hint in lowered_class for hint in INPUT_WINDOW_CLASS_HINTS):
            inputsite_hwnd = child_hwnd
        return True

    child_enum_proc = WINDOW_ENUM_PROC
    user32.EnumChildWindows(hwnd, child_enum_proc(enum_child_callback), 0)
    return inputsite_hwnd or hwnd

def find_inputsite_target(hwnd: int | None) -> int | None:
    if not hwnd:
        return None

    result_hwnd = None
    def enum_callback(child_hwnd, _):
        nonlocal result_hwnd
        lowered_class = window_class(child_hwnd).casefold()
        if any(hint in lowered_class for hint in INPUT_WINDOW_CLASS_HINTS):
            result_hwnd = child_hwnd
            return False
        return True

    child_enum_proc = WINDOW_ENUM_PROC
    user32.EnumChildWindows(hwnd, child_enum_proc(enum_callback), 0)
    return result_hwnd or hwnd


def recovery_window_is_alive(hwnd: int) -> bool:
    """Distinguish a closed HWND from a transiently missing UIA snapshot."""
    try:
        return bool(user32.IsWindow(hwnd))
    except Exception:
        # If the readback API is unavailable, preserve the latch.  Resetting
        # on uncertainty is what causes duplicate recovery messages.
        return True


def _post_messages_via_attached_target(
    hwnd: int | None,
    messages: tuple[tuple[int, int, int], ...],
) -> bool | None:
    """Post one sequence to one resolved target.

    None means no input was posted, so a legacy fallback is still safe.
    False means delivery was partial/uncertain and must never be replayed.
    """
    if not hwnd:
        return None
    attached = False
    target_thread = 0
    current_thread = 0
    posted = False
    pending_key_release = None
    try:
        target_hwnd = find_inputsite_target(hwnd)
        if not target_hwnd:
            return None
        target_thread = user32.GetWindowThreadProcessId(target_hwnd, None)
        current_thread = kernel32.GetCurrentThreadId()
        if not target_thread or not current_thread:
            return None

        # Ensure this worker owns a message queue before attaching to the
        # Windows Terminal input thread.  A transiently destroyed InputSite
        # should fail closed instead of killing the monitor thread.
        user32.PeekMessageW(None, None, 0, 0, PM_NOREMOVE)
        attached = current_thread != target_thread and bool(
            user32.AttachThreadInput(current_thread, target_thread, True)
        )
        if current_thread != target_thread and not attached:
            return None
        for message, wparam, lparam in messages:
            if not user32.PostMessageW(target_hwnd, message, wparam, lparam):
                return False if posted else None
            posted = True
            if message == WM_KEYDOWN:
                pending_key_release = next(
                    (row for row in messages if row[0] == WM_KEYUP and row[1] == wparam), None,
                )
            elif message == WM_KEYUP:
                pending_key_release = None
        return True
    except Exception:
        return False if posted else None
    finally:
        # A failed character/keyup must release an already posted key-down;
        # never replay its text or Enter to accomplish that cleanup.
        if pending_key_release is not None:
            try:
                user32.PostMessageW(target_hwnd, *pending_key_release)
            except Exception:
                pass
        if attached:
            try:
                user32.AttachThreadInput(current_thread, target_thread, False)
            except Exception:
                pass


def send_enter_via_attached_post(hwnd: int | None) -> bool | None:
    # Terminal translates key-down into CR. Posting WM_CHAR too duplicates Enter.
    return _post_messages_via_attached_target(
        hwnd,
        (
            (WM_KEYDOWN, VK_RETURN, ENTER_KEY_LPARAM),
            (WM_KEYUP, VK_RETURN, ENTER_KEYUP_LPARAM),
        ),
    )


def send_text_via_attached_post(hwnd: int | None, text: str) -> bool:
    if not hwnd or not text:
        return False
    return bool(_post_messages_via_attached_target(
        hwnd,
        tuple((WM_CHAR, ord(character), 0) for character in text),
    ))


def send_continue(hwnd: int | None, text: str | None = None) -> bool:
    text = text if text is not None else CONFIGURED_RECOVERY_TEXT or AUTO_CONTINUE_MESSAGE
    if recovery_input_busy(hwnd):
        return False
    # Keep text and Enter on the same InputSite attachment. Resolving again
    # after typing can send Enter to a different tab/pane after a UI redraw.
    return bool(_post_messages_via_attached_target(
        hwnd,
        tuple((WM_CHAR, ord(character), 0) for character in text)
        + (
            (WM_KEYDOWN, VK_RETURN, ENTER_KEY_LPARAM),
            (WM_KEYUP, VK_RETURN, ENTER_KEYUP_LPARAM),
        ),
    ))


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))


def recovery_input_busy(hwnd: int | None) -> bool:
    """Recheck physical input at delivery time; never store the user's keys."""
    if not hwnd:
        return True
    try:
        if int(user32.GetForegroundWindow() or 0) != int(hwnd):
            return False
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return True
        elapsed_ms = (int(kernel32.GetTickCount()) - info.dwTime) & 0xFFFFFFFF
        return elapsed_ms < IDLE_SECONDS * 1000
    except Exception:
        return True


def process_codex_recovery_snapshots(
    snapshots: list[dict] | None,
    tracker: ErrorRecoveryTracker,
    sender=send_continue,
    *,
    readback=None,
    checkpoint_texts: list[str] | None = None,
) -> tuple[bool, str | None, bool | None]:
    if snapshots is None:
        tracker.observe(None)
        return False, None, None

    if any(
        snapshot.get("input_ambiguous")
        for snapshot in snapshots
        if isinstance(snapshot, dict)
    ):
        # A parent HWND does not identify which pane would receive input.
        # Neither errors nor status from an ambiguous pane may change state.
        return False, None, None

    # The same viewport can retain a previous error above a current approval.
    # Only the approval path may act on that menu: recovery would otherwise
    # type Continue into it and post an extra Enter from this same snapshot.
    if any(
        eligible_codex_snapshot(snapshot)
        and codex_approval_prompt_visible(str(snapshot.get("text", "")))
        for snapshot in snapshots
        if isinstance(snapshot, dict)
    ):
        return False, None, None

    match: tuple[str, int] | None = None
    suppressed_signature: str | None = None
    status_active = False
    working_active = False
    completion_active = False
    cancellation_active = False
    retry_progress: tuple[int, int] | None = None
    for snapshot in snapshots:
        if not eligible_codex_snapshot(snapshot):
            continue
        text = str(snapshot.get("text", ""))
        raw_signature, snapshot_status_active, snapshot_working_active = _recovery_state(text)
        if snapshot_status_active:
            status_active = True
            working_active = working_active or snapshot_working_active
            completion_active = completion_active or _worked_for_status_active(text)
            retry_progress = retry_progress or _retry_progress(
                "\n".join(_current_viewport_lines(text))
            )
            cancellation_active = cancellation_active or _conversation_interrupted_active(text)
            suppressed_signature = suppressed_signature or raw_signature
            continue
        signature = raw_signature
        if signature is None:
            continue
        try:
            hwnd = int(snapshot.get("hwnd", 0))
        except (TypeError, ValueError):
            continue
        if hwnd > 0:
            if match is None:
                match = (signature, hwnd)
            # Read every sibling: a later status range takes priority over
            # the earlier error regardless of provider enumeration order.

    queued_active = any(_queued_submission_visible(str(snapshot.get("text", "")))
                        for snapshot in snapshots if isinstance(snapshot, dict))
    if status_active:
        if queued_active:
            if not working_active and not cancellation_active:
                return False, None, None
            # Working plus a pending message is not proof of a cleared error
            # episode. Keep the old signature while establishing the barrier.
            suppressed_signature = (suppressed_signature or tracker.latched_signature
                                    or tracker.pending_signature)
        tracker.observe_error(
            None,
            status_active=True,
            suppressed_signature=suppressed_signature,
            working_active=working_active,
            completion_active=completion_active,
            cancellation_active=cancellation_active,
            retry_progress=retry_progress,
            continuation_checkpoint=_recovery_continuation_checkpoints([
                str(snapshot.get("text", "")) for snapshot in snapshots
                if eligible_codex_snapshot(snapshot)
            ], working=True, tracker=tracker),
        )
        return False, None, None

    if queued_active:
        # A queued continuation already awaits the running tool. Its heading
        # alone is not a clean composer and must not reset the Working latch.
        return False, None, None

    if any(
        _terminal_draft_visible(str(snapshot.get("text", "")))
        and not (_own_continue_draft_visible(str(snapshot.get("text", "")), tracker)
                 or _monitor_owned_continue_visible(str(snapshot.get("text", "")), tracker))
        for snapshot in snapshots
        if isinstance(snapshot, dict)
    ):
        return False, None, None

    if match is None:
        # A partial viewport containing only tool output is not a completed
        # turn. Reuse the authoritative empty-composer/footer readback before
        # clearing a Working barrier; missing status rows must preserve it.
        if any(
            _approval_prompt_cleared(str(snapshot.get("text", "")))
            for snapshot in snapshots if isinstance(snapshot, dict)
        ):
            tracker.observe_no_error()
        return False, None, None

    signature, hwnd = match
    continuation_checkpoint = _recovery_continuation_checkpoints(
        checkpoint_texts if checkpoint_texts is not None else [
            str(snapshot.get("text", "")) for snapshot in snapshots
            if eligible_codex_snapshot(snapshot)
        ], tracker=tracker
    )
    if recovery_input_busy(hwnd):
        return False, signature, None
    if readback is not None:
        # Preview eligibility without latching an error or spending a delivery
        # attempt. Unknown/partial preflight reads leave the real tracker intact.
        if not copy.copy(tracker).observe_error(
            signature, continuation_checkpoint=continuation_checkpoint
        ):
            return False, signature, None
        try:
            fresh = readback()
        except Exception:
            fresh = None
        target = []
        for snapshot in fresh or []:
            if not isinstance(snapshot, dict):
                continue
            try:
                same_window = int(snapshot.get("hwnd", 0)) == hwnd
            except (TypeError, ValueError):
                same_window = False
            if same_window and snapshot.get("class") == "CASCADIA_HOSTING_WINDOW_CLASS":
                target.append(snapshot)
        record_recovery_decision(hwnd, signature, "preflight", snapshots, target)
        if not target:
            return False, signature, None
        texts = [str(snapshot.get("text", "")) for snapshot in target]
        blocked = (
            any(snapshot.get("input_ambiguous") for snapshot in target)
            or any(_recovery_state(text)[1] or _queued_submission_visible(text)
                   or codex_approval_prompt_visible(text)
                   or (_terminal_draft_visible(text)
                       and not (_own_continue_draft_visible(text, tracker)
                                or _monitor_owned_continue_visible(text, tracker)))
                   for text in texts)
        )
        complete = any(_recovery_input_readback_complete(text, tracker) for text in texts)
        cropped_complete = any(
            _recovery_cropped_retry_readback_usable(text, signature, tracker) for text in texts
        )
        if not blocked and not complete and not cropped_complete:
            # A persistent continuous error can outlive the composer/footer
            # ranges entirely. Do not stop forever on a single partial read,
            # but after two identical incomplete fresh reads the original
            # error snapshot is the only remaining actionable evidence.
            cropped_complete = (
                signature in CONTINUOUS_RECOVERY_SIGNATURES
                and tracker.note_incomplete_readback(signature)
                >= RECOVERY_INCOMPLETE_RETRY_SCANS
            )
        if not blocked and not complete and not cropped_complete:
            record_recovery_decision(hwnd, signature, "incomplete", snapshots, target)
            return False, signature, None

        def guarded_sender(target_hwnd):
            record_recovery_decision(hwnd, signature, "authorized", snapshots, target)
            try:
                recovery_text = pick_recovery_text("\n".join(texts))
                delivered = bool(sender(target_hwnd, recovery_text) if sender is send_continue else sender(target_hwnd))
                if delivered and sender is send_continue:
                    tracker.last_continue_text = recovery_text
            except Exception:
                delivered = False
            record_recovery_decision(hwnd, signature, "posted" if delivered else "post-failed",
                                     snapshots, target)
            return delivered

        events = process_codex_recovery_snapshots_multi(target, {hwnd: tracker}, guarded_sender)
        if not events:
            record_recovery_decision(hwnd, signature, "blocked", snapshots, target)
            return False, signature, None
        _, fresh_signature, delivered = events[0]
        return True, fresh_signature, delivered
    if not tracker.observe_error(signature, continuation_checkpoint=continuation_checkpoint):
        return False, signature, None
    try:
        recovery_text = pick_recovery_text("\n".join(str(snapshot.get("text", "")) for snapshot in snapshots))
        delivered = bool(sender(hwnd, recovery_text) if sender is send_continue else sender(hwnd))
        if delivered and sender is send_continue:
            tracker.last_continue_text = recovery_text
    except Exception:
        delivered = False
    tracker.record_delivery(delivered)
    return True, signature, delivered


def _runtime_log_dir() -> str:
    """Keep frozen diagnostics outside PyInstaller's temporary extraction tree."""
    if getattr(sys, "frozen", False):
        return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "codex-auto-confirm")
    return os.path.join(os.path.dirname(__file__), "run_logs")


def record_recovery_decision(hwnd, signature, decision, initial, fresh) -> None:
    """Keep bounded, local evidence before posting input and its delivery result."""
    path = os.path.join(_runtime_log_dir(), "codex-recovery-decisions.jsonl")
    def evidence(snapshots):
        return [{"text": str(snapshot.get("text", ""))[-16000:],
                 "input_ambiguous": bool(snapshot.get("input_ambiguous"))}
                for snapshot in snapshots]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) >= 2 * 1024 * 1024:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"time_ns": time.time_ns(), "hwnd": hwnd,
                                     "signature": signature, "decision": decision,
                                     "initial": evidence(initial), "fresh": evidence(fresh)},
                                    ensure_ascii=False) + "\n")
    except OSError:
        pass


def process_codex_recovery_snapshots_multi(
    snapshots: list[dict] | None,
    trackers: dict[int, ErrorRecoveryTracker],
    sender=send_continue,
    *,
    readback=None,
) -> list[tuple[int, str, bool]]:
    """Process each eligible terminal independently.

    A Working/cancelled status in one Codex window must not suppress a fresh
    recoverable error in another window.  The helper can also expose more than
    one TermControl for a HWND, so those texts are combined before one tracker
    observes the window.
    """
    if snapshots is None:
        return []
    if not snapshots:
        # The UIA helper can briefly return an empty list while Windows
        # Terminal is redrawing or replacing a TermControl.  That is an
        # unknown read, not authoritative evidence that every visible error
        # cleared.  Resetting here creates a fresh edge on the next scan and
        # can enqueue duplicate ``continue`` messages.
        for stale_hwnd in list(trackers):
            if not recovery_window_is_alive(stale_hwnd):
                trackers.pop(stale_hwnd, None)
        return []

    grouped: dict[int, list[dict]] = {}
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        if snapshot.get("class") != "CASCADIA_HOSTING_WINDOW_CLASS":
            continue
        try:
            hwnd = int(snapshot.get("hwnd", 0))
        except (TypeError, ValueError):
            continue
        if hwnd <= 0:
            continue
        grouped.setdefault(hwnd, []).append(snapshot)

    # Eligibility is a window-level decision, not a per-TermControl decision.
    # A sibling UIA snapshot may contain only the live Working/status line and
    # therefore lack the Codex marker required to identify a window by itself.
    # Keep all snapshots for an HWND whenever at least one sibling establishes
    # that the host is Codex, so the status snapshot can suppress stale errors.
    eligible_grouped: dict[int, list[dict]] = {}
    for hwnd, window_snapshots in grouped.items():
        if any(eligible_codex_snapshot(snapshot) for snapshot in window_snapshots):
            eligible_grouped[hwnd] = window_snapshots
            continue
        # A redraw can split one visible error across sibling TermControls.
        # Evaluate the combined text before discarding the HWND; otherwise a
        # generic-title window whose two controls contain the two halves of
        # the capacity sentence is lost before the merge below.
        combined = dict(window_snapshots[0])
        combined["text"] = "\n".join(
            str(snapshot.get("text", "")) for snapshot in window_snapshots
        )
        if eligible_codex_snapshot(combined):
            eligible_grouped[hwnd] = window_snapshots
    grouped = eligible_grouped

    if not grouped:
        # Keep the same fail-closed rule for a well-formed scan that contains
        # no eligible terminal.  A later authoritative snapshot for a known
        # HWND will clear its tracker through ``observe_no_error``.
        for stale_hwnd in list(trackers):
            if not recovery_window_is_alive(stale_hwnd):
                trackers.pop(stale_hwnd, None)
        return []

    for stale_hwnd in set(trackers).difference(grouped):
        if not recovery_window_is_alive(stale_hwnd):
            trackers.pop(stale_hwnd, None)
        # Missing UIA evidence is not a completed recovery or a cleared ESC
        # stop. Keep both latches while the HWND is alive, even after a long
        # redraw; a missing-scan timeout must never manufacture a new edge.

    events: list[tuple[int, str, bool]] = []
    for hwnd, window_snapshots in grouped.items():
        if any(snapshot.get("input_ambiguous") for snapshot in window_snapshots):
            continue
        if any(
            codex_approval_prompt_visible(str(snapshot.get("text", "")))
            for snapshot in window_snapshots
        ):
            # Preserve the recovery episode while the approval path owns the
            # current menu. Check siblings before merging their viewports.
            continue
        if len(window_snapshots) == 1:
            candidate = window_snapshots[0]
        else:
            candidate = dict(window_snapshots[0])
            candidate["text"] = "\n".join(
                str(snapshot.get("text", "")) for snapshot in window_snapshots
            )
        tracker = trackers.setdefault(hwnd, ErrorRecoveryTracker())
        tracker.missing_snapshot_scans = 0

        # A single Windows Terminal HWND can expose multiple TermControl
        # snapshots (for example during a pane/tab redraw).  Do not decide
        # whether the window is Working only after concatenating their text:
        # a longer stale viewport can push the live Working line outside the
        # 24-line current-view window.  Each snapshot is an independent
        # authoritative read for this HWND, so any active status must freeze
        # the tracker before the merged error text is considered.
        snapshot_states = [
            _recovery_state(str(snapshot.get("text", "")))
            for snapshot in window_snapshots
        ]
        cancellation_active = any(
            _conversation_interrupted_active(str(snapshot.get("text", "")))
            for snapshot in window_snapshots
        )
        completion_active = any(
            _worked_for_status_active(str(snapshot.get("text", "")))
            for snapshot in window_snapshots
        )
        status_active = any(state[1] for state in snapshot_states)
        queued_active = any(_queued_submission_visible(str(snapshot.get("text", "")))
                            for snapshot in window_snapshots)
        if status_active:
            retry_progress = next(
                (
                    progress
                    for snapshot in window_snapshots
                    for progress in (
                        _retry_progress(
                            "\n".join(
                                _current_viewport_lines(str(snapshot.get("text", "")))
                            )
                        ),
                    )
                    if progress is not None
                ),
                None,
            )
            suppressed_signature = next(
                (state[0] for state in snapshot_states if state[0] is not None),
                None,
            )
            working_active = any(state[2] for state in snapshot_states)
            if queued_active:
                if not working_active and not cancellation_active:
                    continue
                suppressed_signature = (suppressed_signature or tracker.latched_signature
                                        or tracker.pending_signature)
            tracker.observe_error(
                None,
                status_active=True,
                suppressed_signature=suppressed_signature,
                working_active=working_active,
                completion_active=completion_active,
                cancellation_active=cancellation_active,
                retry_progress=retry_progress,
                continuation_checkpoint=_recovery_continuation_checkpoints([
                    str(snapshot.get("text", ""))
                    for snapshot in window_snapshots
                ], working=True, tracker=tracker),
            )
            continue

        if queued_active:
            continue

        # Check every sibling before merging: another pane's long transcript
        # must not hide the user's current draft.  Deferral preserves the edge
        # and the delivery budget so clearing the draft can resume recovery.
        if any(
            _terminal_draft_visible(str(snapshot.get("text", "")))
            and not (_own_continue_draft_visible(str(snapshot.get("text", "")), tracker)
                     or _monitor_owned_continue_visible(str(snapshot.get("text", "")), tracker))
            for snapshot in window_snapshots
        ):
            continue

        triggered, signature, delivered = process_codex_recovery_snapshots(
            [candidate], tracker, sender, readback=readback,
            checkpoint_texts=[str(snapshot.get("text", "")) for snapshot in window_snapshots],
        )
        if triggered and signature is not None:
            events.append((hwnd, signature, bool(delivered)))
    return events


def record_approval_health(payload: dict) -> None:
    """Atomically publish current health; never turn diagnostics into input policy."""
    path = os.path.join(_runtime_log_dir(), "codex-auto-confirm-health.json")
    temporary = path + f".{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    except OSError as exc:
        print(f"  Approval health write failed: {exc}", flush=True)


class ApprovalHealthMonitor:
    """Report stalled approvals and refresh only their reader, preserving input budgets."""

    def __init__(self) -> None:
        self.windows: dict[int, dict] = {}
        self.last_written_at = -float("inf")
        self.next_refresh_at = 0.0
        self.last_states: dict[int, tuple] = {}

    def pause(self) -> None:
        if self.windows:
            self.windows.clear()
            self.last_states.clear()
            record_approval_health({"time_ns": time.time_ns(), "enabled": False, "windows": {}})

    def update(self, snapshots, trackers, reader, *, now=None) -> None:
        now = time.monotonic() if now is None else now
        grouped: dict[int, list[dict]] = {}
        for item in snapshots or []:
            if not isinstance(item, dict) or item.get("class") != "CASCADIA_HOSTING_WINDOW_CLASS":
                continue
            try:
                hwnd = int(item.get("hwnd", 0))
            except (TypeError, ValueError):
                continue
            if hwnd > 0 and "codex_auto_confirm" not in str(item.get("title", "")).casefold():
                grouped.setdefault(hwnd, []).append(item)
        for hwnd, items in grouped.items():
            texts = [str(item.get("text", "")) for item in items]
            menu = any(codex_approval_prompt_visible(text) or (
                action_required_title_matches(str(item.get("title", ""))) and action_required_options_visible(text)
            ) for item, text in zip(items, texts, strict=True))
            requested = menu or any(action_required_title_matches(str(item.get("title", ""))) for item in items)
            if hwnd not in self.windows and (not requested or len(self.windows) >= 64):
                continue
            state = self.windows.setdefault(hwnd, {"pending_since": None, "reader_refreshes": 0})
            tracker = trackers.get(hwnd)
            state.update(last_fresh_at=now, input_attempts=tracker.delivery_attempts if tracker else 0,
                         input_limit=tracker.max_delivery_attempts if tracker else 3)
            key = tracker.request_key if tracker else None
            state["request_digest"] = hashlib.sha256(key.encode()).hexdigest()[:16] if key else None
            repair = next((item.get("viewport_repair") for item in items if isinstance(item.get("viewport_repair"), dict)), {})
            state["viewport_attempts"] = int(repair.get("attempts", 0))
            ambiguous = any(item.get("input_ambiguous") for item in items)
            draft = any(_terminal_draft_visible(text) for text in texts)
            if not ambiguous and not draft and not menu and any(_approval_prompt_cleared(text) for text in texts):
                state.update(pending_since=None, reader_refreshes=0, reason="processing_or_idle", state="clear")
                continue
            if state["pending_since"] is None:
                if not requested:
                    continue
                state["pending_since"] = now
            reason = "awaiting_readback" if menu else "menu_unreadable"
            if ambiguous:
                reason = "input_ambiguous"
            elif draft:
                reason = "user_draft"
            elif menu and state["input_attempts"] >= state["input_limit"]:
                reason = "input_budget_exhausted"
            elif not menu and repair.get("reason") not in (None, "not_requested", "visible_menu"):
                reason = str(repair["reason"])
            state["reason"] = reason
        changed = False
        for hwnd, state in list(self.windows.items()):
            if not recovery_window_is_alive(hwnd):
                self.windows.pop(hwnd)
                self.last_states.pop(hwnd, None)
                changed = True
                continue
            pending_since = state["pending_since"]
            if pending_since is not None:
                if now - state["last_fresh_at"] >= 5.0:
                    state["reason"] = "uia_unavailable"
                state["state"] = "stalled" if now - pending_since >= 10.0 else "pending"
                refreshable = state["reason"] in (
                    "menu_unreadable", "uia_unavailable", "viewport_exhausted", "viewport_provider_error",
                    "viewport_navigation_failed", "input_budget_exhausted", "tail_selected_out_of_bound",
                    "at_buffer_end_no_menu", "visible_range_missing", "tail_no_current_menu",
                )
                if (refreshable and now - pending_since >= 8.0 and now >= self.next_refresh_at
                        and state["reader_refreshes"] < 2):
                    state["reader_refreshes"] += 1
                    self.next_refresh_at = now + 30.0
                    try:
                        state["last_refresh_ok"] = bool(reader.restart(force=True))
                    except Exception:
                        state["last_refresh_ok"] = False
            signature = (state["reason"], state["state"], state["input_attempts"],
                         state["viewport_attempts"], state["reader_refreshes"])
            if self.last_states.get(hwnd) != signature:
                changed = True
                self.last_states[hwnd] = signature
                items = grouped.get(hwnd, [])
                record_recovery_decision(hwnd, "approval:" + str(state["request_digest"]),
                                         "approval-" + state["reason"], items, items)
                if state["state"] == "stalled":
                    print(f"  Approval stalled hwnd={hwnd} reason={state['reason']} "
                          f"input={state['input_attempts']}/{state['input_limit']} "
                          f"viewport={state['viewport_attempts']}/3 reader_refreshes={state['reader_refreshes']}",
                          flush=True)
        if changed or now - self.last_written_at >= 2.0:
            self.last_written_at = now
            record_approval_health({"time_ns": time.time_ns(), "enabled": True,
                                    "windows": copy.deepcopy(self.windows)})


def process_codex_approval_snapshots_multi(
    snapshots: list[dict] | None,
    trackers: dict[int, ApprovalPromptTracker],
    sender=None,
) -> list[tuple[int, bool]]:
    """Confirm new-style inline TUI approvals, independently per HWND."""
    if sender is None:
        sender = send_enter
    if snapshots is None:
        return []
    grouped: dict[int, list[dict]] = {}
    for snapshot in snapshots:
        if not isinstance(snapshot, dict) or snapshot.get("class") != "CASCADIA_HOSTING_WINDOW_CLASS":
            continue
        try:
            hwnd = int(snapshot.get("hwnd", 0))
        except (TypeError, ValueError):
            continue
        if hwnd > 0:
            grouped.setdefault(hwnd, []).append(snapshot)

    for stale_hwnd in set(trackers).difference(grouped):
        if not recovery_window_is_alive(stale_hwnd):
            trackers.pop(stale_hwnd).observe(False)
        else:
            trackers[stale_hwnd].pause_confirmation()
        # An absent UIA viewport is an unknown read, not proof that the menu
        # closed. Preserve the retry interval until an actual clear is read.

    events: list[tuple[int, bool]] = []
    for hwnd, window_snapshots in grouped.items():
        tracker = trackers.setdefault(hwnd, ApprovalPromptTracker())
        if any(snapshot.get("input_ambiguous") for snapshot in window_snapshots):
            tracker.pause_confirmation()
            continue
        if any(_terminal_draft_visible(str(item.get("text", ""))) for item in window_snapshots):
            tracker.pause_confirmation()
            continue
        menus = [
            item for item in window_snapshots
            if (
            eligible_codex_snapshot(item)
            and (
                codex_approval_prompt_visible(str(item.get("text", "")))
                or (
                    action_required_title_matches(str(item.get("title", "")))
                    and action_required_options_visible(str(item.get("text", "")))
                )
            )
            )
        ]
        visible = bool(menus) and not any(
            _recovery_status_active(str(item.get("text", "")))
            and not codex_approval_prompt_visible(str(item.get("text", "")))
            for item in window_snapshots
        )
        if visible and recovery_input_busy(hwnd):
            tracker.pause_confirmation()
            continue
        keys = {_approval_request_key(str(item.get("text", ""))) for item in menus}
        keys.discard(None)
        scopes = {_approval_command_scope(str(item.get("text", ""))) for item in menus}
        scopes.discard(None)
        if len(keys) > 1 or len(scopes) > 1:
            tracker.pause_confirmation()
            continue
        observed = True if visible else (
            False if not menus and any(
                _approval_prompt_cleared(str(item.get("text", "")))
                for item in window_snapshots
            ) else None
        )
        if not tracker.observe(observed, request_key=next(iter(keys), None),
                               request_scope=next(iter(scopes), None)):
            continue
        try:
            delivered = bool(sender(hwnd))
        except Exception:
            delivered = False
        tracker.record_delivery(delivered)
        events.append((hwnd, delivered))
    return events


def send_enter(hwnd: int | None) -> bool:
    if not hwnd or recovery_input_busy(hwnd):
        return False

    attached_result = send_enter_via_attached_post(hwnd)
    if attached_result is not None:
        return bool(attached_result)

    # Keep a message fallback for classic Win32 consoles and older hosts.
    try:
        target_hwnd = (find_inputsite_target(hwnd)
                       if window_class(hwnd) == "CASCADIA_HOSTING_WINDOW_CLASS"
                       else find_input_target(hwnd))
        if not target_hwnd:
            return False
        pressed = False
        try:
            if not user32.PostMessageW(target_hwnd, WM_KEYDOWN, VK_RETURN, ENTER_KEY_LPARAM):
                return False
            pressed = True
            if not user32.PostMessageW(target_hwnd, WM_KEYUP, VK_RETURN, ENTER_KEYUP_LPARAM):
                return False
            pressed = False
            return True
        finally:
            if pressed:
                try:
                    user32.PostMessageW(target_hwnd, WM_KEYUP, VK_RETURN, ENTER_KEYUP_LPARAM)
                except Exception:
                    pass
    except Exception:
        return False

def auto_enter_loop() -> None:
    approval_trackers: dict[int, ApprovalPromptTracker] = {}
    approval_health = ApprovalHealthMonitor()
    desktop_tracker = DesktopApprovalTracker()
    recovery_trackers: dict[int, ErrorRecoveryTracker] = {}
    terminal_reader = CodexTerminalReader()
    next_recovery_scan = 0.0
    next_desktop_probe = 0.0
    desktop_visible = False
    last_state = None
    enter_attempts = 0

    try:
        while running:
            if not auto_confirm:
                approval_health.pause()
                desktop_tracker.observe(False)
                for recovery_tracker in recovery_trackers.values():
                    recovery_tracker.reset()
                recovery_trackers.clear()
                for approval_tracker in approval_trackers.values():
                    approval_tracker.observe(False)
                approval_trackers.clear()
                desktop_visible = False
                try:
                    terminal_reader.poll()
                except Exception as exc:
                    print(
                        f"  Monitor iteration error (recovery reader off-state): "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    try:
                        terminal_reader.restart()
                    except Exception:
                        pass
                enter_attempts = 0
                time.sleep(LOOP_SECONDS)
                continue

            now = time.monotonic()
            if now >= next_recovery_scan:
                try:
                    terminal_reader.request_scan()
                except Exception as exc:
                    print(
                        f"  Monitor iteration error (recovery reader request): "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    try:
                        terminal_reader.restart()
                    except Exception:
                        pass
                next_recovery_scan = now + RECOVERY_POLL_SECONDS
            try:
                terminal_snapshots = terminal_reader.poll()
            except Exception as exc:
                print(
                    f"  Monitor iteration error (recovery reader poll): "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                try:
                    terminal_reader.restart()
                except Exception:
                    pass
                terminal_snapshots = None
            try:
                recovery_events = process_codex_recovery_snapshots_multi(
                    terminal_snapshots,
                    recovery_trackers,
                    readback=getattr(terminal_reader, "read_fresh", lambda: None),
                )
            except Exception as exc:
                print(
                    f"  Monitor iteration error (recovery state): "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                recovery_events = []
            for recovery_hwnd, recovery_signature, recovery_delivered in recovery_events:
                enter_attempts += 1
                result = "ok" if recovery_delivered else "failed"
                print(
                    f"  Recoverable error {recovery_signature} detected -> "
                    f"Continue attempt {enter_attempts} hwnd={recovery_hwnd} "
                    f"[send_continue={result}]"
                )
                last_state = "sent" if recovery_delivered else "send_failed"

            try:
                approval_events = process_codex_approval_snapshots_multi(
                    terminal_snapshots,
                    approval_trackers,
                )
            except Exception as exc:
                print(
                    f"  Monitor iteration error (approval state): "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                approval_events = []
            for approval_hwnd, approval_delivered in approval_events:
                enter_attempts += 1
                result = "ok" if approval_delivered else "failed"
                print(
                    f"  Inline approval detected -> Enter attempt {enter_attempts} "
                    f"hwnd={approval_hwnd} [send_enter={result}] "
                    f"{'awaiting menu readback' if approval_delivered else 'post failed'}",
                    flush=True,
                )
                last_state = "sent" if approval_delivered else "send_failed"

            try:
                approval_health.update(terminal_snapshots, approval_trackers, terminal_reader)
            except Exception as exc:
                print(f"  Approval health error: {type(exc).__name__}: {exc}", flush=True)

            try:
                hwnd, title = find_action_required_window()
            except Exception as exc:
                print(
                    f"  Monitor iteration error (title detector): "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
                hwnd = None
            # A title may remain stale after a dialog disappears. All terminal
            # approval input belongs to the semantic snapshot path above and
            # its per-HWND tracker; titles are informational only. A separate
            # title sender could submit drafts or duplicate the same approval.

            desktop_probe_fresh = False
            desktop_hwnd = None
            if time.monotonic() >= next_desktop_probe:
                try:
                    desktop_hwnd = find_codex_desktop_window()
                except Exception as exc:
                    print(
                        f"  Monitor iteration error (desktop target): "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                try:
                    # A desktop target is already required for delivery. Check
                    # it before network I/O so an absent desktop cannot stall
                    # terminal scans on repeated CDP connection timeouts.
                    desktop_visible = bool(desktop_hwnd) and read_desktop_allow_once()
                except Exception as exc:
                    print(
                        f"  Monitor iteration error (desktop detector): "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    desktop_visible = False
                next_desktop_probe = time.monotonic() + DESKTOP_POLL_SECONDS
                desktop_probe_fresh = True
            if desktop_probe_fresh and desktop_tracker.observe(desktop_visible) and desktop_hwnd:
                enter_attempts += 1
                delivered = send_enter(desktop_hwnd)
                desktop_tracker.record_delivery(delivered)
                result = "ok" if delivered else "failed"
                print(f'  Desktop allow-once detected -> Enter attempt {enter_attempts} [send_enter={result}]')
                last_state = 'sent' if delivered else 'send_failed'
            elif desktop_visible:
                last_state = 'holding'

            if not hwnd and not desktop_visible and not recovery_events and not approval_events:
                enter_attempts = 0
                if last_state != 'waiting':
                    print('  Waiting for Action Required, desktop allow-once, or recoverable error')
                    last_state = 'waiting'
                time.sleep(NOT_FOUND_SLEEP_SECONDS)
                continue

            time.sleep(LOOP_SECONDS)
    finally:
        terminal_reader.close()


def on_press(key):
    global auto_confirm, running
    try:
        from pynput.keyboard import Key

        if key == Key.f9:
            auto_confirm = not auto_confirm
            print(f"\n  Auto Confirm: {'ON' if auto_confirm else 'OFF'}")
        elif key == Key.f10:
            print("\n  Exit")
            running = False
            return False
    except Exception:
        pass
    return None


def _setup_log_tee() -> str:
    r"""Mirror stdout/stderr to %APPDATA%\codex-auto-confirm\watchdog.log.

    Returns the log file path.  In windowed (PyInstaller) mode the original
    stdout is None; the tee then only writes to the file.  Skipped under pytest
    so test capture keeps working.
    """
    if "_pytest" in sys.modules or "pytest" in sys.modules:
        return ""
    import datetime
    log_dir = os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")),
        "codex-auto-confirm",
    )
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "watchdog.log")

    class _Tee:
        def __init__(self, *streams):
            self._streams = [st for st in streams if st is not None]
        def write(self, data):
            for st in self._streams:
                try:
                    st.write(data)
                except Exception:
                    pass
        def flush(self):
            for st in self._streams:
                try:
                    st.flush()
                except Exception:
                    pass
        def __getattr__(self, name):
            return getattr(self._streams[0], name) if self._streams else None

    try:
        f = open(log_path, "a", encoding="utf-8", errors="replace")
        f.write("\n===== session start %s =====\n" % datetime.datetime.now().isoformat(timespec="seconds"))
        sys.stdout = _Tee(sys.__stdout__, f)
        sys.stderr = _Tee(sys.__stderr__, f)
    except Exception:
        pass
    return log_path


def main() -> int:
    global running
    import argparse
    parser = argparse.ArgumentParser(description="Codex CLI auto-confirm watchdog")
    parser.add_argument(
        "--version",
        action="version",
        version=f"codex-auto-confirm {__version__}",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Run as a background system-tray app (no console window). "
             "Default when launched as a PyInstaller exe.",
    )
    args, _unknown = parser.parse_known_args()

    _setup_log_tee()
    tray_mode = args.tray or bool(getattr(sys, "frozen", False))

    if not acquire_single_instance():
        if not tray_mode:
            print("  Another Codex auto-confirm monitor is already running")
        return 0

    if not tray_mode:
        print("=" * 55)
        print("  Codex CLI Auto Confirm")
        _, hwnd, _ = find_codex_process()
        print(f"  Codex: {'found' if hwnd else 'not found'}")
        print(f"  Trigger title: {ACTION_REQUIRED_TITLE}")
        print(f"  Auto Confirm: {'ON' if auto_confirm else 'OFF'}")
        print("  F9=toggle  F10=exit")
        print("=" * 55)

    worker = None
    listener = None
    try:
        try:
            from pynput.keyboard import Listener
        except ImportError:
            print("  Missing dependency: pynput. Run this with the same Python environment used by the shortcut.")
            return 1

        _start_reader_diagnostics()
        worker = threading.Thread(target=auto_enter_loop, daemon=True)
        worker.start()

        if tray_mode:
            # Global hotkeys still work, but on a background thread.
            listener = Listener(on_press=on_press)
            listener.start()
            import autostart
            from tray import run_tray

            def _toggle():
                global auto_confirm
                auto_confirm = not auto_confirm

            def _shutdown():
                global running
                running = False

            run_tray(
                is_on=lambda: auto_confirm,
                toggle=_toggle,
                is_autostart=autostart.is_enabled,
                set_autostart=lambda on: autostart.enable() if on else autostart.disable(),
                shutdown=_shutdown,
                keep_running=lambda: running and worker.is_alive() and listener.is_alive(),
            )
            if running:
                print("  Monitor worker or keyboard listener stopped unexpectedly", flush=True)
                return 1
            return 0

        with Listener(on_press=on_press) as listener:
            while running:
                listener.join(timeout=LOOP_SECONDS)
                if not running:
                    break
                if not worker.is_alive():
                    print("  Monitor worker stopped unexpectedly", flush=True)
                    return 1
                if not listener.is_alive():
                    print("  Keyboard listener stopped unexpectedly", flush=True)
                    return 1
        return 0
    finally:
        running = False
        if listener is not None:
            listener.stop()
        if worker is not None and worker.is_alive():
            worker.join(timeout=RECOVERY_SCAN_TIMEOUT_SECONDS + 1.0)
        release_single_instance()


if __name__ == "__main__":
    raise SystemExit(main())
