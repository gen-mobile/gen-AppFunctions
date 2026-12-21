//! The apps' notifications, for gen's optional `notifications` request
//! (gen's docs/providers.md): read from Android's notification service
//! with `dumpsys notification --noredact`, which a process run by init
//! (root) may do without being a notification listener.
//!
//! The first request gives only a cursor, so gen never sees what was
//! there before it asked. After that each notification posted or changed
//! (another title or text under the same key) gets the next `seq`.
//! Ongoing ones (music, downloads, foreground services) and group
//! summaries are left out: they are state, not news.

use std::collections::HashMap;

use serde_json::{json, Value};

/// The newest notifications kept for gen to fetch.
const KEEP: usize = 32;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Posted {
    pub key: String,
    pub package: String,
    pub title: String,
    pub text: String,
    /// Ongoing, a foreground service or a group summary.
    pub ongoing: bool,
}

/// The notifications in the "Notification List" of `dumpsys notification
/// --noredact` (NotificationRecord.dump in AOSP).
pub fn parse(dump: &str) -> Vec<Posted> {
    let mut out: Vec<Posted> = Vec::new();
    let mut in_list = false;
    // Inside a record: before "notification=", in it, or after it
    // ("publicNotification=" and the rest).
    let mut part = 0;
    for line in dump.lines() {
        let trimmed = line.trim();
        if line.starts_with("  Notification List:") {
            in_list = true;
            continue;
        }
        if !in_list {
            continue;
        }
        let indent = line.len() - line.trim_start().len();
        if indent <= 2 {
            if trimmed.is_empty() || !line.starts_with("    ") {
                in_list = false;
            }
            continue;
        }
        if indent == 4 && trimmed.starts_with("NotificationRecord(") {
            let field = |name: &str| {
                trimmed
                    .split_whitespace()
                    .find_map(|w| w.strip_prefix(name))
                    .map(|v| v.trim_end_matches(':').to_string())
            };
            let (Some(package), Some(key)) = (field("pkg="), field("key=")) else {
                continue;
            };
            out.push(Posted { key, package, title: String::new(), text: String::new(), ongoing: false });
            part = 0;
            continue;
        }
        let Some(record) = out.last_mut() else { continue };
        if indent == 6 {
            if let Some(flags) = trimmed.strip_prefix("flags=") {
                record.ongoing |= ["ONGOING_EVENT", "FOREGROUND_SERVICE", "GROUP_SUMMARY"]
                    .iter()
                    .any(|f| flags.contains(f));
            }
            // The record's own fields; "notification=" opens the posted
            // notification, the next field ("publicNotification=") ends it.
            part = if trimmed == "notification=" { 1 } else if part == 1 { 2 } else { part };
            continue;
        }
        if part != 1 {
            continue;
        }
        if let Some(v) = trimmed.strip_prefix("android.title=") {
            record.title = value(v);
        } else if let Some(v) = trimmed.strip_prefix("android.bigText=") {
            // The expanded text says more than the short one.
            let big = value(v);
            if !big.is_empty() {
                record.text = big;
            }
        } else if let Some(v) = trimmed.strip_prefix("android.text=") {
            if record.text.is_empty() {
                record.text = value(v);
            }
        }
    }
    out
}

/// An extra as dumped: `String (text)`, `SpannableString (text)` or `null`.
fn value(dumped: &str) -> String {
    match dumped.split_once(" (") {
        Some((_, rest)) => rest.strip_suffix(')').unwrap_or(rest).to_string(),
        None => String::new(),
    }
}

/// What gen has been told, and what it may still fetch.
#[derive(Default)]
pub struct Feed {
    /// The cursor: the seq of the newest notification so far.
    seq: u64,
    /// key -> (title, text) as last seen, to tell news from a redraw.
    seen: HashMap<String, (String, String)>,
    /// The newest notifications, with their seq.
    kept: Vec<(u64, Posted)>,
    /// The first request came: the baseline is taken.
    started: bool,
}

impl Feed {
    /// Take in what the notification service holds now.
    pub fn update(&mut self, now: Vec<Posted>) {
        for p in now {
            if p.ongoing || (p.title.is_empty() && p.text.is_empty()) {
                continue;
            }
            let shown = (p.title.clone(), p.text.clone());
            if self.seen.get(&p.key) == Some(&shown) {
                continue;
            }
            self.seen.insert(p.key.clone(), shown);
            self.seq += 1;
            if self.started {
                self.kept.push((self.seq, p));
            }
        }
        let excess = self.kept.len().saturating_sub(KEEP);
        self.kept.drain(..excess);
        self.started = true;
    }

    /// The answer to `{"type": "notifications", "since": since}`, after
    /// `update`. Without `since`, only the cursor.
    pub fn answer(&self, since: Option<u64>) -> Value {
        let items: Vec<Value> = match since {
            None => Vec::new(),
            Some(since) => self
                .kept
                .iter()
                .filter(|(seq, _)| *seq > since)
                .map(|(seq, p)| json!({"seq": seq, "app": p.package, "title": p.title, "text": p.text}))
                .collect(),
        };
        json!({"type": "notifications", "cursor": self.seq, "notifications": items})
    }
}

