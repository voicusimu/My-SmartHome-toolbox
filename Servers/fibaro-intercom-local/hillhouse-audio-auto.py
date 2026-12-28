#!/usr/bin/env python3
"""Hillhouse PCM adapter, v0.2: localhost TCP <-> ALSA loopback.

On-demand SIP calls to the existing intercom via localhost Baresip control.
Calls stop after the last audio client disconnects or 120s. No audio is saved.
"""
import asyncio
import collections
import contextlib
import json
import os
import signal
import uuid

HOST = "127.0.0.1"
MIC_PORT, TALK_PORT = 8561, 8562
RATE, FRAME = 8000, 320  # signed little-endian 16-bit mono, 20 ms
INTERVAL = FRAME / (RATE * 2)
SILENCE = bytes(FRAME)
MAX_RETURN = FRAME * 10
SIP_CONTROL_PORT = 4447
INTERCOM_IP = os.environ["INTERCOM_IP"]
PI_IP = os.environ["PI_IP"]
INTERCOM_SIP_ID = os.environ["INTERCOM_SIP_ID"]
SIP_TARGET = f"sip:{INTERCOM_SIP_ID}@{INTERCOM_IP}:35060"
DIRECT_AOR = f"sip:hillhouse@{PI_IP}:5079"
REGISTERED_AOR = "sip:fibaro@sip.cloud.fibaro.com"
GATE_PEER = f"sip:{INTERCOM_SIP_ID}@sip.cloud.fibaro.com"
HANGUP_DELAY = 2.0
MAX_CALL_SECONDS = 120.0
BUSY_RETRY_DELAY = 5.0
BUSY_MAX_RETRIES = 6

CAPTURE = ["arecord", "-q", "-D", "hw:Loopback,1,1", "-t", "raw",
           "-f", "S16_LE", "-r", str(RATE), "-c", "1",
           "--period-size=160", "--buffer-size=640"]
PLAYBACK = ["aplay", "-q", "-D", "hw:Loopback,0,0", "-t", "raw",
            "-f", "S16_LE", "-r", str(RATE), "-c", "1",
            "--period-size=160", "--buffer-size=640"]



def netstring(message):
    payload = json.dumps(message, separators=(",", ":")).encode()
    return str(len(payload)).encode() + b":" + payload + b","


async def read_netstring(reader):
    header = await reader.readuntil(b":")
    if len(header) > 8 or not header[:-1].isdigit():
        raise ValueError("Invalid Baresip netstring header")
    size = int(header[:-1])
    if size > 1024 * 1024:
        raise ValueError("Oversized Baresip response")
    payload = await reader.readexactly(size)
    if await reader.readexactly(1) != b",":
        raise ValueError("Invalid Baresip netstring terminator")
    return json.loads(payload)


class SIPControl:
    def __init__(self, event_callback):
        self.event_callback = event_callback
        self.writer = None
        self.reader_task = None
        self.pending = {}

    def connected(self):
        return bool(self.writer and not self.writer.is_closing()
                    and self.reader_task and not self.reader_task.done())

    async def connect(self):
        if self.connected():
            return
        await self.close()
        reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(HOST, SIP_CONTROL_PORT), 3)
        self.reader_task = asyncio.create_task(self.read_messages(reader, self.writer))
        print("Baresip control connected (localhost)", flush=True)

    async def read_messages(self, reader, writer):
        try:
            while True:
                result = await read_netstring(reader)
                if result.get("response"):
                    fut = self.pending.get(result.get("token"))
                    if fut is not None and not fut.done():
                        fut.set_result(result)
                elif result.get("event"):
                    self.event_callback(result)
        except (ConnectionError, asyncio.IncompleteReadError, ValueError,
                asyncio.LimitOverrunError) as exc:
            print("Baresip control disconnected:", type(exc).__name__, flush=True)
        finally:
            writer.close()
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("Baresip control disconnected"))

    async def command(self, name, params=None):
        await self.connect()
        token = uuid.uuid4().hex
        message = {"command": name, "token": token}
        if params is not None:
            message["params"] = params
        fut = asyncio.get_running_loop().create_future()
        self.pending[token] = fut
        try:
            self.writer.write(netstring(message))
            await asyncio.wait_for(self.writer.drain(), 3)
            return await asyncio.wait_for(fut, 4)
        finally:
            self.pending.pop(token, None)
            if not fut.done():
                fut.cancel()

    async def close(self):
        if self.reader_task is not None:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)
            self.reader_task = None
        if self.writer is not None:
            self.writer.close()
            with contextlib.suppress(ConnectionError):
                await self.writer.wait_closed()
            self.writer = None


