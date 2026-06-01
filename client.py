import socket
import threading
import json
import sys
import os
import signal
import time
import re
import base64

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

# White and Blue Palette Profiles
C_TEXT        = ansi(38, 5, 255)  # Clean Pure White
C_NAME        = BOLD + ansi(38, 5, 159) # Crisp Light Cyan Blue
C_TIME        = ansi(38, 5, 74)   # Soft Sky Blue Timestamps
C_SYSTEM      = ansi(38, 5, 117) + ITALIC # Muted Blue Information
C_ACCENT      = BOLD + ansi(38, 5, 39) # High-Contrast Electric Blue Accent
C_DIM         = ansi(38, 5, 244)  # Muted Mid-Grey Text Labels
C_BORDER      = ansi(38, 5, 27)   # Deep Royal Blue Wireframe Framing
C_CODE        = BOLD + ansi(38, 5, 51) # Neon Cyan String Highlight
C_ERROR       = BOLD + ansi(38, 5, 197) # Vibrant Crimson Alert
BG_SELECT     = ansi(48, 5, 27) + BOLD + ansi(38, 5, 255) # Highlight Row Block

# Dynamic Command Logging Highlight Tokens
C_CMD_NAME    = BOLD + ansi(38, 5, 81) # Cyan-Blue Command Token
C_CMD_ARG     = ansi(38, 5, 153)       # Soft Light Ice-Blue Argument Identifier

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
H  = "─"
V  = "│"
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
}
state_lock = threading.Lock()
HISTORY_FILE = "chat_history.json"

# Static Global Emoji Standard Index List Mapping 1-10 Options
EMOJI_LIST = ["😀", "😂", "🔥", "👍", "🙌", "🎉", "❤️", "🚀", "👀", "💯"]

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
        cmd_part = C_CMD_NAME + parts[0] + RESET
        arg_part = C_CMD_ARG + parts[1] + RESET if len(parts) > 2 else ""
        desc_part = C_TEXT + parts[-1] + RESET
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
            msg_dict.get("name",""), 
            msg_dict.get("text",""), 
            msg_dict.get("time",""), 
            kind=msg_dict.get("type","chat"),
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
            if raw.get("type") != "help_cmd" and not (raw.get("type") == "system" and "SYSTEM COMMAND CONTROLS" in raw.get("text", "")):
                filtered_raw.append(raw)
        state["raw_messages"] = filtered_raw
        rebuild_all_messages()
    render_screen()

# ── Direct Refresh Screen Draw Engine ──────────────────────────────────────────

def term_size():
    try:
        sz = os.get_terminal_size()
        return sz.lines, sz.columns
    except OSError:
        return 24, 80

