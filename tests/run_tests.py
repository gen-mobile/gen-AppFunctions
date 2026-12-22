#!/usr/bin/env python3
"""Check the bridges without a device: unit tests, gen's provider checker,
and (with --kernel) gen's kernel accepting what the bridge lists.

A fake adb (tests/fake_adb.py) plays a device with one notes app, built
here as an APK that carries tests/fixtures/app_functions_v2.xml. The same
checks run against both bridges: the host one (bridge/, over adb) and the
one that runs inside an Android guest (guest/android/bridge/, Rust), built
for this machine and given `pm`, `cmd`, `am` and `dumpsys` that are the
fake adb's shell.

  tests/run_tests.py --gen ../gen             # needs a checkout of gen
  tests/run_tests.py --gen ../gen --kernel    # also boot gen in QEMU
"""

import argparse
import pty
import threading
import glob
import os
import json
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "bridge"))

import metadata  # noqa: E402
from android import AdbError, parse_execute_output  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  {'pass' if ok else 'FAIL'}  {name}" + ("" if ok else f": {detail}"))
    if not ok:
        FAILURES.append(name)


def build_apk(path):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as apk:
        apk.writestr("AndroidManifest.xml", b"binary manifest, unused by the bridge")
        apk.write(os.path.join(HERE, "fixtures", "app_functions_v2.xml"), metadata.ASSET)


def unit_tests(gen):
    print("unit")
    rv = "androidAppfunctionsReturnValue"
    doc = metadata.from_xml(open(os.path.join(HERE, "fixtures", "app_functions_v2.xml"), "rb").read())
    note = next(f for f in doc["appfunction"] if f["id"].endswith("#createNote"))["response"]["valueType"]
    components = doc["AppFunctionComponentMetadataDocument"]
    # As a device printed it for sample/notes.
    out = '{\n  "androidAppfunctionsReturnValue": [\n    {\n      "id": [\n        1\n      ],\n' \
          '      "title": [\n        "牛乳を買う"\n      ]\n    }\n  ]\n}\n'
    check("parse a result document", parse_execute_output(out, note, components) == {rv: {"id": 1, "title": "牛乳を買う"}})
    check("parse a result of nothing", parse_execute_output("{}\n") == {rv: None})
    arr = {"type": "10", "itemType": {"type": "11", "dataTypeReference": "com.example.notes.Note"}}
    two = '{"androidAppfunctionsReturnValue": [{"id": [1], "title": ["a"]}, {"id": [2], "title": ["b"]}]}'
    check("an array of objects stays an array", parse_execute_output(two, arr, components)
          == {rv: [{"id": 1, "title": "a"}, {"id": 2, "title": "b"}]})
    one = '{"androidAppfunctionsReturnValue": [{"id": [1], "title": ["a"]}]}'
    check("an array of one stays an array", parse_execute_output(one, arr, components) == {rv: [{"id": 1, "title": "a"}]})
    check("with no metadata, one element is its value", parse_execute_output('{"androidAppfunctionsReturnValue": [3]}') == {rv: 3})
    err = parse_execute_output("Error executing app function: android.app.appfunctions.AppFunctionException: "
                               "no note 9 (code 1500). See logcat for more details. \n")
    check("parse an AppFunctionException", err == {"errorCode": 1500, "errorMessage": "no note 9"}, err)
    try:
        parse_execute_output("Timed out")
        check("refuse output with no result", False, "accepted")
    except AdbError:
        check("refuse output with no result", True)

    # The conversion must be gen's own: compare on every golden file gen
    # vendors from the androidx AppFunctions compiler.
    sys.path.insert(0, os.path.join(gen, "tools"))
    import conformance  # gen's harness
    files = sorted(glob.glob(os.path.join(gen, "conformance", "upstream", "androidx-appfunctions", "*.xml")))
    same = [f for f in files if metadata.from_xml(open(f, "rb").read())
            == conformance.xml_to_json(ET.parse(f).getroot())]
    check(f"XML to JSON matches gen's on {len(files)} androidx golden files", files and len(same) == len(files),
          f"{len(files) - len(same)} differ")