class Bridge:
    def __init__(self):
        self.mic = collections.deque(maxlen=6)
        self.talk = bytearray()
        self.listeners = set()
        self.talker = None
        self.talk_generation = 0
        self.sip = SIPControl(self.sip_event)
        self.owns_call = False
        self.stop_requested = False
        self.call_started = 0.0
        self.call_established = False
        self.retry_at = None
        self.busy_retries = 0
        self.pending_incoming = None
        self.latest_mic = None
        self.mic_generation = 0
        self.pending_mic_generation = 0
        self.session_mic = None
        self.return_seen = False
        self.active_aor = None
        self.active_id = None

    def sip_event(self, message):
        event = message.get("type")
        account = message.get("accountaor")
        call_id = message.get("id")
        peer = str(message.get("peeruri", "")).split(";")[0]
        if event == "CALL_INCOMING":
            if account == REGISTERED_AOR and peer == GATE_PEER and call_id:
                self.pending_incoming = call_id
                self.pending_mic_generation = self.mic_generation
                print("Intercom incoming call pending; waiting for HomeKit", flush=True)
            return
        if event == "CALL_CLOSED" and self.pending_incoming == call_id and call_id:
            self.pending_incoming = None
        if not self.owns_call or account != self.active_aor:
            return
        if self.active_id is not None and call_id != self.active_id:
            return
        if not call_id:
            return
        if event in ("CALL_RINGING", "CALL_PROGRESS", "CALL_ESTABLISHED", "CALL_CLOSED"):
            self.active_id = call_id
        if event == "CALL_ESTABLISHED":
            self.call_established = True
            self.retry_at = None
            if self.pending_incoming == call_id:
                self.pending_incoming = None
            print("SIP call established", flush=True)
        elif event == "CALL_CLOSED":
            reason = str(message.get("param", ""))
            print("SIP call closed:", reason, flush=True)
            self.retry_at = None
            if (not self.stop_requested and not self.call_established
                    and self.viewing()
                    and (reason.startswith("486") or "busy here" in reason.lower())
                    and self.busy_retries < BUSY_MAX_RETRIES):
                self.retry_at = asyncio.get_running_loop().time() + BUSY_RETRY_DELAY
                print("SIP busy; retry while camera remains open", flush=True)
            if self.retry_at is None:
                self.session_mic = None
            self.owns_call = False
            self.stop_requested = False
            self.active_aor = None
            self.active_id = None

    def incoming_view(self):
        return bool(self.pending_incoming and
                    self.mic_generation > self.pending_mic_generation and
                    self.latest_mic in self.listeners)

    def viewing(self):
        return self.talker is not None or (
            not self.return_seen and self.session_mic in self.listeners)

    async def start_sip(self):
        # Select the registered UA if the caller is still waiting, otherwise
        # use the existing direct UA. A second check covers events received
        # while waiting for the user-agent selection response.
        incoming = self.pending_incoming
        aor = REGISTERED_AOR if incoming else DIRECT_AOR
        try:
            reply = await self.sip.command("uafind", aor)
            if not reply.get("ok"):
                print("SIP user-agent selection failed", flush=True)
                return
            if not self.viewing():
                return
            if incoming != self.pending_incoming:
                incoming = self.pending_incoming
                aor = REGISTERED_AOR if incoming else DIRECT_AOR
                reply = await self.sip.command("uafind", aor)
                if (not reply.get("ok") or not self.viewing()
                        or incoming != self.pending_incoming):
                    return
            self.owns_call = True
            self.stop_requested = False
            self.call_started = asyncio.get_running_loop().time()
            self.call_established = False
            self.active_aor = aor
            self.active_id = incoming
            if incoming:
                # The event now belongs to this claimed call, not the queue.
                self.pending_incoming = None
                reply = await self.sip.command("accept")
                action = "accept"
            else:
                reply = await self.sip.command("dial", SIP_TARGET)
                action = "dial"
            if not reply.get("ok"):
                self.owns_call = False
                self.active_aor = None
                self.active_id = None
                print("SIP " + action + " rejected", flush=True)
            else:
                print("SIP " + action + " requested by live camera", flush=True)
        except (OSError, asyncio.TimeoutError) as exc:
            if self.owns_call:
                self.stop_requested = True
            print("SIP control operation uncertain:", type(exc).__name__, flush=True)

    async def stop_sip(self):
        if not self.owns_call:
            return
        try:
            selected = await self.sip.command("uafind", self.active_aor)
            if not selected.get("ok") or not self.owns_call:
                return
            await self.sip.command("hangup")
            if not self.owns_call:
                print("SIP hangup confirmed", flush=True)
                return
            calls = await self.sip.command("listcalls")
            if calls.get("ok") and "active calls (0)" in calls.get("data", "").lower():
                self.owns_call = False
                self.stop_requested = False
                self.active_aor = None
                self.active_id = None
                return
            print("Hangup not confirmed; will retry", flush=True)
        except (OSError, asyncio.TimeoutError) as exc:
            print("Hangup temporarily unavailable:", type(exc).__name__, flush=True)

    async def call_manager(self):
        loop = asyncio.get_running_loop()
        used_generation = 0
        used_mic_generation = 0
        idle_since = None
        try:
            while True:
                # Subscribe to incoming SIP events before any HomeKit viewer
                # connects. If control is lost during a call, the supervisor
                # restarts both processes rather than risk an orphaned call.
                if not self.sip.connected():
                    if self.owns_call or self.pending_incoming:
                        raise RuntimeError("Lost SIP control during a call")
                    try:
                        await self.sip.connect()
                    except (OSError, asyncio.TimeoutError):
                        await asyncio.sleep(1)
                        continue
                now = loop.time()
                new_mic = (self.mic_generation != used_mic_generation
                           and self.latest_mic in self.listeners)
                new_return = (self.talk_generation != used_generation
                              and self.talker is not None)
                if new_mic:
                    used_mic_generation = self.mic_generation
                    if not self.owns_call or not self.viewing():
                        self.return_seen = self.talker is not None
                    self.session_mic = self.latest_mic
                if new_return:
                    used_generation = self.talk_generation
                    self.return_seen = True
                active = self.viewing()
                if active:
                    idle_since = None
                    if not self.owns_call:
                        if new_mic or new_return or self.pending_incoming:
                            self.busy_retries = 0
                            self.retry_at = None
                            await self.start_sip()
                        elif self.retry_at is not None and now >= self.retry_at:
                            self.retry_at = None
                            self.busy_retries += 1
                            print(f"SIP busy retry {self.busy_retries}/{BUSY_MAX_RETRIES}", flush=True)
                            await self.start_sip()
                else:
                    self.retry_at = None
                    self.session_mic = None
                    if idle_since is None:
                        idle_since = now
                    if now - idle_since >= HANGUP_DELAY and self.owns_call:
                        self.stop_requested = True
                if self.owns_call and now - self.call_started >= MAX_CALL_SECONDS:
                    if not self.stop_requested:
                        print("SIP call reached two-minute safety limit", flush=True)
                    self.stop_requested = True
                if self.owns_call and self.stop_requested:
                    await self.stop_sip()
                    await asyncio.sleep(0.5)
                await asyncio.sleep(0.2)
        finally:
            if self.owns_call:
                await self.stop_sip()
                if self.owns_call:
                    print("WARNING: hangup not confirmed; supervisor will stop Baresip", flush=True)
            await self.sip.close()

    async def microphone_client(self, reader, writer):
        self.listeners.add(writer)
        self.latest_mic = writer
        self.mic_generation += 1
        print("HomeKit microphone stream connected", flush=True)
        try:
            while await reader.read(1024):
                pass
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.listeners.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
            print("HomeKit microphone stream disconnected", flush=True)

    async def talk_client(self, reader, writer):
        if self.talker is not None:
            self.talker.close()
        self.talker = writer
        if self.owns_call:
            self.return_seen = True
        self.talk_generation += 1
        self.talk.clear()
        print("HomeKit return audio connected", flush=True)
        try:
            while self.talker is writer:
                data = await reader.read(4096)
                if not data:
                    break
                self.talk.extend(data)
                excess = len(self.talk) - MAX_RETURN
                if excess > 0:
                    # Discard oldest complete samples, keep the newest audio.
                    del self.talk[:excess + (excess % 2)]
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if self.talker is writer:
                self.talker = None
                self.talk.clear()
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
            print("HomeKit return audio disconnected", flush=True)

    @staticmethod
    async def close_process(proc):
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def read_alsa(self):
        while True:
            proc = await asyncio.create_subprocess_exec(
                *CAPTURE, stdout=asyncio.subprocess.PIPE)
            try:
                print("ALSA capture started", flush=True)
                while True:
                    self.mic.append(await proc.stdout.readexactly(FRAME))
            except asyncio.IncompleteReadError:
                print("ALSA capture ended; retrying", flush=True)
            finally:
                await self.close_process(proc)
                self.mic.clear()
            await asyncio.sleep(1)

    async def send_microphone(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while True:
            # When the SIP call is closed, always supply silence so the
            # HomeKit video encoder never waits for a new audio connection.
            frame = self.mic.popleft() if self.mic else SILENCE
            for writer in tuple(self.listeners):
                if writer.is_closing() or writer.transport.get_write_buffer_size() > 32000:
                    self.listeners.discard(writer)
                    writer.close()
                    continue
                try:
                    writer.write(frame)
                except (ConnectionError, OSError):
                    self.listeners.discard(writer)
                    writer.close()
            deadline += INTERVAL
            now = loop.time()
            if deadline < now - 0.1:
                deadline = now
            await asyncio.sleep(max(0, deadline - now))

    def take_return_frame(self):
        if len(self.talk) >= FRAME:
            frame = bytes(self.talk[:FRAME])
            del self.talk[:FRAME]
            return frame
        return SILENCE

    async def write_alsa(self):
        loop = asyncio.get_running_loop()
        while True:
            proc = await asyncio.create_subprocess_exec(
                *PLAYBACK, stdin=asyncio.subprocess.PIPE)
            try:
                print("ALSA playback started", flush=True)
                deadline = loop.time()
                while True:
                    proc.stdin.write(self.take_return_frame())
                    await proc.stdin.drain()
                    deadline += INTERVAL
                    now = loop.time()
                    if deadline < now - 0.1:
                        deadline = now
                    await asyncio.sleep(max(0, deadline - now))
            except (BrokenPipeError, ConnectionResetError):
                print("ALSA playback ended; retrying", flush=True)
            finally:
                await self.close_process(proc)
                self.talk.clear()
            await asyncio.sleep(1)

    async def run(self):
        mic_server = await asyncio.start_server(
            self.microphone_client, HOST, MIC_PORT)
        try:
            talk_server = await asyncio.start_server(
                self.talk_client, HOST, TALK_PORT)
        except Exception:
            mic_server.close()
            await mic_server.wait_closed()
            raise
        print(f"PCM bridge ready: {HOST}:{MIC_PORT} (from gate), "
              f"{HOST}:{TALK_PORT} (to gate)", flush=True)
        print("SIP call control: local incoming priority; direct preview fallback. PCM is not recorded.", flush=True)
        tasks = [asyncio.create_task(task()) for task in
                 (self.read_alsa, self.write_alsa, self.send_microphone, self.call_manager)]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        stopper = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait([*tasks, stopper],
                                         return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not stopper:
                    task.result()
        finally:
            for server in (mic_server, talk_server):
                server.close()
                await server.wait_closed()
            for writer in self.listeners.copy():
                writer.close()
            if self.talker is not None:
                self.talker.close()
            for task in (*tasks, stopper):
                task.cancel()
            await asyncio.gather(*tasks, stopper, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(Bridge().run())
