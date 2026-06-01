import socket
import threading
import json
import sys
import os
import signal
import time
import re
import base64
import pathlib

from prompt_toolkit import prompt
from prompt_toolkit.styles import Style as PStyle
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.key_binding import KeyBindings

# ── ANSI Helpers (Blue & White Dark Theme Palette) ──────────────────────────
ESC = "\033["

def ansi(*codes):
    return ESC + ";".join(str(c) for c in codes) + "m"

RESET         = ansi(0)
BOLD          = ansi(1)
DIM_S         = ansi(2)
ITALIC        = ansi(3)

C_TEXT        = ansi(38, 5, 255)
C_NAME        = BOLD + ansi(38, 5, 159)
C_TIME        = ansi(38, 5, 74)
C_SYSTEM      = ansi(38, 5, 117) + ITALIC
C_ACCENT      = BOLD + ansi(38, 5, 39)
C_DIM         = ansi(38, 5, 244)
C_BORDER      = ansi(38, 5, 27)
C_CODE        = BOLD + ansi(38, 5, 51)
C_ERROR       = BOLD + ansi(38, 5, 197)
BG_SELECT     = ansi(48, 5, 27) + BOLD + ansi(38, 5, 255)
C_PROGRESS    = BOLD + ansi(38, 5, 82)   # Green for progress bar fill
C_PROG_BG     = ansi(38, 5, 238)         # Dark grey for progress bar empty

C_CMD_NAME    = BOLD + ansi(38, 5, 81)
C_CMD_ARG     = ansi(38, 5, 153)

def cursor_to(row, col): return f"\033[{row};{col}H"
def clear_line():   return "\033[K"
def hide_cursor():  sys.stdout.write("\033[?25l"); sys.stdout.flush()
def show_cursor():  sys.stdout.write("\033[?25h"); sys.stdout.flush()

def strip_ansi(s):
    return re.sub(r'\033\[[^m]*m', '', s)

def pad_to(s, width):
    visible = len(strip_ansi(s))
    if visible < width:
        return s + " " * (width - visible)
    return s

def trunc_visible(s, width):
    ansi_pattern = re.compile(r'\033\[[^m]*m')
    result = ""
    visible_count = 0
    idx = 0
    while idx < len(s):
        match = ansi_pattern.match(s, idx)
        if match:
            result += match.group()
            idx = match.end()
        else:
            if visible_count >= width:
                break
            result += s[idx]
            visible_count += 1
            idx += 1
    return result + RESET

# ── Box Framing Elements ───────────────────────────────────────────────────────
H  = "─"; V  = "│"
TL = "┌"; TR = "┐"; BL = "└"; BR = "┘"
VL = "├"; VR = "┤"; TT = "┬"; BT = "┴"

# ── State ──────────────────────────────────────────────────────────────────────
state = {
    "name":             "",
    "room":             None,
    "room_owner":       "",
    "members":          [],
    "rooms":            [],
    "messages":         [],
    "raw_messages":     [],
    "connected":        False,
    "selection_mode":   False,
    "emoji_mode":       False,
    "selected_index":   -1,
    "upload_progress":  -1,   # -1 = hidden, 0-100 = percent
    "upload_filename":  "",
}
state_lock = threading.Lock()
HISTORY_FILE = "chat_history.json"

EMOJI_LIST = ["😀", "😂", "🔥", "👍", "🙌", "🎉", "❤️", "🚀", "👀", "💯"]

# ── Downloads Directory Helper ────────────────────────────────────────────────

def get_downloads_dir():
    """Return the OS Downloads folder, creating it if needed."""
    downloads = pathlib.Path.home() / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    return downloads

# ── File Picker (tkinter) ─────────────────────────────────────────────────────

def _tkinter_available():
    """Check if tkinter can actually open a window (needs a display)."""
    try:
        import tkinter as tk
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False

def open_file_picker():
    """
    Opens a native file dialog if a display is available.
    Falls back to a terminal path prompt if tkinter/display is missing.
    Returns the chosen path string, or None if cancelled.
    """
    if _tkinter_available():
        result = {"path": None}

        def _run():
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                chosen = filedialog.askopenfilename(
                    title="Select a file to share",
                    filetypes=[
                        ("Images",  "*.png *.jpg *.jpeg *.gif *.bmp *.webp"),
                        ("Videos",  "*.mp4 *.mov *.avi *.mkv *.webm"),
                        ("All files", "*.*"),
                    ],
                )
                root.destroy()
                result["path"] = chosen or None
            except Exception:
                result["path"] = None

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=60)
        return result["path"]
    else:
        # No display available — ask for the path directly in the terminal
        return _terminal_path_prompt()

