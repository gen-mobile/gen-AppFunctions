# gen-AppFunctions

An optional **external provider** for [gen](https://github.com/chigichan24/gen):
it lets gen call the real [Android AppFunctions](https://developer.android.com/ai/appfunctions)
of existing apps, which run in an isolated Android guest, outside gen.

gen itself stays minimal and works without this repository. gen defines the
provider protocol, `gen-provider/1`, and checks its own side of it; see
[docs/providers.md](https://github.com/chigichan24/gen/blob/main/docs/providers.md)
in gen. This repository holds the Android side.

## What is here

| Path | What it is |
| --- | --- |
| `bridge/gen_provider_bridge.py` | The provider. It speaks `gen-provider/1` on a Unix socket and answers from an Android device or emulator through adb |
| `bridge/android.py` | How the bridge reaches the device: metadata from each APK's `app_functions_v2.xml` asset, calls through `cmd app_function execute-app-function` |
| `bridge/metadata.py` | AppFunctions XML to the JSON form gen reads (the same conversion as gen's) |
| `tests/` | Checks that need no device: a fake adb with one notes app, gen's own provider checker, and gen's kernel booting against the bridge |
| `guest/` | The guest that runs under gen's own hypervisor (gen's `docs/hypervisor.md`): `build.sh` makes a guest bundle from a minimal Linux kernel (`linux/minimal.config`), a busybox initramfs (`initramfs/init`) and `provider/` (Rust), which answers `gen-provider/1` on the guest's virtio console; `bundle.py` packs it |
| `guest/android/` | The Android (Cuttlefish) guest: `cf_bundle.py` and `cf_disk.py` make what gen boots; `bridge/` (Rust) is the bridge that runs inside Android and answers `gen-provider/1` on its virtio console with the AppFunctions of the apps installed there, and forwards their notifications (`dumpsys notification`) for gen's anticipation |
| `tests/guest_boot.py` | Boots a guest bundle under gen (QEMU at EL2), checks the guest booted and its provider attached, then runs gen's `providers` suite with the guest as the provider |
| `sample/notes/` | A small app with two AppFunctions (createNote, deleteNote), to check the bridge on a real device |

This is stage 1 of the plan in gen's `docs/providers.md`: the bridge runs on
the host and the guest is an Android emulator. Later stages move the bridge
into the guest, then run the guest under gen's own hypervisor. The protocol
stays the same.

## Running it

Needs Python 3 and `adb`, and a device or emulator whose platform has the
`app_function` shell service (`adb shell cmd app_function help` must not say
"Can't find service"). Only the packages you name are offered to gen.

```sh
bridge/gen_provider_bridge.py --socket /tmp/provider.sock --package com.example.notes

# in a checkout of gen
tools/provider_check.py --socket /tmp/provider.sock   # check the bridge
tools/qemu.py --model fake --provider /tmp/provider.sock --interactive
```

## The guest under gen

Stage 3 runs the guest under gen's EL2 hypervisor instead of a separate
emulator. Today the guest is a minimal Linux whose provider plays the same
notes app as gen's stub (milestones 2 and 3 in gen's `docs/hypervisor.md`);
the Android guest with the real bridge inside comes next.

```sh
guest/build.sh                                         # Ubuntu 24.04, ~3 min
tests/guest_boot.py --gen ../gen --bundle guest/out/guest.bundle
```

## Android under gen

`guest/android/` turns an AOSP Cuttlefish build (target
`aosp_cf_arm64_only_phone-userdebug`, the `-img-*.zip` from
ci.android.com, unpacked) into what gen's hypervisor boots:

```sh
(cd guest/android/bridge && cargo build --release)   # needs gcc-aarch64-linux-gnu
guest/android/cf_bundle.py IMG_DIR cf.bundle   # kernel, ramdisks, bootconfig
guest/android/cf_disk.py IMG_DIR cf.disk \
    --bridge guest/android/bridge/target/aarch64-unknown-linux-gnu/release/gen-android-bridge \
    [--apk sample/notes/app/build/outputs/apk/debug/app-debug.apk]
# in gen (release build: Android takes about 35 minutes to boot on QEMU)
tools/qemu.py --kernel kernel/target/aarch64-unknown-none/release/gen-kernel \
    --guest cf.bundle --guest-gib 2 --guest-disk cf.disk --gic 3 --seconds 3000
```

The bundle does what Cuttlefish's bootloader does; the bootconfig points
Android at gen's PCI host bridge for its disk, picks HALs that need no
Cuttlefish host services, and sets up graphics as Cuttlefish's
`guest_swiftshader` mode does (gen gives the guest a 2D virtio GPU).
`--bridge` puts the bridge on the disk (a `gen` partition, and an init
script in a rebuilt `odm`; dm-verity is switched off, needs erofs-utils);
Android's init starts it once the system has booted, after installing
and compiling the apps given with `--apk`. Android boots to completion,
gen attaches to the bridge, and with `sample/notes` given as `--apk` gen
calls its `createNote` in the guest (the AOSP image itself ships no app
with AppFunctions metadata). See gen's docs/hypervisor.md (M4) for what
it took.

The bridge in the guest behaves like the host one: it offers every
installed app that ships an `app_functions_v2.xml` asset (or only those
named with `--package`) and calls them with `cmd app_function
execute-app-function`. `tests/run_tests.py` runs the same checks against
both bridges.

## Checking it

```sh
tests/run_tests.py --gen ../gen            # unit tests and gen's provider checker, both bridges
tests/run_tests.py --gen ../gen --kernel   # also boot gen's kernel (Rust, QEMU)
```

CI runs both on every push (`.github/workflows/check.yml`).

## Checked on a device

The bridge has been run against an emulator (Android CANARY image, build
ZP11.251121.011, API 36.1) with `sample/notes` installed, and passes gen's
`tools/provider_check.py` there. gen's kernel in QEMU, linked to that bridge with
`tools/qemu.py --model manual --provider SOCKET`, listed both functions,
called `createNote` on the emulator and got the note back as its result. What the device does, and the fake adb now
copies:

- Metadata is the `assets/app_functions_v2.xml` asset, named by the
  `android.app.appfunctions.v2` property of androidx's
  `PlatformAppFunctionService`. `tests/fixtures/app_functions_v2.xml` is the
  file the androidx compiler (1.0.0-alpha09) wrote for `sample/notes`.
- `execute-app-function` prints the result GenericDocument as JSON, every
  property an array (`{"androidAppfunctionsReturnValue": [{"id": [1], ...}]}`),
  and `{}` for a function that returns nothing. The bridge unwraps it by the
  function's response type into the plain values gen expects.
- A failure prints `Error executing app function:
  android.app.appfunctions.AppFunctionException: MESSAGE (code N). See logcat
  for more details.` and adb exits with 255.

Not covered yet: apps whose AppFunctions are indexed without an
`app_functions_v2.xml` asset (system apps such as the permission controller
list functions in `list-app-functions` but ship no such asset); the bridge
leaves them out.

`sample/notes` is the app used for this, the same notes app the fake adb
plays. Build it with `./gradlew assembleDebug` (needs the Android SDK with
platform 37) and `adb install` it on an image that has the `app_function`
service.

## License

Apache License 2.0. See [LICENSE](LICENSE).
