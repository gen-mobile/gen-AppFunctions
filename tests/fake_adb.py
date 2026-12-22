#!/usr/bin/env python3
"""A stand-in for adb and one device with a notes app installed.

It answers the few commands the bridges use, with the output formats of
`pm path`, `pm list packages -f` and of `cmd app_function execute-app-function` as a real device
prints them (checked on an emulator, Android CANARY build ZP11.251121.011,
against sample/notes): the result GenericDocument as JSON, every property
an array; "{}" for nothing; on failure "Error executing app function:
android.app.appfunctions.AppFunctionException: MESSAGE (code N). See logcat
for more details." and adb exiting with 255. `dumpsys notification` lists
one notification that was there from the start and one for each note, as
NotificationRecord.dump in AOSP prints them. The app's state is kept in $FAKE_ADB_STATE between calls, and the
APK it serves is $FAKE_ADB_APK.
"""

import json
import os
import shlex
import shutil
import sys

PACKAGE = "com.example.notes"
CREATE = "com.example.notes.NoteFunctions#createNote"
DELETE = "com.example.notes.NoteFunctions#deleteNote"


def fail(message, code=1):
    print(message, file=sys.stderr)
    sys.exit(code)


def load():
    try:
        with open(os.environ["FAKE_ADB_STATE"]) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"notes": [], "next": 1}


def save(state):
    with open(os.environ["FAKE_ADB_STATE"], "w") as f:
        json.dump(state, f)


def error(code, text):
    print(f"Error executing app function: android.app.appfunctions.AppFunctionException: {text} (code {code})."
          " See logcat for more details. ")
    sys.exit(255)


def result(note):
    doc = {"androidAppfunctionsReturnValue": [{k: [v] for k, v in note.items()}]}
    print(json.dumps(doc, indent=2, ensure_ascii=False))


def execute(opts):
    package, function = opts.get("--package"), opts.get("--function")
    if package != PACKAGE or function not in (CREATE, DELETE):
        return error(1003, "IllegalArgumentException: App function not found.")
    try:
        params = json.loads(opts.get("--parameters", ""))
    except json.JSONDecodeError:
        print(f"Exception: org.json.JSONException: Value {opts.get('--parameters')} cannot be converted to JSONObject")
        sys.exit(255)
    state = load()
    if function == CREATE:
        if not isinstance(params.get("title"), str):
            return error(1001, "Parameter title should be the type of AppFunctionStringTypeMetadata(isNullable=false, description=)")
        note = {"id": state["next"], "title": params["title"]}
        state["next"] += 1
        state["notes"].append(note)
        save(state)
        return result(note)
    if not isinstance(params.get("id"), int):
        return error(1001, "id is required")
    left = [n for n in state["notes"] if n["id"] != params["id"]]
    if len(left) == len(state["notes"]):
        return error(1500, f"no note {params['id']}")
    state["notes"] = left
    save(state)
    print("{}")


def notification(ident, title, text):
    key = f"0|{PACKAGE}|{ident}|null|10120"
    return f"""\
    NotificationRecord(0x0d00{ident:04x}: pkg={PACKAGE} user=UserHandle{{0}} id={ident} tag=null importance=3 key={key}: Notification(channel=notes flags=0x10))
      flags=AUTO_CANCEL
      notification=
            extras={{
                android.title=String ({title})
                android.text=String ({text})
            }}
      publicNotification=null"""


def dump_notifications():
    print("Current Notification Manager state:\n  Notification List:")
    print(notification(0, "Welcome", "Write your first note"))
    for note in load()["notes"]:
        print(notification(note["id"], "Note saved", note["title"]))
    print()


def main():
    args = sys.argv[1:]
    if args[:1] == ["-s"]:
        args = args[2:]
    if args[:1] == ["pull"]:
        if not args[1].startswith("/data/app/") or not args[1].endswith("base.apk"):
            fail(f"adb: error: remote object '{args[1]}' does not exist")
        shutil.copy(os.environ["FAKE_ADB_APK"], args[2])
        return print(f"{args[1]}: 1 file pulled.")
    if args[:1] != ["shell"] or len(args) != 2:
        fail(f"fake adb: unsupported {args}")
    words = shlex.split(args[1])  # what the device's shell would see
    if words[:4] == ["pm", "list", "packages", "-f"]:
        # Paths on this machine: the in-guest bridge opens them itself.
        # $FAKE_ADB_OTHER_APK is an app with no AppFunctions.
        if os.environ.get("FAKE_ADB_OTHER_APK"):
            print(f"package:{os.environ['FAKE_ADB_OTHER_APK']}=com.android.settings")
        return print(f"package:{os.environ['FAKE_ADB_APK']}={PACKAGE}")
    if words[:2] == ["pm", "path"]:
        if words[2] == PACKAGE:
            return print(f"package:/data/app/~~x/{PACKAGE}-1/base.apk")
        return fail("", 1)
    if words == ["am", "get-current-user"]:
        return print(0)
    if words == ["dumpsys", "notification", "--noredact"]:
        return dump_notifications()
    if words[:3] == ["cmd", "app_function", "execute-app-function"]:
        opts = dict(zip(words[3::2], words[4::2]))
        return execute(opts)
    fail(f"fake adb: unsupported shell command {words}")


if __name__ == "__main__":
    main()