def render_screen():
    with state_lock:
        room       = state["room"]
        room_owner = state["room_owner"]
        members    = list(state["members"])
        msgs       = list(state["messages"])
        rooms      = list(state["rooms"])
        name       = state["name"]
        sel_mode   = state["selection_mode"]
        emoji_mode = state["emoji_mode"]
        sel_idx    = state["selected_index"]

    rows, cols = term_size()

    UI_ROWS  = max(10, rows - 1)
    SIDE_W   = 24
    CHAT_W   = max(10, cols - SIDE_W - 3)
    HEADER_H = 3
    FOOTER_H = 3
    BODY_H   = max(2, UI_ROWS - HEADER_H - FOOTER_H)

    out = []
    out.append("\033[?25l")
    current_row = 1

    active_channel = f"#{room}" if room else "DISCONNECTED"
    header_title   = " ⚡ TermMSG "
    header_status  = f" CHANNEL: {active_channel} "
    
    center_space   = cols - len(header_title) - len(header_status) - 2
    if center_space < 1: center_space = 1
    
    top_bar_content = C_NAME + header_title + C_BORDER + ("─" * center_space) + C_ACCENT + header_status + RESET
    
    out.append(cursor_to(current_row, 1) + C_BORDER + TL + H * (cols - 2) + TR + RESET + clear_line())
    current_row += 1
    out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + pad_to(top_bar_content, cols - 2) + C_BORDER + V + RESET + clear_line())
    current_row += 1
    out.append(cursor_to(current_row, 1) + C_BORDER + VL + H * CHAT_W + TT + H * SIDE_W + VR + RESET + clear_line())
    current_row += 1

    # ── Sidebar Columns ───────────────────────────────────────────────────────
    side_lines = []
    side_lines.append(C_ACCENT + "  SERVERS" + RESET)
    side_lines.append(C_BORDER + "  " + "╌" * (SIDE_W - 4) + RESET)
    
    if rooms:
        for r in rooms:
            if r == room:
                side_lines.append(C_NAME + "  ● #" + f"{r:<16}" + RESET)
            else:
                side_lines.append(C_DIM + "    #" + f"{r:<16}" + RESET)
    else:
        side_lines.append(C_DIM + "    No channels active" + RESET)

    side_lines.append("")  
    side_lines.append(C_ACCENT + f"  MEMBERS ({len(members)})" + RESET)
    side_lines.append(C_BORDER + "  " + "╌" * (SIDE_W - 4) + RESET)
    
    if room and members:
        for m in members:
            if m == room_owner:
                side_lines.append(C_CODE + "  👑 " + f"{m[:14]:<14}" + RESET)
            else:
                side_lines.append(C_TEXT + "  ○ " + f"{m[:16]:<16}" + RESET)
    else:
        side_lines.append(C_DIM + "    Empty room context" + RESET)

    while len(side_lines) < BODY_H:
        side_lines.append("")

    # ── Left Chat Area ────────────────────────────────────────────────────────
    visible_count = BODY_H
    visible_msgs  = msgs[-visible_count:] if len(msgs) >= visible_count else msgs
    chat_lines    = [""] * (visible_count - len(visible_msgs)) + visible_msgs

    slice_start_idx = max(0, len(msgs) - visible_count)

    for i in range(BODY_H):
        chat_raw  = chat_lines[i] if i < len(chat_lines) else ""
        side_raw  = side_lines[i] if i < len(side_lines) else ""

        slot_index = i - (visible_count - len(visible_msgs))
        if sel_mode and slot_index >= 0:
            global_msg_idx = slice_start_idx + slot_index
            if global_msg_idx == sel_idx:
                chat_raw = BG_SELECT + "  ➔  " + strip_ansi(chat_raw) + RESET

        chat_part = trunc_visible(" " + chat_raw, CHAT_W)
        chat_part = pad_to(chat_part, CHAT_W)
        side_part = trunc_visible(" " + side_raw, SIDE_W)
        side_part = pad_to(side_part, SIDE_W)

        out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + chat_part + C_BORDER + V + RESET + side_part + C_BORDER + V + RESET + clear_line())
        current_row += 1

    # ── Lower Control Panels ──────────────────────────────────────────────────
    out.append(cursor_to(current_row, 1) + C_BORDER + VL + H * CHAT_W + BT + H * SIDE_W + VR + RESET + clear_line())
    current_row += 1
    
    if sel_mode:
        footer_row_content = C_CODE + "  ▲/▼ Scroll History  │  ENTER Confirm Delete  │  ESC Abort Target Selection  " + RESET
    elif emoji_mode:
        emoji_str = " ".join([f"{C_ACCENT}[{idx+1}]{RESET}{emoji}" for idx, emoji in enumerate(EMOJI_LIST)])
        footer_row_content = f" {C_CODE}EMOJI POPUP:{RESET} {emoji_str} │ {C_ERROR}[0/ESC]{RESET} Exit"
    else:
        role_label = f"{C_CODE}(OWNER){RESET}" if room_owner == name else f"{C_DIM}(MEMBER){RESET}"
        identity_badge = C_DIM + " Identity Profile: " + C_NAME + f"@{name} " + role_label + RESET
        help_indicator = C_DIM + "Type " + C_ACCENT + "/help" + C_DIM + " or " + C_ACCENT + "Ctrl+E" + C_DIM + " for features " + RESET
        bot_space      = cols - len(strip_ansi(identity_badge)) - len(strip_ansi(help_indicator)) - 2
        if bot_space < 1: bot_space = 1
        footer_row_content = identity_badge + (" " * bot_space) + help_indicator

    out.append(cursor_to(current_row, 1) + C_BORDER + V + RESET + pad_to(footer_row_content, cols - 2) + C_BORDER + V + RESET + clear_line())
    current_row += 1
    out.append(cursor_to(current_row, 1) + C_BORDER + BL + H * (cols - 2) + BR + RESET + clear_line())

    if sel_mode:
        out.append(cursor_to(rows, 1) + C_CODE + " SCROLL-DELETE MODE " + C_BORDER + "❯ " + RESET + clear_line() + "\033[?25l")
    elif emoji_mode:
        out.append(cursor_to(rows, 1) + C_CODE + " CHOOSE EMOJI DIGIT (1-10) " + C_BORDER + "❯ " + RESET + clear_line() + "\033[?25l")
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
        "/share|| <path>||Share an image or video file with the channel",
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
        self.host   = host
        self.port   = port
        self.name   = name
        self.sock   = None
        self.buf    = ""
        self._stop  = False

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
                state["room"] = data["room"]
                state["room_owner"] = data.get("owner", "")
                state["messages"] = []
                state["raw_messages"] = []
            
            history_payloads = data.get("history", [])
            for msg in history_payloads:
                add_message_struct(msg, force_render=False)
                
            add_message_struct({"type": "system", "text": f"Context mapped successfully onto channel #{data['room']}", "name": "", "time": ""})

        elif t == "member_list":
            with state_lock:
                if data["room"] == state["room"]:
                    state["members"] = data.get("members", [])
                    state["room_owner"] = data.get("owner", "")
            render_screen()

        elif t == "invite_code":
            mins = data["expires"] // 60
            add_message_struct({"type": "system", "text": f"Temporary invitation token allocated for #{data['room']} (Valid {mins}m)", "name": "", "time": ""})
            add_message_struct({"type": "code", "text": data["code"], "name": "", "time": ""})

        elif t == "message" or t == "system" or t == "error":
            add_message_struct(data)

        elif t == "file_share":
            filename = data.get("filename", "file")
            file_data = data.get("file_data", "")
            sender = data.get("name", "System")
            msg_time = data.get("time", "")
            
            def save_file_worker():
                try:
                    os.makedirs("shared_files", exist_ok=True)
                    target_path = os.path.join("shared_files", filename)
                    
                    if os.path.exists(target_path):
                        base, ext = os.path.splitext(filename)
                        target_path = os.path.join("shared_files", f"{base}_{int(time.time())}{ext}")
                        
                    with open(target_path, "wb") as f:
                        f.write(base64.b64decode(file_data.encode("utf-8")))
                    
                    add_message_struct({
                        "type": "system",
                        "text": f"📥 Received media file from @{sender} -> Saved to '{target_path}'",
                        "name": sender,
                        "time": msg_time
                    })
                except Exception as e:
                    add_message_struct({"type": "error", "text": f"Failed to save incoming file payload: {e}", "name": "", "time": ""})
                    
            threading.Thread(target=save_file_worker, daemon=True).start()

        elif t == "refresh_history":
            with state_lock:
                current_room = state["room"]
            if current_room == data.get("room"):
                with state_lock:
                    state["raw_messages"] = []
                    state["messages"] = []
                self.send({"type": "join_name", "room": current_room})

