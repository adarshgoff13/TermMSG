import asyncio
import json
import random
import string
import time

class CoreEngine:
    def __init__(self, port=5555):
        self.port = port
        self.clients = {}     # reader/writer combo mapping -> identity info
        self.rooms = {}       # channel_name -> list of writers
        self.room_owners = {} # channel_name -> creator name string
        self.history = {}     # channel_name -> list of historical message dicts
        self.invites = {}     # token -> channel mappings
        self.CODE_TTL = 600   # 10 Minutes Token Expiration

    def generate_token(self):
        pool = string.ascii_uppercase + string.digits
        while True:
            code = "".join(random.choices(pool, k=8))
            if code not in self.invites:
                return code

    async def run_janitor_loop(self):
        while True:
            await asyncio.sleep(10)
            now = time.time()
            expired = [k for k, v in self.invites.items() if v["expires"] < now]
            for token in expired:
                del self.invites[token]

    async def emit_to_writer(self, writer, payload):
        try:
            writer.write((json.dumps(payload) + "\n").encode())
            await writer.drain()
        except Exception:
            pass

    async def broadcast(self, room, payload, exclude_writer=None):
        targets = list(self.rooms.get(room, []))
        for writer in targets:
            if writer != exclude_writer:
                await self.emit_to_writer(writer, payload)

    async def broadcast_members(self, room):
        members = []
        for w, info in self.clients.items():
            if info["room"] == room:
                members.append(info["name"])
        owner_name = self.room_owners.get(room, "")
        await self.broadcast(room, {
            "type": "member_list", 
            "room": room, 
            "members": members,
            "owner": owner_name
        })

    async def broadcast_rooms(self):
        room_list = list(self.rooms.keys())
        for writer in self.clients.keys():
            await self.emit_to_writer(writer, {"type": "room_list", "rooms": room_list})

    async def client_handler(self, reader, writer):
        buf = ""
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                buf += data.decode("utf-8", errors="ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if line.strip():
                        await self.process_command(writer, json.loads(line.strip()))
        except Exception:
            pass
        finally:
            await self.disconnect_client(writer)

    async def process_command(self, writer, packet):
        t = packet.get("type")
        now_str = time.strftime("%H:%M")

        if t == "join":
            name = packet.get("name", "Guest")[:20]
            self.clients[writer] = {"name": name, "room": None}
            await self.emit_to_writer(writer, {"type": "welcome", "message": f"Connected to network stream as @{name}"})
            await self.emit_to_writer(writer, {"type": "room_list", "rooms": list(self.rooms.keys())})

        elif t == "create_room":
            room = packet.get("room", "").strip()[:20]
            info = self.clients.get(writer)
            if not room or not info:
                await self.emit_to_writer(writer, {"type": "error", "message": "Channel tag missing parameters."})
                return
            if room in self.rooms:
                await self.emit_to_writer(writer, {"type": "error", "message": "Channel collision. Tag matches existing room."})
                return
            self.rooms[room] = []
            self.history[room] = []
            self.room_owners[room] = info["name"] # Explicit owner assignment map tracing
            await self.switch_room(writer, room)
            await self.broadcast_rooms()

        elif t == "join_room":
            code = packet.get("code", "").strip().upper()
            entry = self.invites.get(code)
            if not entry or entry["expires"] < time.time():
                if code in self.invites: del self.invites[code]
                await self.emit_to_writer(writer, {"type": "error", "message": "Invitation token expired or unrecognized."})
                return
            await self.switch_room(writer, entry["room"])

        elif t == "join_name":
            room = packet.get("room", "").strip()
            if room in self.rooms:
                await self.switch_room(writer, room)

        elif t == "gen_invite":
            info = self.clients.get(writer)
            if not info or not info["room"]:
                await self.emit_to_writer(writer, {"type": "error", "message": "Must hook context onto channel before routing invites."})
                return
            code = self.generate_token()
            self.invites[code] = {"room": info["room"], "expires": time.time() + self.CODE_TTL}
            await self.emit_to_writer(writer, {"type": "invite_code", "code": code, "room": info["room"], "expires": self.CODE_TTL})

        elif t == "message":
            info = self.clients.get(writer)
            if info and info["room"]:
                msg_payload = {
                    "type": "message", "name": info["name"], "text": packet.get("text", ""), "time": now_str
                }
                if info["room"] in self.history:
                    self.history[info["room"]].append(msg_payload)
                    if len(self.history[info["room"]]) > 50:
                        self.history[info["room"]].pop(0)
                await self.broadcast(info["room"], msg_payload)

        elif t == "file_share":
            info = self.clients.get(writer)
            if info and info["room"]:
                share_payload = {
                    "type": "file_share",
                    "name": info["name"],
                    "filename": packet.get("filename", "unknown_file"),
                    "file_data": packet.get("file_data", ""),
                    "time": now_str
                }
                # Broadcast the actual file data to everyone connected
                await self.broadcast(info["room"], share_payload)
                
                # Append a lightweight text note to the history instead of storing massive Base64 strings
                history_msg = {
                    "type": "system",
                    "name": "System",
                    "text": f"@{info['name']} shared a file: {share_payload['filename']}",
                    "time": now_str
                }
                if info["room"] in self.history:
                    self.history[info["room"]].append(history_msg)
                    if len(self.history[info["room"]]) > 50:
                        self.history[info["room"]].pop(0)

        elif t == "delete_message":
            info = self.clients.get(writer)
            if info and info["room"]:
                owner_name = self.room_owners.get(info["room"], "")
                
                # Check for administrative execution privileges
                if info["name"] == owner_name:
                    if info["room"] in self.history:
                        self.history[info["room"]] = [
                            m for m in self.history[info["room"]] 
                            if not (m.get("text") == packet.get("text") and 
                                    m.get("name") == packet.get("sender_name") and 
                                    m.get("time") == packet.get("msg_time"))
                        ]
                    
                    await self.broadcast(info["room"], {
                        "type": "system", "text": f"Global message purge executed by Owner @{info['name']}."
                    })
                    await self.broadcast(info["room"], {"type": "refresh_history", "room": info["room"]})
                else:
                    # Client lacks owner authorization: send notice to local terminal context only
                    await self.emit_to_writer(writer, {
                        "type": "system", "text": "Notice: You are not room owner. Message dropped from local instance view only."
                    })

        elif t == "leave_room":
            await self.leave_current_room(writer)
            await self.emit_to_writer(writer, {"type": "room_list", "rooms": list(self.rooms.keys())})

        elif t == "get_rooms":
            await self.emit_to_writer(writer, {"type": "room_list", "rooms": list(self.rooms.keys())})

        elif t == "get_members":
            info = self.clients.get(writer)
            if info and info["room"]:
                await self.broadcast_members(info["room"])

    async def switch_room(self, writer, target_room):
        await self.leave_current_room(writer)
        self.clients[writer]["room"] = target_room
        
        if target_room not in self.rooms:
            self.rooms[target_room] = []
        if target_room not in self.history:
            self.history[target_room] = []
            
        self.rooms[target_room].append(writer)
        owner_name = self.room_owners.get(target_room, "")

        # Sync operational data payload down to user socket connection
        await self.emit_to_writer(writer, {
            "type": "joined_room", 
            "room": target_room, 
            "owner": owner_name,
            "history": self.history[target_room]
        })
        
        await self.broadcast(target_room, {
            "type": "system", "text": f"@{self.clients[writer]['name']} established interface linkage."
        }, exclude_writer=writer)
        await self.broadcast_members(target_room)

    async def leave_current_room(self, writer):
        info = self.clients.get(writer)
        if not info or not info["room"]:
            return
        old_room = info["room"]
        info["room"] = None
        if old_room in self.rooms and writer in self.rooms[old_room]:
            self.rooms[old_room].remove(writer)
            if not self.rooms[old_room]:
                del self.rooms[old_room]
                if old_room in self.history:
                    del self.history[old_room]
                if old_room in self.room_owners:
                    del self.room_owners[old_room]
                await self.broadcast_rooms()
            else:
                await self.broadcast(old_room, {"type": "system", "text": f"@{info['name']} detached linkage sync."})
                await self.broadcast_members(old_room)

    async def disconnect_client(self, writer):
        await self.leave_current_room(writer)
        self.clients.pop(writer, None)
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

    async def start(self):
        server = await asyncio.start_server(self.client_handler, "0.0.0.0", self.port)
        asyncio.create_task(self.run_janitor_loop())
        print(f"[ENGINE] System operational. Tracking interface parameters on network port {self.port}")
        async with server:
            await server.serve_forever()

if __name__ == "__main__":
    try:
        asyncio.run(CoreEngine(port=5555).start())
    except KeyboardInterrupt:
        print("\n[SHUTDOWN] Terminating orchestration modules safely.")