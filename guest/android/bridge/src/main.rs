//! gen-provider/1 (gen's docs/providers.md) inside an Android guest: the
//! AppFunctions of the apps installed there, offered to gen over the
//! guest's virtio console.
//!
//!   gen-android-bridge [/dev/hvc0] [--package NAME ...]
//!   gen-android-bridge --xml-to-json app_functions_v2.xml
//!   gen-android-bridge --oemlock /dev/hvc10
//!
//! Without --package, every installed app that declares AppFunctions is
//! offered. Metadata is read from each APK when the bridge starts; each
//! call is one `cmd app_function execute-app-function`. The apps'
//! notifications are forwarded too, on gen's `notifications` request
//! (notifications.rs).

mod android;
mod apk;
mod metadata;
mod notifications;
mod oemlock;

use std::collections::HashMap;
use std::fs::OpenOptions;
use std::io::{BufRead, BufReader, Write};

use serde_json::{json, Value};

const PROTOCOL: &str = "gen-provider/1";
const INVALID_ARGUMENT: u32 = 1001;
const FUNCTION_NOT_FOUND: u32 = 1003;

struct Bridge {
    /// The apps to offer; empty: every app with AppFunctions.
    only: Vec<String>,
    /// package -> its metadata, as last listed.
    documents: HashMap<String, Value>,
    /// What `list` answers, once read.
    packages: Option<Vec<Value>>,
    /// The apps' notifications, as gen has been told about them.
    feed: notifications::Feed,
}

pub fn log(message: &str) {
    eprintln!("gen-android-bridge: {message}");
}

impl Bridge {
    fn answer(&mut self, request: &Value) -> Value {
        let kind = request["type"].as_str();
        let result = match kind {
            Some("hello") if request["protocol"] != PROTOCOL => Err(format!("this provider speaks {PROTOCOL} only")),
            Some("hello") => Ok(json!({"type": "hello", "protocol": PROTOCOL, "provider": "android-guest", "notifications": true})),
            Some("list") => self.list().map(|packages| json!({"type": "list", "packages": packages})),
            Some("notifications") => notifications::read().map(|now| {
                self.feed.update(now);
                self.feed.answer(request["since"].as_u64())
            }),
            Some("execute") => self.execute(&request["request"]).map(|r| json!({"type": "execute", "response": r})),
            _ => Err(format!("unknown request type {}", kind.map_or("None".into(), |k| format!("'{k}'")))),
        };
        result.unwrap_or_else(|e| {
            log(&e);
            json!({"type": "error", "error": e})
        })
    }

    /// The apps offered, as read when the bridge started (`scan`):
    /// listing them again on every request would read every APK.
    fn list(&mut self) -> Result<Vec<Value>, String> {
        if self.packages.is_none() {
            self.scan()?;
        }
        Ok(self.packages.clone().unwrap_or_default())
    }

    /// Read the metadata of every app to offer.
    fn scan(&mut self) -> Result<(), String> {
        let installed = android::installed()?;
        self.documents.clear();
        let mut packages = Vec::new();
        for name in &self.only {
            if !installed.iter().any(|(n, _)| n == name) {
                log(&format!("leaving out {name}: it is not installed"));
            }
        }
        for (name, path) in installed {
            if !self.only.is_empty() && !self.only.contains(&name) {
                continue;
            }
            match metadata::from_apk(&path) {
                Ok(Some(doc)) => {
                    packages.push(json!({"packageName": name, "document": doc}));
                    self.documents.insert(name, doc);
                }
                Ok(None) if self.only.is_empty() => {}
                Ok(None) => log(&format!("leaving out {name}: it declares no AppFunctions")),
                Err(e) => log(&format!("leaving out {name}: {e}")),
            }
        }
        log(&format!("{} apps with AppFunctions", packages.len()));
        self.packages = Some(packages);
        Ok(())
    }

    fn execute(&self, request: &Value) -> Result<Value, String> {
        let package = request["targetPackageName"].as_str().unwrap_or("");
        let function = request["functionIdentifier"].as_str().unwrap_or("");
        let parameters = &request["parameters"];
        // Only what was listed is reachable, whatever else is installed.
        let Some(doc) = self.documents.get(package).filter(|d| {
            d["appfunction"].as_array().is_some_and(|fs| fs.iter().any(|f| f["id"] == function))
        }) else {
            return Ok(json!({"errorCode": FUNCTION_NOT_FOUND, "errorMessage": format!("{package} offers no {function}")}));
        };
        if !parameters.is_object() {
            return Ok(json!({"errorCode": INVALID_ARGUMENT, "errorMessage": "parameters must be an object"}));
        }
        android::execute(package, function, parameters, doc)
    }
}

/// The link is a terminal (a hvc tty): make it carry bytes unchanged, with
/// no echo, and drop whatever arrived before.
fn raw(link: &std::fs::File) {
    use std::os::fd::AsRawFd;
    let fd = link.as_raw_fd();
    // SAFETY: termios calls on an open descriptor, with a zeroed struct
    // that tcgetattr fills in.
    unsafe {
        let mut t: libc::termios = std::mem::zeroed();
        if libc::tcgetattr(fd, &mut t) == 0 {
            libc::cfmakeraw(&mut t);
            libc::tcsetattr(fd, libc::TCSANOW, &t);
            libc::tcflush(fd, libc::TCIFLUSH);
        }
    }
}

fn main() {
    let mut path = "/dev/hvc0".to_string();
    let mut only = Vec::new();
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        match a.as_str() {
            "--package" => only.extend(args.next()),
            // Stand in for Cuttlefish's OEM lock host service (oemlock.rs).
            "--oemlock" => {
                let path = args.next().unwrap_or_else(|| "/dev/hvc10".into());
                if let Err(e) = oemlock::serve(&path) {
                    log(&e);
                    std::process::exit(1)
                }
                return;
            }
            // Print an app_functions_v2.xml as the JSON gen gets (for tests).
            "--xml-to-json" => {
                let file = args.next().unwrap_or_default();
                let text = std::fs::read_to_string(&file).unwrap_or_else(|e| {
                    log(&format!("{file}: {e}"));
                    std::process::exit(1)
                });
                match metadata::from_xml(&text) {
                    Ok(doc) => println!("{doc}"),
                    Err(e) => {
                        log(&e);
                        std::process::exit(1)
                    }
                }
                return;
            }
            _ => path = a,
        }
    }
    let link = OpenOptions::new().read(true).write(true).open(&path).unwrap_or_else(|e| {
        log(&format!("{path}: {e}"));
        std::process::exit(1)
    });
    // Read the apps first: gen gives a list request seconds, and reading
    // every APK takes longer than that in an emulated guest. gen's hello
    // is answered once this is done.
    raw(&link);
    let mut bridge = Bridge { only, documents: HashMap::new(), packages: None, feed: Default::default() };
    if let Err(e) = bridge.scan() {
        log(&format!("reading the installed apps: {e}; trying again when gen asks"));
    }
    // Requests that came meanwhile are answered now; gen drops answers to
    // hellos it has given up on.
    log(&format!("serving {PROTOCOL} on {path}"));
    let mut out = link.try_clone().expect("the link");
    for line in BufReader::new(link).lines() {
        let Ok(line) = line else { break };
        let Ok(request) = serde_json::from_str::<Value>(&line) else {
            continue; // not a request: gen never sends these
        };
        let mut reply = bridge.answer(&request);
        reply["id"] = request.get("id").cloned().unwrap_or(Value::Null);
        let mut text = reply.to_string();
        text.push('\n');
        if out.write_all(text.as_bytes()).is_err() {
            break;
        }
    }
}