# ── Interactive Delete Handlers ───────────────────────────────────────────────

def enter_selection_mode(client: Client):
    with state_lock:
        msgs = list(state["raw_messages"])
        if not msgs:
            state["raw_messages"].append({"type": "error", "text": "No trace variables present in active console logging canvas to isolate for deletion.", "name": "", "time": ""})
            rebuild_all_messages()
            render_screen()
            return
        state["selection_mode"] = True
        state["selected_index"] = len(msgs) - 1

    render_screen()
    import termios
    import tty
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while True:
            ch1 = sys.stdin.read(1)
            if ch1 == '\x1b':
                ch2 = sys.stdin.read(1)
                if ch2 == '[':
                    ch3 = sys.stdin.read(1)
                    if ch3 == 'A':  # Arrow Up
                        with state_lock:
                            if state["selected_index"] > 0:
                                state["selected_index"] -= 1
                        render_screen()
                    elif ch3 == 'B':  # Arrow Down
                        with state_lock:
                            if state["selected_index"] < len(state["raw_messages"]) - 1:
                                state["selected_index"] += 1
                        render_screen()
                elif ch2 == '\x1b' or ch2 == '':
                    with state_lock: state["selection_mode"] = False
                    break
            elif ch1 == '\r' or ch1 == '\n':
                with state_lock:
                    idx = state["selected_index"]
                    msgs = list(state["raw_messages"])
                    state["selection_mode"] = False
                
                if idx >= 0 and idx < len(msgs):
                    target_msg = msgs[idx]
                    if target_msg.get("type", "message") == "message":
                        client.send({
                            "type": "delete_message",
                            "text": target_msg.get("text"),
                            "sender_name": target_msg.get("name"),
                            "msg_time": target_msg.get("time")
                        })
                        
                        with state_lock:
                            if state["room_owner"] != state["name"]:
                                state["raw_messages"].pop(idx)
                                rebuild_all_messages()
                                state["raw_messages"].append({"type": "system", "text": "Target entry dropped from your local console instance view.", "name": "", "time": ""})
                                rebuild_all_messages()
                    else:
                        with state_lock:
                            state["raw_messages"].append({"type": "error", "text": "System metrics logs cannot be targeted for remote workspace removal.", "name": "", "time": ""})
                            rebuild_all_messages()
                break
            elif ch1 == '\x03':  
                with state_lock: state["selection_mode"] = False
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    render_screen()