def wait_for(path, seconds=10):
    end = time.time() + seconds
    while not os.path.exists(path):
        if time.time() > end:
            raise TimeoutError(path)
        time.sleep(0.05)


def start_bridge(tmp, apk):
    sock = os.path.join(tmp, "provider.sock")
    env = dict(os.environ, FAKE_ADB_APK=apk, FAKE_ADB_STATE=os.path.join(tmp, "state.json"))
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "bridge", "gen_provider_bridge.py"),
                             "--socket", sock, "--package", "com.example.notes", "--package", "com.example.absent",
                             "--adb", os.path.join(HERE, "fake_adb.py")], env=env)
    wait_for(sock)
    return proc, sock


GUEST_BRIDGE = os.path.join(ROOT, "guest", "android", "bridge")


def build_guest_bridge():
    """The in-guest bridge, built for this machine."""
    subprocess.run(["cargo", "build", "--quiet", "--release", "--target", "x86_64-unknown-linux-gnu"],
                   cwd=GUEST_BRIDGE, check=True)
    return os.path.join(GUEST_BRIDGE, "target", "x86_64-unknown-linux-gnu", "release", "gen-android-bridge")


def guest_bridge_metadata(gen, binary):
    print("in-guest bridge: metadata")
    files = sorted(glob.glob(os.path.join(gen, "conformance", "upstream", "androidx-appfunctions", "*.xml")))
    files.append(os.path.join(HERE, "fixtures", "app_functions_v2.xml"))
    differ = []
    for f in files:
        done = subprocess.run([binary, "--xml-to-json", f], capture_output=True, text=True)
        if done.returncode != 0 or json.loads(done.stdout) != metadata.from_xml(open(f, "rb").read()):
            differ.append(os.path.basename(f))
    check(f"XML to JSON matches the host bridge's on {len(files)} files", not differ, differ)