def _terminal_path_prompt():
    """
    Fallback: temporarily drop out of the TUI and let the user type a file path.
    Returns the path string or None if left blank.
    """
    # Pause TUI rendering, drop to normal terminal line
    sys.stdout.write("\033[?1049l")   # leave alternate screen
    sys.stdout.flush()
    try:
        sys.stdout.write(
            C_DIM + "\n  No GUI display detected. Enter file path manually.\n" +
            C_ACCENT + "  Path ❯ " + RESET
        )
        sys.stdout.flush()
        path = sys.stdin.readline().strip()
    except (EOFError, KeyboardInterrupt):
        path = ""
    finally:
        sys.stdout.write("\033[?1049h\033[H\033[2J")  # re-enter alternate screen
        sys.stdout.flush()
        render_screen()
    return path if path else None

# ── Progress Bar Renderer ─────────────────────────────────────────────────────

def render_progress_bar(percent, width=40):
    """Return an inline ANSI progress bar string."""
    filled = int(width * percent / 100)
    empty  = width - filled
    bar    = C_PROGRESS + "█" * filled + C_PROG_BG + "░" * empty + RESET
    label  = C_CODE + f" {percent:3d}%" + RESET
    return bar + label

# ── Local File Persistence ────────────────────────────────────────────────────

def load_local_history():
    if not os.path.exists(HISTORY_FILE):
        return
    try:
        with open(HISTORY_FILE, "r") as f:
            saved_data = json.load(f)
            with state_lock:
                state["raw_messages"] = saved_data.get("raw_messages", [])
                state["messages"] = []
                for idx, msg_dict in enumerate(state["raw_messages"]):
                    line = build_line(
                        msg_dict.get("name", ""),
                        msg_dict.get("text", ""),
                        msg_dict.get("time", ""),
                        kind=msg_dict.get("type", "chat"),
                        num_idx=idx + 1
                    )
                    state["messages"].append(line)
    except Exception:
        pass

def save_local_history():
    try:
        with state_lock:
            clean_raw = [m for m in state["raw_messages"] if m.get("type") != "help_cmd"]
            data_to_save = {"raw_messages": clean_raw[-500:]}
        with open(HISTORY_FILE, "w") as f:
            json.dump(data_to_save, f, indent=4)
    except Exception:
        pass

# ── Message Builder ────────────────────────────────────────────────────────────

def build_line(name, text, time_str, kind="chat", num_idx=None):
    idx_prefix = f"{C_DIM}[{num_idx:02d}]{RESET} " if num_idx is not None else "     "
    if kind == "system":
        return idx_prefix + C_SYSTEM + f"✦  {text}" + RESET
    elif kind == "error":
        return idx_prefix + C_ERROR  + f"¡  {text}" + RESET
    elif kind == "code":
        return idx_prefix + C_SYSTEM + "Code Generated ❯ " + C_CODE + text + RESET
    elif kind == "help_cmd":
        parts = text.split("||")
        cmd_part  = C_CMD_NAME + parts[0] + RESET
        arg_part  = C_CMD_ARG  + parts[1] + RESET if len(parts) > 2 else ""
        desc_part = C_TEXT     + parts[-1] + RESET
        return f"  ⚡ {cmd_part}{arg_part} {C_DIM}─➔{RESET} {desc_part}"
    else:
        return (idx_prefix + C_TIME + f"[{time_str}] " +
                C_NAME + f"@{name:<12} " + RESET +
                C_BORDER + "❯ " + RESET +
                C_TEXT + text + RESET)

def rebuild_all_messages():
    state["messages"] = []
    for idx, msg_dict in enumerate(state["raw_messages"]):
        line = build_line(
            msg_dict.get("name", ""),
            msg_dict.get("text", ""),
            msg_dict.get("time", ""),
            kind=msg_dict.get("type", "chat"),
            num_idx=idx + 1
        )
        state["messages"].append(line)

def add_message_struct(msg_dict, force_render=True):
    with state_lock:
        state["raw_messages"].append(msg_dict)
        if len(state["raw_messages"]) > 500:
            state["raw_messages"].pop(0)
        rebuild_all_messages()
    if force_render:
        render_screen()
    save_local_history()