# ── Interactive Emoji Menu Overlay Picker Layout Engine ──────────────────────────

def enter_emoji_mode(client: Client):
    with state_lock:
        state["emoji_mode"] = True
    render_screen()
    
    import termios
    import tty
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    
    chosen_emoji = None
    input_buffer = ""
    
    try:
        tty.setraw(fd)
        while True:
            ch = sys.stdin.read(1)
            
            if ch == '\x1b':  
                break
            elif ch == '\x03':  
                break
            elif ch in "0123456789":
                input_buffer += ch
                val = int(input_buffer)
                
                if val == 10:
                    chosen_emoji = EMOJI_LIST[9]
                    break
                elif 1 <= val <= 9:
                    import select
                    r, _, _ = select.select([sys.stdin], [], [], 0.3)
                    if r:
                        next_ch = sys.stdin.read(1)
                        if val == 1 and next_ch == '0':
                            chosen_emoji = EMOJI_LIST[9]
                            break
                        else:
                            chosen_emoji = EMOJI_LIST[val - 1]
                            if next_ch in "123456789":
                                val2 = int(next_ch)
                                chosen_emoji = EMOJI_LIST[val2 - 1]
                            break
                    else:
                        chosen_emoji = EMOJI_LIST[val - 1]
                        break
                elif val == 0:
                    break
            else:
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        
    with state_lock:
        state["emoji_mode"] = False
    render_screen()
    
    if chosen_emoji:
        with state_lock:
            in_room = state["room"]
        if not in_room:
            add_message_struct({"type": "error", "text": "No target channel selected. Connect via invitation tracking code token or use /create", "name": "", "time": ""})
        else:
            client.send({"type": "message", "text": chosen_emoji})

# ── Input Loop ─────────────────────────────────────────────────────────────────