def start_guest_bridge(tmp, apk, binary):
    """The in-guest bridge on a pseudo-terminal (as /dev/hvc0 is one in the
    guest), reached through a Unix socket like the host bridge."""
    bin_dir = os.path.join(tmp, "bin")
    os.mkdir(bin_dir)
    for tool in ("pm", "cmd", "am", "dumpsys"):
        with open(os.path.join(bin_dir, tool), "w") as f:
            f.write(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(os.path.join(HERE, 'fake_adb.py'))}"
                    f' shell "$({shlex.quote(sys.executable)} -c \'import shlex, sys; print(shlex.join(sys.argv[1:]))\''
                    f' {tool} "$@")"\n')
        os.chmod(os.path.join(bin_dir, tool), 0o755)
    other = os.path.join(tmp, "settings.apk")
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("AndroidManifest.xml", b"an app with no AppFunctions")
    env = dict(os.environ, FAKE_ADB_APK=apk, FAKE_ADB_OTHER_APK=other,
               FAKE_ADB_STATE=os.path.join(tmp, "guest-state.json"),
               PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""))
    master, slave = pty.openpty()
    proc = subprocess.Popen([binary, os.ttyname(slave)], env=env)
    sock = os.path.join(tmp, "guest.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock)
    srv.listen(4)

    current = []  # the connection gen's side is on now

    def from_bridge():
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                return
            for conn in current[-1:]:
                try:
                    conn.sendall(data)
                except OSError:
                    pass

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            current.append(conn)
            try:
                while data := conn.recv(4096):
                    os.write(master, data)
            except OSError:
                pass
            conn.close()

    threading.Thread(target=from_bridge, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return proc, sock


def provider_check(gen, sock):
    print("gen's provider checker")
    done = subprocess.run([sys.executable, os.path.join(gen, "tools", "provider_check.py"), "--socket", sock],
                          capture_output=True, text=True)
    print(done.stdout, end="")
    check("tools/provider_check.py passes", done.returncode == 0, done.stderr[-300:])


def calls(sock):
    print("calls through the bridge")
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    from provider_link import Link  # noqa: E402
    link = Link(sock)
    listed = link.request({"type": "list"})
    names = [p["packageName"] for p in listed.get("packages", [])]
    check("only installed apps with AppFunctions are listed", names == ["com.example.notes"], names)

    def call(function, params):
        return link.request({"type": "execute", "request": {
            "targetPackageName": "com.example.notes",
            "functionIdentifier": f"com.example.notes.NoteFunctions#{function}", "parameters": params}})["response"]

    made = call("createNote", {"title": "牛乳を買う"})
    check("createNote returns the note", made.get("androidAppfunctionsReturnValue", {}).get("title") == "牛乳を買う", made)
    note = made.get("androidAppfunctionsReturnValue", {}).get("id")
    check("deleteNote of it returns nothing", call("deleteNote", {"id": note}) == {"androidAppfunctionsReturnValue": None})
    check("deleteNote again is ERROR_RESOURCE_NOT_FOUND", call("deleteNote", {"id": note}).get("errorCode") == 1500)
    hidden = link.request({"type": "execute", "request": {
        "targetPackageName": "com.android.settings", "functionIdentifier": "x#y", "parameters": {}}})["response"]
    check("an app not offered is unreachable", hidden.get("errorCode") == 1003, hidden)
    link.close()


def notifications(sock):
    print("notifications through the bridge")
    from provider_link import Link  # noqa: E402
    link = Link(sock)
    first = link.request({"type": "notifications"})
    check("the first answer is only a cursor", first.get("notifications") == [], first)
    link.request({"type": "execute", "request": {
        "targetPackageName": "com.example.notes",
        "functionIdentifier": "com.example.notes.NoteFunctions#createNote", "parameters": {"title": "卵を買う"}}})
    later = link.request({"type": "notifications", "since": first.get("cursor")})
    news = [(n["app"], n["title"], n["text"]) for n in later.get("notifications", [])]
    check("only what was posted since is forwarded", news == [("com.example.notes", "Note saved", "卵を買う")], later)
    link.close()


def kernel(gen, sock):
    print("gen's kernel")
    # From gen's root, as gen's own docs do: kernel/.cargo/config.toml picks
    # the target.
    subprocess.run(["cargo", "build", "--manifest-path", "kernel/Cargo.toml"], cwd=gen, check=True)
    done = subprocess.run([sys.executable, os.path.join(gen, "tools", "qemu.py"), "--model", "fake",
                           "--provider", sock, "--seconds", "4"],
                          cwd=gen, capture_output=True, text=True, timeout=120)
    line = next((l for l in done.stdout.splitlines() if "gen: provider" in l), "")
    check("gen registers the app's AppFunctions", "provider android-adb: 2 AppFunctions from 1 packages" in line,
          line or done.stdout[-500:])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gen", required=True, help="a checkout of github.com/gen-mobile/gen")
    ap.add_argument("--kernel", action="store_true", help="also boot gen's kernel (needs Rust and QEMU)")
    args = ap.parse_args()
    gen = os.path.abspath(args.gen)

    unit_tests(gen)
    with tempfile.TemporaryDirectory() as tmp:
        apk = os.path.join(tmp, "notes.apk")
        build_apk(apk)
        proc, sock = start_bridge(tmp, apk)
        try:
            provider_check(gen, sock)
            calls(sock)
            if args.kernel:
                kernel(gen, sock)
        finally:
            proc.terminate()

        print("in-guest bridge")
        binary = build_guest_bridge()
        guest_bridge_metadata(gen, binary)
        proc, sock = start_guest_bridge(tmp, apk, binary)
        try:
            provider_check(gen, sock)
            calls(sock)
            notifications(sock)
        finally:
            proc.terminate()
    print(f"run_tests: {len(FAILURES)} failed" if FAILURES else "run_tests: all pass")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