def clear_help_messages():
    with state_lock:
        filtered_raw = []
        for raw in state["raw_messages"]:
            if raw.get("type") != "help_cmd" and not (
                raw.get("type") == "system" and "SYSTEM COMMAND CONTROLS" in raw.get("text", "")
            ):
                filtered_raw.append(raw)
        state["raw_messages"] = filtered_raw
        rebuild_all_messages()
    render_screen()

# ── Screen Renderer ────────────────────────────────────────────────────────────

def term_size():
    try:
        sz = os.get_terminal_size()
        return sz.lines, sz.columns
    except OSError:
        return 24, 80

def render_screen():
    with state_lock:
        room            = state["room"]
        room_owner      = state["room_owner"]
        members         = list(state["members"])
        msgs            = list(state["messages"])
        rooms           = list(state["rooms"])
        name            = state["name"]
        sel_mode        = state["selection_mode"]
        emoji_mode      = state["emoji_mode"]
        sel_idx         = state["selected_index"]
        upload_pct      = state["upload_progress"]
        upload_fname    = state["upload_filename"]

    rows, cols = term_size()

    # ── Adaptive layout thresholds ────────────────────────────────────────────
    # cols < 60  → hide sidebar entirely, chat takes full width
    # cols 60-80 → shrink sidebar to 18
    # cols > 80  → full sidebar at 24
    MIN_COLS = 20
    MIN_ROWS = 8
    cols = max(cols, MIN_COLS)
    rows = max(rows, MIN_ROWS)

    if cols < 60:
        SHOW_SIDE = False
        SIDE_W    = 0
        CHAT_W    = max(4, cols - 2)
    elif cols < 80:
        SHOW_SIDE = True
        SIDE_W    = 18
        CHAT_W    = max(4, cols - SIDE_W - 3)
    else:
        SHOW_SIDE = True
        SIDE_W    = 24
        CHAT_W    = max(4, cols - SIDE_W - 3)

    # Fixed rows consumed outside the chat body:
    #   1: top border  2: title bar  3: sub-separator
    #   +1: separator above footer  +1: footer line  +1: bottom border
    #   +1: prompt line (lives on last terminal row, outside the box)
    FIXED_H = 7
    PROG_H  = 3 if (upload_pct >= 0 and rows > MIN_ROWS + 4) else 0
    BODY_H  = max(1, rows - FIXED_H - PROG_H)

    inner_w = cols - 2   # width between outer left/right borders

    out = []
    out.append("\033[?25l")
    current_row = 1

    # ── Header ────────────────────────────────────────────────────────────────
    active_channel = f"#{room}" if room else "NO CHANNEL"
    header_title   = " ⚡ TermMSG "
    header_status  = f" {active_channel} "

    # Truncate status if too narrow
    max_status_w  = max(0, inner_w - len(header_title) - 2)
    header_status = header_status[:max_status_w] if len(header_status) > max_status_w else header_status
    center_space  = max(0, inner_w - len(header_title) - len(header_status))
    top_bar_content = C_NAME + header_title + C_BORDER + (H * center_space) + C_ACCENT + header_status + RESET

    out.append(cursor_to(current_row, 1) + C_BORDER + TL + H * inner_w + TR + RESET + clear_line())
    current_row += 1
    out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + pad_to(top_bar_content, inner_w) + C_BORDER + V + RESET + clear_line())
    current_row += 1

    # Sub-header separator — with or without sidebar divider
    if SHOW_SIDE:
        out.append(cursor_to(current_row, 1) + C_BORDER + VL + H * CHAT_W + TT + H * SIDE_W + VR + RESET + clear_line())
    else:
        out.append(cursor_to(current_row, 1) + C_BORDER + VL + H * inner_w + VR + RESET + clear_line())
    current_row += 1

    # ── Sidebar lines (only built when visible) ───────────────────────────────
    side_lines = []
    if SHOW_SIDE:
        usable_side = max(2, SIDE_W - 2)
        side_lines.append(C_ACCENT + " SERVERS" + RESET)
        side_lines.append(C_BORDER + " " + "╌" * (usable_side - 1) + RESET)
        if rooms:
            for r in rooms:
                label = f"#{r}"[:usable_side - 2]
                if r == room:
                    side_lines.append(C_NAME + " ●" + f"{label:<{usable_side - 2}}" + RESET)
                else:
                    side_lines.append(C_DIM + "  " + f"{label:<{usable_side - 2}}" + RESET)
        else:
            side_lines.append(C_DIM + " —" + RESET)
        side_lines.append("")
        side_lines.append(C_ACCENT + f" MEMBERS({len(members)})" + RESET)
        side_lines.append(C_BORDER + " " + "╌" * (usable_side - 1) + RESET)
        if room and members:
            for m in members:
                m_label = m[:usable_side - 3]
                if m == room_owner:
                    side_lines.append(C_CODE + " 👑 " + f"{m_label}" + RESET)
                else:
                    side_lines.append(C_TEXT + " ○ " + f"{m_label}" + RESET)
        else:
            side_lines.append(C_DIM + " —" + RESET)
        while len(side_lines) < BODY_H:
            side_lines.append("")

    # ── Chat area ─────────────────────────────────────────────────────────────
    visible_msgs    = msgs[-BODY_H:] if len(msgs) >= BODY_H else msgs
    chat_lines      = [""] * (BODY_H - len(visible_msgs)) + visible_msgs
    slice_start_idx = max(0, len(msgs) - BODY_H)

    for i in range(BODY_H):
        chat_raw = chat_lines[i] if i < len(chat_lines) else ""
        side_raw = side_lines[i] if SHOW_SIDE and i < len(side_lines) else ""

        slot_index = i - (BODY_H - len(visible_msgs))
        if sel_mode and slot_index >= 0:
            global_msg_idx = slice_start_idx + slot_index
            if global_msg_idx == sel_idx:
                chat_raw = BG_SELECT + " ➔ " + strip_ansi(chat_raw) + RESET

        chat_part = trunc_visible(" " + chat_raw, CHAT_W)
        chat_part = pad_to(chat_part, CHAT_W)

        if SHOW_SIDE:
            side_part = trunc_visible(" " + side_raw, SIDE_W)
            side_part = pad_to(side_part, SIDE_W)
            out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + chat_part + C_BORDER + V + RESET + side_part + C_BORDER + V + RESET + clear_line())
        else:
            out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + chat_part + C_BORDER + V + RESET + clear_line())
        current_row += 1

    # ── Upload Progress Bar ───────────────────────────────────────────────────
    if PROG_H > 0:
        bar_width  = max(4, CHAT_W - 20)
        bar_str    = render_progress_bar(upload_pct, width=bar_width)
        fname_trunc = upload_fname[:max(0, CHAT_W - bar_width - 8)]
        prog_line  = C_DIM + f" ↑ {fname_trunc} " + RESET + bar_str
        prog_line  = pad_to(prog_line, CHAT_W)

        if SHOW_SIDE:
            sep_line = C_BORDER + VL + H * CHAT_W + BT + H * SIDE_W + VR + RESET
            sep_line2 = C_BORDER + VL + H * CHAT_W + TT + H * SIDE_W + VR + RESET
            prog_row  = C_BORDER + V + RESET + prog_line + C_BORDER + V + RESET + pad_to("", SIDE_W) + C_BORDER + V + RESET
        else:
            sep_line  = C_BORDER + VL + H * inner_w + VR + RESET
            sep_line2 = C_BORDER + VL + H * inner_w + VR + RESET
            prog_row  = C_BORDER + V + RESET + prog_line + C_BORDER + V + RESET

        out.append(cursor_to(current_row, 1) + sep_line  + clear_line()); current_row += 1
        out.append(cursor_to(current_row, 1) + prog_row  + clear_line()); current_row += 1
        out.append(cursor_to(current_row, 1) + sep_line2 + clear_line()); current_row += 1
    else:
        if SHOW_SIDE:
            out.append(cursor_to(current_row, 1) + C_BORDER + VL + H * CHAT_W + BT + H * SIDE_W + VR + RESET + clear_line())
        else:
            out.append(cursor_to(current_row, 1) + C_BORDER + VL + H * inner_w + VR + RESET + clear_line())
        current_row += 1

    # ── Footer ────────────────────────────────────────────────────────────────
    if sel_mode:
        raw_footer = "  ▲/▼ Navigate  ENTER Delete  ESC Cancel"
    elif emoji_mode:
        # At small widths just show number hints, not full emoji row
        if cols < 60:
            raw_footer = " EMOJI: 1-9, 10, 0=exit"
        else:
            emoji_str  = " ".join([f"[{i+1}]{e}" for i, e in enumerate(EMOJI_LIST)])
            raw_footer = f" {emoji_str}  [0]=exit"
    else:
        role_label = "(OWNER)" if room_owner == name else "(MEMBER)"
        if cols < 50:
            # Very narrow: just show name
            raw_footer = f" @{name} {role_label}"
        elif cols < 80:
            # Medium: name + short hint
            raw_footer = f" @{name} {role_label}  /help for commands"
        else:
            raw_footer = f" @{name} {role_label}    Type /help or Ctrl+E for features"

    footer_content = trunc_visible(
        (C_CODE if sel_mode else C_DIM) + raw_footer + RESET,
        inner_w
    )
    footer_content = pad_to(footer_content, inner_w)

    out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + footer_content + C_BORDER + V + RESET + clear_line())
    current_row += 1
    out.append(cursor_to(current_row, 1) + C_BORDER + BL + H * inner_w + BR + RESET + clear_line())

    # Prompt line
    if sel_mode:
        out.append(cursor_to(rows, 1) + C_CODE + " SELECT-DELETE " + C_BORDER + "❯ " + RESET + clear_line() + "\033[?25l")
    elif emoji_mode:
        out.append(cursor_to(rows, 1) + C_CODE + " EMOJI (1-10) " + C_BORDER + "❯ " + RESET + clear_line() + "\033[?25l")
    else:
        out.append(cursor_to(rows, 1) + "\033[?25h")

    sys.stdout.write("".join(out))
    sys.stdout.flush()