def input_loop(client: Client):
    pt_style = PStyle.from_dict({
        "":       "#ffffff",
        "prompt": "bold #00aaff",
    })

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
                enter_selection_mode(client)
                continue
            if emo_mode:
                enter_emoji_mode(client)
                continue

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
                        add_message_struct({"type": "error", "text": "Syntax checking validation error. Correct usage: /create <name>", "name": "", "time": ""})
                    else:
                        client.send({"type": "create_room", "room": arg})
                elif cmd == "invite":
                    client.send({"type": "gen_invite"})
                elif cmd == "join":
                    if not arg:
                        add_message_struct({"type": "error", "text": "Syntax checking validation error. Correct usage: /join <code>", "name": "", "time": ""})
                    else:
                        client.send({"type": "join_room", "code": arg.upper()})
                elif cmd == "joinroom":
                    if not arg:
                        add_message_struct({"type": "error", "text": "Syntax checking validation error. Correct usage: /joinroom <name>", "name": "", "time": ""})
                    else:
                        client.send({"type": "join_name", "room": arg})
                elif cmd == "share":
                    if not arg:
                        add_message_struct({"type": "error", "text": "Syntax checking validation error. Correct usage: /share <file_path>", "name": "", "time": ""})
                    elif not os.path.exists(arg):
                        add_message_struct({"type": "error", "text": f"File tracking lookup failure. Path does not exist: {arg}", "name": "", "time": ""})
                    else:
                        with state_lock:
                            active_room = state["room"]
                        if not active_room:
                            add_message_struct({"type": "error", "text": "No channel context active. File share aborted.", "name": "", "time": ""})
                        else:
                            def file_upload_worker(path, room_target):
                                try:
                                    filename = os.path.basename(path)
                                    add_message_struct({"type": "system", "text": f"Reading and processing stream payload: {filename}...", "name": "", "time": ""})
                                    with open(path, "rb") as f:
                                        encoded_string = base64.b64encode(f.read()).decode("utf-8")
                                    client.send({
                                        "type": "file_share",
                                        "room": room_target,
                                        "filename": filename,
                                        "file_data": encoded_string
                                    })
                                except Exception as e:
                                    add_message_struct({"type": "error", "text": f"File IO transmission pipeline failure: {e}", "name": "", "time": ""})
                                    
                            threading.Thread(target=file_upload_worker, args=(arg, active_room), daemon=True).start()
                elif cmd == "delete":
                    with state_lock: state["selection_mode"] = True
                    continue
                elif cmd == "emoji":
                    with state_lock: state["emoji_mode"] = True
                    continue
                elif cmd == "leave":
                    client.send({"type": "leave_room"})
                    with state_lock:
                        state["room"]    = None
                        state["room_owner"] = ""
                        state["members"] = []
                    render_screen()
                elif cmd == "rooms":
                    client.send({"type": "get_rooms"})
                elif cmd == "members":
                    client.send({"type": "get_members"})
                else:
                    add_message_struct({"type": "error", "text": f"Unparsed workspace console directive target: /{cmd}", "name": "", "time": ""})
            else:
                with state_lock:
                    in_room = state["room"]
                if not in_room:
                    add_message_struct({"type": "error", "text": "No target channel selected. Connect via invitation tracking code token or use /create", "name": "", "time": ""})
                else:
                    client.send({"type": "message", "text": user_input})

    show_cursor()
    client.close()
    sys.stdout.write("\033[?1049l") 
    sys.stdout.flush()
    print("Session disconnected. Goodbye.")

# ── Boot Screen Setup Layout ───────────────────────────────────────────────────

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

    host     = input(C_DIM + "  Orchestrator Host URL / IP (Default: 127.0.0.1) ❯ " + RESET).strip() or "127.0.0.1"
    
    if "tcp://" in host:
        host = host.replace("tcp://", "")
    
    if ":" in host and not host.startswith("["): 
        parts = host.split(":")
        host = parts[0]
        port = int(parts[1])
    else:
        port_str = input(C_DIM + "  Service Network Port (Default: 5555) ❯ " + RESET).strip()
        port     = int(port_str) if port_str.isdigit() else 5555

    state["name"] = name

    client = Client(host, port, name)
    try:
        client.connect()
    except Exception as e:
        print(C_ERROR + f"Socket orchestration routing failure: {e}" + RESET)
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