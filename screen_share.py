#!/usr/bin/python3
"""Share the desktop through the portal and stream it as raw BGR frames on stdout.

Runs under the system Python (PyGObject) because the app's virtualenv does not have it.
The first run shows the portal's approval dialog; a restore token saved next to the
settings lets later runs skip it. Errors go to stderr and the exit code is non-zero.
"""

import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
REQUEST = "org.freedesktop.portal.Request"
TOKEN_FILE = Path.home() / ".config" / "phonecam" / "screen-restore-token"
WIDTH, HEIGHT, FPS = 3840, 2160, 15


def main() -> int:
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    loop = GLib.MainLoop()
    restore = TOKEN_FILE.read_text().strip() if TOKEN_FILE.exists() else ""
    state = {"session": None, "node": None, "error": None, "count": 0}

    def handle(token: str) -> str:
        state["count"] += 1
        return f"phonecam{state['count']}"

    def request(method: str, handle_args, options: dict, next_step) -> None:
        token = handle(method)
        options["handle_token"] = GLib.Variant("s", token)
        path = f"{PORTAL_PATH}/request/{sender}/{token}"

        def on_response(_conn, _sender, _path, _iface, _signal, params, _data):
            code, results = params.unpack()
            if code != 0:
                state["error"] = f"{method} was refused (code {code})"
                loop.quit()
                return
            next_step(results)

        bus.signal_subscribe(None, REQUEST, "Response", path, None,
                             Gio.DBusSignalFlags.NONE, on_response, None)
        bus.call_sync(PORTAL, PORTAL_PATH, SCREENCAST, method, handle_args(options),
                      None, Gio.DBusCallFlags.NONE, -1, None)

    def start(results) -> None:
        state["session"] = results.get("session_handle")
        session = state["session"]
        options = {
            "types": GLib.Variant("u", 1),  # whole monitor
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),  # cursor drawn into the frames
            "persist_mode": GLib.Variant("u", 2),  # remember approval until revoked
        }
        if restore:
            options["restore_token"] = GLib.Variant("s", restore)
        request("SelectSources", lambda o: GLib.Variant("(oa{sv})", (session, o)), options, select_done)

    def select_done(_results) -> None:
        session = state["session"]
        request("Start", lambda o: GLib.Variant("(osa{sv})", (session, "", o)), {}, started)

    def started(results) -> None:
        streams = results.get("streams", [])
        if streams:
            state["node"] = int(streams[0][0])
        token = results.get("restore_token")
        if token:
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(token)
        loop.quit()

    def create_session_done(results) -> None:
        state["session"] = results.get("session_handle")
        start(results)

    request("CreateSession", lambda o: GLib.Variant("(a{sv})", (o,)),
            {"session_handle_token": GLib.Variant("s", "phonecam_session")}, create_session_done)
    loop.run()

    if state["node"] is None:
        print(f"ERROR {state['error'] or 'no screen stream returned'}", file=sys.stderr)
        return 1
    reply, fds = bus.call_with_unix_fd_list_sync(
        PORTAL, PORTAL_PATH, SCREENCAST, "OpenPipeWireRemote",
        GLib.Variant("(oa{sv})", (state["session"], {})),
        None, Gio.DBusCallFlags.NONE, -1, None, None)
    fd = fds.get(reply.unpack()[0])
    # Stay alive as the parent: the portal ends the screen session when this D-Bus connection closes.
    # GStreamer writes raw BGR frames to this process's stdout.
    pipeline = subprocess.Popen([
        "gst-launch-1.0", "-q",
        "pipewiresrc", f"fd={fd}", f"path={state['node']}", "do-timestamp=true", "!",
        "videoconvert", "!", "videoscale", "add-borders=true", "!", "videorate", "!",
        f"video/x-raw,format=BGR,width={WIDTH},height={HEIGHT},framerate={FPS}/1", "!",
        "fdsink", "fd=1",
    ], pass_fds=(fd,))
    return pipeline.wait()


if __name__ == "__main__":
    sys.exit(main())