# ── Help ──────────────────────────────────────────────────────────────────────

def show_help():
    add_message_struct({"type": "system", "text": "── TERMSG SYSTEM COMMAND CONTROLS ───────────────────", "name": "", "time": ""})
    lines = [
        "/create|| <name>||Instantiate a brand new server channel room",
        "/invite||||Generate a timed room access registration token",
        "/join|| <code>||Connect to room using an active invite string",
        "/joinroom|| <name>||Jump directly into an existing room name from history",
        "/share|| [path]||Share a file — omit path to open a file picker dialog",
        "/emoji||||Open pop-up interaction matrix overlay panel array",
        "/delete||||Enter scroll mode to select and remove a message",
        "/leave||||Drop visibility access channel assignment context",
        "/rooms||||Query directory indexing for refreshed network list",
        "/members||||Force synchronized client mapping audit trace",
        "/quit||||Safely spin down app connection runtime modules",
    ]
    for text in lines:
        add_message_struct({"type": "help_cmd", "text": text, "name": "", "time": ""})

# ── Network ────────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, host, port, name):
        self.host  = host
        self.port  = port
        self.name  = name
        self.sock  = None
        self.buf   = ""
        self._stop = False

    def connect(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect((self.host, self.port))
        self.sock.settimeout(None)
        self.send({"type": "join", "name": self.name})
        threading.Thread(target=self._recv, daemon=True).start()

    def send(self, data):
        try:
            self.sock.sendall((json.dumps(data) + "\n").encode())
        except Exception:
            pass

    def _recv(self):
        while not self._stop:
            try:
                chunk = self.sock.recv(4096).decode("utf-8", errors="ignore")
                if not chunk:
                    break
                self.buf += chunk
                while "\n" in self.buf:
                    line, self.buf = self.buf.split("\n", 1)
                    line = line.strip()
                    if line:
                        try:
                            self._handle(json.loads(line))
                        except Exception:
                            pass
            except Exception:
                break
        add_message_struct({"type": "error", "text": "Connection state dropped from main host interface.", "name": "", "time": ""})

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass

    def _handle(self, data):
        t = data.get("type")

        if t == "welcome":
            with state_lock:
                state["connected"] = True
            add_message_struct({"type": "system", "text": data["message"], "name": "", "time": ""})

        elif t == "room_list":
            with state_lock:
                state["rooms"] = data.get("rooms", [])
            render_screen()

        elif t == "joined_room":
            with state_lock:
                state["room"]       = data["room"]
                state["room_owner"] = data.get("owner", "")
                state["messages"]   = []
                state["raw_messages"] = []
            for msg in data.get("history", []):
                add_message_struct(msg, force_render=False)
            add_message_struct({"type": "system", "text": f"Context mapped successfully onto channel #{data['room']}", "name": "", "time": ""})

        elif t == "member_list":
            with state_lock:
                if data["room"] == state["room"]:
                    state["members"]    = data.get("members", [])
                    state["room_owner"] = data.get("owner", "")
            render_screen()

        elif t == "invite_code":
            mins = data["expires"] // 60
            add_message_struct({"type": "system", "text": f"Temporary invitation token allocated for #{data['room']} (Valid {mins}m)", "name": "", "time": ""})
            add_message_struct({"type": "code", "text": data["code"], "name": "", "time": ""})

        elif t in ("message", "system", "error"):
            add_message_struct(data)

        elif t == "file_share":
            filename  = data.get("filename", "file")
            file_data = data.get("file_data", "")
            sender    = data.get("name", "System")
            msg_time  = data.get("time", "")

            def save_file_worker():
                try:
                    downloads = get_downloads_dir()
                    target_path = downloads / filename

                    # Avoid overwriting existing files
                    if target_path.exists():
                        base, ext = os.path.splitext(filename)
                        target_path = downloads / f"{base}_{int(time.time())}{ext}"

                    with open(target_path, "wb") as f:
                        f.write(base64.b64decode(file_data.encode("utf-8")))

                    add_message_struct({
                        "type": "system",
                        "text": f"📥 @{sender} sent '{filename}' → saved to Downloads",
                        "name": sender,
                        "time": msg_time
                    })
                except Exception as e:
                    add_message_struct({"type": "error", "text": f"Failed to save incoming file: {e}", "name": "", "time": ""})

            threading.Thread(target=save_file_worker, daemon=True).start()

        elif t == "refresh_history":
            with state_lock:
                current_room = state["room"]
            if current_room == data.get("room"):
                with state_lock:
                    state["raw_messages"] = []
                    state["messages"]     = []
                self.send({"type": "join_name", "room": current_room})

# ── File Upload Worker (with progress bar) ────────────────────────────────────

def do_file_upload(client: "Client", path: str, active_room: str):
    """Reads, encodes and sends a file while updating the upload progress bar."""
    try:
        filename = os.path.basename(path)
        file_size = os.path.getsize(path)

        # Show progress bar at 0%
        with state_lock:
            state["upload_progress"] = 0
            state["upload_filename"] = filename
        render_screen()

        # Read file in chunks so we can animate the bar
        CHUNK = 256 * 1024  # 256 KB
        raw_chunks = []
        bytes_read = 0

        with open(path, "rb") as f:
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                raw_chunks.append(chunk)
                bytes_read += len(chunk)
                pct = min(99, int(bytes_read / max(file_size, 1) * 80))  # 0–80 for reading
                with state_lock:
                    state["upload_progress"] = pct
                render_screen()
                time.sleep(0.01)  # tiny delay so bar is visible

        # Encode
        with state_lock:
            state["upload_progress"] = 85
        render_screen()
        encoded = base64.b64encode(b"".join(raw_chunks)).decode("utf-8")

        with state_lock:
            state["upload_progress"] = 95
        render_screen()

        # Send
        client.send({
            "type":      "file_share",
            "room":      active_room,
            "filename":  filename,
            "file_data": encoded
        })

        with state_lock:
            state["upload_progress"] = 100
        render_screen()
        time.sleep(0.4)  # brief moment to show 100%

    except Exception as e:
        add_message_struct({"type": "error", "text": f"Upload failed: {e}", "name": "", "time": ""})
    finally:
        with state_lock:
            state["upload_progress"] = -1
            state["upload_filename"] = ""
        render_screen()
        add_message_struct({"type": "system", "text": f"📤 File '{os.path.basename(path)}' sent to channel.", "name": "", "time": ""})

# ── Interactive Delete ─────────────────────────────────────────────────────────

def enter_selection_mode(client: Client):
    with state_lock:
        msgs = list(state["raw_messages"])
        if not msgs:
            state["raw_messages"].append({"type": "error", "text": "No messages to delete.", "name": "", "time": ""})
            rebuild_all_messages()
            render_screen()
            return
        state["selection_mode"]  = True
        state["selected_index"]  = len(msgs) - 1

    render_screen()
    import termios, tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while True:
            ch1 = sys.stdin.read(1)
            if ch1 == '\x1b':
                ch2 = sys.stdin.read(1)
                if ch2 == '[':
                    ch3 = sys.stdin.read(1)
                    if ch3 == 'A':
                        with state_lock:
                            if state["selected_index"] > 0:
                                state["selected_index"] -= 1
                        render_screen()
                    elif ch3 == 'B':
                        with state_lock:
                            if state["selected_index"] < len(state["raw_messages"]) - 1:
                                state["selected_index"] += 1
                        render_screen()
                elif ch2 in ('\x1b', ''):
                    with state_lock: state["selection_mode"] = False
                    break
            elif ch1 in ('\r', '\n'):
                with state_lock:
                    idx  = state["selected_index"]
                    msgs = list(state["raw_messages"])
                    state["selection_mode"] = False
                if 0 <= idx < len(msgs):
                    target = msgs[idx]
                    if target.get("type", "message") == "message":
                        client.send({
                            "type":        "delete_message",
                            "text":        target.get("text"),
                            "sender_name": target.get("name"),
                            "msg_time":    target.get("time")
                        })
                        with state_lock:
                            if state["room_owner"] != state["name"]:
                                state["raw_messages"].pop(idx)
                                rebuild_all_messages()
                                state["raw_messages"].append({"type": "system", "text": "Message removed from local view.", "name": "", "time": ""})
                                rebuild_all_messages()
                    else:
                        with state_lock:
                            state["raw_messages"].append({"type": "error", "text": "System messages cannot be deleted.", "name": "", "time": ""})
                            rebuild_all_messages()
                break
            elif ch1 == '\x03':
                with state_lock: state["selection_mode"] = False
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    render_screen()

# ── Emoji Picker ───────────────────────────────────────────────────────────────

def enter_emoji_mode(client: Client):
    with state_lock:
        state["emoji_mode"] = True
    render_screen()

    import termios, tty, select
    fd  = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    chosen = None
    buf    = ""

    try:
        tty.setraw(fd)
        while True:
            ch = sys.stdin.read(1)
            if ch == '\x1b' or ch == '\x03':
                break
            elif ch in "0123456789":
                buf += ch
                val = int(buf)
                if val == 10:
                    chosen = EMOJI_LIST[9]; break
                elif 1 <= val <= 9:
                    r, _, _ = select.select([sys.stdin], [], [], 0.3)
                    if r:
                        nxt = sys.stdin.read(1)
                        if val == 1 and nxt == '0':
                            chosen = EMOJI_LIST[9]; break
                        else:
                            chosen = EMOJI_LIST[val - 1]
                            if nxt in "123456789":
                                chosen = EMOJI_LIST[int(nxt) - 1]
                            break
                    else:
                        chosen = EMOJI_LIST[val - 1]; break
                elif val == 0:
                    break
            else:
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    with state_lock:
        state["emoji_mode"] = False
    render_screen()

    if chosen:
        with state_lock:
            in_room = state["room"]
        if not in_room:
            add_message_struct({"type": "error", "text": "No channel selected. Use /create or /join first.", "name": "", "time": ""})
        else:
            client.send({"type": "message", "text": chosen})

# ── Input Loop ─────────────────────────────────────────────────────────────────

def input_loop(client: Client):
    pt_style = PStyle.from_dict({"": "#ffffff", "prompt": "bold #00aaff"})
    kb = KeyBindings()

    @kb.add('c-e')
    def _(event):
        event.app.current_buffer.text = "/emoji"
        event.app.current_buffer.validate_and_handle()

    with patch_stdout(raw=True):
        while True:
            with state_lock:
                sel_mode = state["selection_mode"]
                emo_mode = state["emoji_mode"]

            if sel_mode:
                enter_selection_mode(client); continue
            if emo_mode:
                enter_emoji_mode(client);     continue

            render_screen()
            try:
                user_input = prompt(" TERMSG ❯ ", style=pt_style, key_bindings=kb)
            except (EOFError, KeyboardInterrupt):
                break

            user_input = user_input.strip()
            if not user_input:
                continue

            clear_help_messages()

            if user_input.startswith("/"):
                parts = user_input[1:].split(None, 1)
                cmd   = parts[0].lower() if parts else ""
                arg   = parts[1].strip() if len(parts) > 1 else ""

                if cmd == "quit":
                    break

                elif cmd == "help":
                    show_help()

                elif cmd == "create":
                    if not arg:
                        add_message_struct({"type": "error", "text": "Usage: /create <name>", "name": "", "time": ""})
                    else:
                        client.send({"type": "create_room", "room": arg})

                elif cmd == "invite":
                    client.send({"type": "gen_invite"})

                elif cmd == "join":
                    if not arg:
                        add_message_struct({"type": "error", "text": "Usage: /join <code>", "name": "", "time": ""})
                    else:
                        client.send({"type": "join_room", "code": arg.upper()})

                elif cmd == "joinroom":
                    if not arg:
                        add_message_struct({"type": "error", "text": "Usage: /joinroom <name>", "name": "", "time": ""})
                    else:
                        client.send({"type": "join_name", "room": arg})

                elif cmd == "share":
                    with state_lock:
                        active_room = state["room"]

                    if not active_room:
                        add_message_struct({"type": "error", "text": "No channel active. Cannot share a file.", "name": "", "time": ""})
                        continue

                    # If no path given → open file picker dialog
                    if not arg:
                        add_message_struct({"type": "system", "text": "Opening file picker — select a file to share...", "name": "", "time": ""})
                        chosen_path = open_file_picker()
                        if not chosen_path:
                            add_message_struct({"type": "system", "text": "File picker cancelled. No file selected.", "name": "", "time": ""})
                            continue
                        arg = chosen_path

                    if not os.path.exists(arg):
                        add_message_struct({"type": "error", "text": f"Path not found: {arg}", "name": "", "time": ""})
                        continue

                    # Run upload in background so UI stays responsive
                    threading.Thread(
                        target=do_file_upload,
                        args=(client, arg, active_room),
                        daemon=True
                    ).start()

                elif cmd == "delete":
                    with state_lock: state["selection_mode"] = True
                    continue

                elif cmd == "emoji":
                    with state_lock: state["emoji_mode"] = True
                    continue

                elif cmd == "leave":
                    client.send({"type": "leave_room"})
                    with state_lock:
                        state["room"]       = None
                        state["room_owner"] = ""
                        state["members"]    = []
                    render_screen()

                elif cmd == "rooms":
                    client.send({"type": "get_rooms"})

                elif cmd == "members":
                    client.send({"type": "get_members"})

                else:
                    add_message_struct({"type": "error", "text": f"Unknown command: /{cmd}", "name": "", "time": ""})
            else:
                with state_lock:
                    in_room = state["room"]
                if not in_room:
                    add_message_struct({"type": "error", "text": "No channel selected. Use /create or /join first.", "name": "", "time": ""})
                else:
                    client.send({"type": "message", "text": user_input})

    show_cursor()
    client.close()
    sys.stdout.write("\033[?1049l")
    sys.stdout.flush()
    print("Session disconnected. Goodbye.")

# ── Boot Screen ────────────────────────────────────────────────────────────────

def boot_screen():
    sys.stdout.write("\033[H\033[2J")
    sys.stdout.flush()
    rows, cols = term_size()
    pad = " " * max((cols - 55) // 2, 0)
    print("\n" * 2)
    print(pad + BOLD + ansi(38, 5, 33)  + "████████ ██████  ██████  ███    ███ ███████  ██████  " + RESET)
    print(pad + BOLD + ansi(38, 5, 39)  + "   ██    ██      ██   ██ ████  ████ ██      ██       " + RESET)
    print(pad + BOLD + ansi(38, 5, 45)  + "   ██    ██████  ██████  ██ ████ ██ ███████ ██   ███ " + RESET)
    print(pad + BOLD + ansi(38, 5, 117) + "   ██    ██      ██   ██ ██  ██  ██      ██ ██    ██ " + RESET)
    print(pad + BOLD + ansi(38, 5, 159) + "   ██    ██████  ██   ██ ██      ██ ███████  ██████  " + RESET)
    print("\n" + pad + C_DIM + "                  --- TERMSG STACK ---" + RESET)
    print("\n" * 2)
    print(C_BORDER + "─" * cols + RESET)
    print()

def main():
    boot_screen()
    load_local_history()

    name = ""
    while not name.strip():
        name = input(C_DIM + "  Set Identity Handle ❯ " + RESET).strip()
    name = name[:20]

    host = input(C_DIM + "  Orchestrator Host URL / IP (Default: 127.0.0.1) ❯ " + RESET).strip() or "127.0.0.1"

    if "tcp://" in host:
        host = host.replace("tcp://", "")

    if ":" in host and not host.startswith("["):
        parts = host.split(":")
        host  = parts[0]
        port  = int(parts[1])
    else:
        port_str = input(C_DIM + "  Service Network Port (Default: 5555) ❯ " + RESET).strip()
        port     = int(port_str) if port_str.isdigit() else 5555

    state["name"] = name
    client = Client(host, port, name)
    try:
        client.connect()
    except Exception as e:
        print(C_ERROR + f"Connection failed: {e}" + RESET)
        sys.exit(1)

    sys.stdout.write("\033[?1049h\033[H\033[2J")
    sys.stdout.flush()

    try:
        signal.signal(signal.SIGWINCH, lambda *_: render_screen())
    except (AttributeError, OSError):
        pass

    input_loop(client)

if __name__ == "__main__":
    main()