/// `dumpsys notification --noredact`.
pub fn read() -> Result<Vec<Posted>, String> {
    let out = std::process::Command::new("dumpsys")
        .args(["notification", "--noredact"])
        .output()
        .map_err(|e| format!("dumpsys: {e}"))?;
    Ok(parse(&String::from_utf8_lossy(&out.stdout)))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Shaped as NotificationRecord.dump prints it (AOSP main).
    const DUMP: &str = "Current Notification Manager state:
  Notification List:
    NotificationRecord(0x0c8b4f12: pkg=com.android.shell user=UserHandle{0} id=2020 tag=gen importance=3 key=0|com.android.shell|2020|gen|2000: Notification(channel=shell_cmd shortcut=null contentView=null vibrate=null sound=null defaults=0x0 flags=0x10 color=0x00000000 vis=PRIVATE))
      uid=2000 userId=0
      opPkg=com.android.shell
      icon=Icon(typ=RESOURCE pkg=android id=0x01080000)
      flags=AUTO_CANCEL
      originalFlags=AUTO_CANCEL
      pri=0
      key=0|com.android.shell|2020|gen|2000
      seen=false
      groupKey=0|com.android.shell|g:gen
      notification=
            fullscreenIntent=null
            contentIntent=null
            when=1766300000000/1766300000000
            tickerText=null
            extras={
                android.title=String (買い物)
                android.reduced.images=Boolean (true)
                android.text=String (牛乳が切れました)
                android.showWhen=Boolean (true)
            }
      publicNotification=
            extras={
                android.title=String (hidden)
            }
      stats=SingleNotificationStats{}
    NotificationRecord(0x0d00aaaa: pkg=com.example.music user=UserHandle{0} id=1 tag=null importance=2 key=0|com.example.music|1|null|10120: Notification(channel=play flags=0x62))
      flags=ONGOING_EVENT|FOREGROUND_SERVICE|NO_CLEAR
      notification=
            extras={
                android.title=String (Now playing)
            }
    NotificationRecord(0x0d00bbbb: pkg=com.example.mail user=UserHandle{0} id=7 tag=null importance=3 key=0|com.example.mail|7|null|10130: Notification(channel=mail flags=0x10))
      flags=AUTO_CANCEL
      notification=
            extras={
                android.title=SpannableString (Sam)
                android.text=SpannableString (Dinner at 7?)
                android.bigText=SpannableString (Dinner at 7? I booked the usual place.)
            }

  Snoozed notifications:
    NotificationRecord(0x0e00cccc: pkg=com.example.snoozed user=UserHandle{0} id=1 tag=null importance=3 key=0|com.example.snoozed|1|null|10140: Notification())
";

    #[test]
    fn parses_the_list() {
        let posted = parse(DUMP);
        assert_eq!(posted.len(), 3);
        assert_eq!(posted[0].package, "com.android.shell");
        assert_eq!(posted[0].key, "0|com.android.shell|2020|gen|2000");
        assert_eq!((posted[0].title.as_str(), posted[0].text.as_str()), ("買い物", "牛乳が切れました"));
        assert!(!posted[0].ongoing);
        assert!(posted[1].ongoing);
        assert_eq!(posted[2].text, "Dinner at 7? I booked the usual place.");
    }

    #[test]
    fn the_public_version_does_not_override() {
        assert_eq!(parse(DUMP)[0].title, "買い物");
    }

    #[test]
    fn first_answer_is_only_the_cursor() {
        let mut feed = Feed::default();
        feed.update(parse(DUMP));
        let a = feed.answer(None);
        assert_eq!(a["cursor"], 2);
        assert_eq!(a["notifications"], json!([]));
        // Nothing new: nothing to fetch.
        feed.update(parse(DUMP));
        assert_eq!(feed.answer(Some(2))["notifications"], json!([]));
    }

    #[test]
    fn news_and_changes_get_a_seq() {
        let mut feed = Feed::default();
        feed.update(parse(DUMP));
        let changed = DUMP.replace("牛乳が切れました", "卵も切れました");
        feed.update(parse(&changed));
        let a = feed.answer(Some(2));
        assert_eq!(a["cursor"], 3);
        assert_eq!(a["notifications"], json!([{"seq": 3, "app": "com.android.shell", "title": "買い物", "text": "卵も切れました"}]));
        assert_eq!(feed.answer(Some(3))["notifications"], json!([]));
    }

    #[test]
    fn ongoing_never_counts() {
        let mut feed = Feed::default();
        feed.update(parse(DUMP));
        let louder = DUMP.replace("Now playing", "Next song");
        feed.update(parse(&louder));
        assert_eq!(feed.answer(Some(0))["notifications"], json!([]));
    }

    #[test]
    fn redacted_text_is_empty() {
        let redacted = DUMP.replace("String (牛乳が切れました)", "String [length=8]");
        assert_eq!(parse(&redacted)[0].text, "");
    }
}
