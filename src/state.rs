use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

use crate::error::{Error, Result};
use crate::storage;

const MAX_SESSION_BYTES: usize = 64 * 1024 * 1024;

#[derive(Debug, Eq, PartialEq)]
pub struct Session {
    pub agent: String,
    pub harness_session_id: String,
    pub cwd: String,
    pub updated_at: u64,
    pub settings: Option<SessionSettings>,
    pub turns: Vec<Turn>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct SessionSettings {
    pub model: Option<String>,
    pub reasoning: Option<String>,
}

#[derive(Debug, Eq, PartialEq)]
pub struct Turn {
    pub user: String,
    pub assistant: String,
    pub reasoning: Option<String>,
}

impl Session {
    pub fn new(agent: &str, harness_session_id: String, cwd: &Path) -> Self {
        Self {
            agent: agent.to_owned(),
            harness_session_id,
            cwd: cwd.to_string_lossy().into_owned(),
            updated_at: now(),
            settings: None,
            turns: Vec::new(),
        }
    }

    pub fn add_turn(&mut self, user: &str, assistant: String, reasoning: Option<String>) {
        self.turns.push(Turn {
            user: user.to_owned(),
            assistant,
            reasoning,
        });
        self.updated_at = now();
    }

    fn to_json(&self) -> Value {
        json!({
            "version": 2,
            "agent": self.agent,
            "harness_session_id": self.harness_session_id,
            "cwd": self.cwd,
            "updated_at": self.updated_at,
            "settings": self.settings.as_ref().map(|settings| json!({
                "model": settings.model,
                "reasoning": settings.reasoning,
            })),
            "turns": self.turns.iter().map(|turn| json!({
                "user": turn.user,
                "assistant": turn.assistant,
                "reasoning": turn.reasoning,
            })).collect::<Vec<_>>(),
        })
    }

    fn from_json(value: &Value) -> Result<Self> {
        let version = value.get("version").and_then(Value::as_u64).unwrap_or(0);
        if version != 2 {
            return Err(invalid_session(format!(
                "session version {version} is not supported"
            )));
        }
        let string = |key: &str| {
            value[key]
                .as_str()
                .map(str::to_owned)
                .ok_or_else(|| invalid_session(format!("missing or invalid '{key}'")))
        };
        let turns = value["turns"]
            .as_array()
            .ok_or_else(|| invalid_session("missing or invalid 'turns'"))?
            .iter()
            .map(|turn| {
                Ok(Turn {
                    user: turn["user"]
                        .as_str()
                        .ok_or_else(|| invalid_session("turn is missing 'user'"))?
                        .to_owned(),
                    assistant: turn["assistant"]
                        .as_str()
                        .ok_or_else(|| invalid_session("turn is missing 'assistant'"))?
                        .to_owned(),
                    reasoning: match turn.get("reasoning") {
                        None | Some(Value::Null) => None,
                        Some(Value::String(reasoning)) => Some(reasoning.clone()),
                        Some(_) => return Err(invalid_session("turn has invalid 'reasoning'")),
                    },
                })
            })
            .collect::<Result<Vec<_>>>()?;

        let harness_session_id = value
            .get("harness_session_id")
            .and_then(Value::as_str)
            .ok_or_else(|| invalid_session("missing or invalid 'harness_session_id'"))?
            .to_owned();
        let settings = value
            .get("settings")
            .filter(|settings| !settings.is_null())
            .map(|settings| {
                if !settings.is_object() {
                    return Err(invalid_session("missing or invalid 'settings'"));
                }
                Ok(SessionSettings {
                    model: optional_string(settings, "model")?,
                    reasoning: optional_string(settings, "reasoning")?,
                })
            })
            .transpose()?;

        Ok(Self {
            agent: string("agent")?,
            harness_session_id,
            cwd: string("cwd")?,
            updated_at: value["updated_at"]
                .as_u64()
                .ok_or_else(|| invalid_session("missing or invalid 'updated_at'"))?,
            settings,
            turns,
        })
    }
}

pub fn save(session: &Session) -> Result<()> {
    let directory = directory()?;
    save_to(&directory, session)
}

fn save_to(directory: &Path, session: &Session) -> Result<()> {
    let destination = session_path(directory, session)?;
    let bytes = session_bytes(session)?;
    storage::write_private(&destination, &bytes, "session", MAX_SESSION_BYTES)
}

fn session_path(directory: &Path, session: &Session) -> Result<PathBuf> {
    Ok(directory.join(format!(
        "{}.json",
        file_key(&session.agent, &session.harness_session_id)?
    )))
}

fn session_bytes(session: &Session) -> Result<Vec<u8>> {
    serde_json::to_vec_pretty(&session.to_json())
        .map_err(|error| Error::internal(format!("could not encode session: {error}")))
}

pub fn delete(session: &Session) -> Result<()> {
    delete_from(&directory()?, session)
}

fn delete_from(directory: &Path, session: &Session) -> Result<()> {
    let path = directory.join(format!(
        "{}.json",
        file_key(&session.agent, &session.harness_session_id)?
    ));
    fs::remove_file(&path).map_err(|error| {
        Error::new(
            format!("could not delete session '{}': {error}", path.display()),
            "check its permissions and try again",
        )
    })
}

pub fn latest(cwd: &Path) -> Result<Session> {
    let directory = directory()?;
    latest_from(&directory, &cwd.to_string_lossy())?.ok_or_else(|| {
        Error::new(
            "no saved sessions for this folder",
            "start one by running 'wut'",
        )
    })
}

fn latest_from(directory: &Path, cwd: &str) -> Result<Option<Session>> {
    if !directory.exists() {
        return Ok(None);
    }

    let mut candidates = Vec::new();
    for entry in session_entries(directory)? {
        let path = entry.path();
        if path.extension().and_then(|value| value.to_str()) != Some("json") {
            continue;
        }
        let modified = entry
            .metadata()
            .and_then(|metadata| metadata.modified())
            .unwrap_or(UNIX_EPOCH);
        candidates.push((modified, path));
    }
    candidates.sort_by_key(|(modified, _)| std::cmp::Reverse(*modified));

    let mut skipped = Vec::new();
    let mut found = None;
    for (_, path) in candidates {
        match load_session(&path) {
            Ok(session) if session.cwd == cwd => {
                found = Some(session);
                break;
            }
            Ok(_) => {}
            Err(error) => skipped.push(error),
        }
    }
    warn_skipped(&skipped);
    Ok(found)
}

/// One unreadable session file should not hide every other session, so
/// loaders skip it and say so once.
fn warn_skipped(skipped: &[Error]) {
    if skipped.is_empty() {
        return;
    }
    eprintln!(
        "wut: skipped {} unreadable session file{}:",
        skipped.len(),
        if skipped.len() == 1 { "" } else { "s" }
    );
    for error in skipped {
        eprintln!("     {}", error.message());
    }
}

pub fn load_all() -> Result<Vec<Session>> {
    let directory = directory()?;
    load_from(&directory)
}

fn load_from(directory: &Path) -> Result<Vec<Session>> {
    if !directory.exists() {
        return Ok(Vec::new());
    }

    let mut sessions = Vec::new();
    let mut skipped = Vec::new();
    for entry in session_entries(directory)? {
        let path = entry.path();
        if path.extension().and_then(|value| value.to_str()) != Some("json") {
            continue;
        }
        match load_session(&path) {
            Ok(session) => sessions.push(session),
            Err(error) => skipped.push(error),
        }
    }
    warn_skipped(&skipped);
    sessions.sort_by_key(|session| std::cmp::Reverse(session.updated_at));
    Ok(sessions)
}

fn session_entries(directory: &Path) -> Result<Vec<fs::DirEntry>> {
    let entries = fs::read_dir(directory).map_err(|error| {
        Error::new(
            format!(
                "could not read session directory '{}': {error}",
                directory.display()
            ),
            "check its permissions and try again",
        )
    })?;
    entries
        .map(|entry| {
            entry.map_err(|error| {
                Error::new(
                    format!("could not read a session entry: {error}"),
                    "check the session directory permissions and try again",
                )
            })
        })
        .collect()
}

fn load_session(path: &Path) -> Result<Session> {
    let bytes = storage::read_bounded(path, MAX_SESSION_BYTES).map_err(|error| {
        Error::new(
            format!("could not read '{}': {error}", path.display()),
            "check the file type, size and permissions, then try again",
        )
    })?;
    let value: Value = serde_json::from_slice(&bytes).map_err(|error| {
        Error::new(
            format!("could not parse '{}': {error}", path.display()),
            "remove this file and try again",
        )
    })?;
    Session::from_json(&value)
        .map_err(|error| error.context(format!("invalid session '{}'", path.display())))
}

pub fn directory() -> Result<PathBuf> {
    if let Some(path) = std::env::var_os("WUT_STATE_DIR").filter(|value| !value.is_empty()) {
        return Ok(PathBuf::from(path).join("sessions"));
    }
    if let Some(path) = std::env::var_os("XDG_STATE_HOME").filter(|value| !value.is_empty()) {
        return Ok(PathBuf::from(path).join("wut/sessions"));
    }
    let home = std::env::var_os("HOME")
        .filter(|value| !value.is_empty())
        .ok_or_else(|| {
            Error::new(
                "HOME is not set",
                "set XDG_STATE_HOME to a writable directory and try again",
            )
        })?;
    Ok(PathBuf::from(home).join(".local/state/wut/sessions"))
}

fn file_key(agent: &str, harness_session_id: &str) -> Result<String> {
    if agent.is_empty()
        || agent.len() > 64
        || !agent
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
    {
        return Err(invalid_session("missing or invalid agent id"));
    }
    if harness_session_id.is_empty() || harness_session_id.len() > 4_096 {
        return Err(invalid_session("missing or invalid provider session id"));
    }
    Ok(format!("{agent}-{}", session_hash(harness_session_id)))
}

pub fn session_hash(harness_session_id: &str) -> String {
    let mut hash = 0xcbf29ce484222325_u64;
    for byte in harness_session_id.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{hash:016x}")
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn optional_string(value: &Value, key: &str) -> Result<Option<String>> {
    match value.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(value)) => Ok(Some(value.clone())),
        Some(_) => Err(invalid_session(format!(
            "missing or invalid 'settings.{key}'"
        ))),
    }
}

fn invalid_session(message: impl Into<String>) -> Error {
    Error::new(message, "remove the invalid session file and try again")
}

#[cfg(test)]
mod tests {
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::{Session, latest_from, load_from, save_to};

    fn directory() -> PathBuf {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let directory = std::env::temp_dir().join(format!(
            "wut-state-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).unwrap();
        directory
    }

    #[test]
    fn a_corrupt_session_file_does_not_hide_the_others() {
        let directory = directory();
        let mut session = Session::new("cerebras", "abc".to_owned(), Path::new("/work"));
        session.add_turn("hi", "hello".to_owned(), None);
        save_to(&directory, &session).unwrap();
        std::fs::write(directory.join("broken.json"), "{not json").unwrap();
        std::fs::write(directory.join("empty.json"), "").unwrap();
        std::fs::File::create(directory.join("oversized.json"))
            .unwrap()
            .set_len(super::MAX_SESSION_BYTES as u64 + 1)
            .unwrap();

        let sessions = load_from(&directory).unwrap();
        assert_eq!(sessions.len(), 1);
        assert_eq!(sessions[0].turns.len(), 1);

        let latest = latest_from(&directory, "/work").unwrap().unwrap();
        assert_eq!(latest.turns[0].user, "hi");
        assert!(latest_from(&directory, "/elsewhere").unwrap().is_none());
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn session_reasoning_round_trips_without_a_version_change() {
        let mut session = Session::new("ai-gateway", "abc".to_owned(), Path::new("/work"));
        session.add_turn("why?", "because".to_owned(), Some("analysis".to_owned()));
        session.add_turn("thanks", "welcome".to_owned(), None);
        let saved = session.to_json();

        assert_eq!(saved["version"], 2);
        assert_eq!(saved["turns"][0]["reasoning"], "analysis");
        assert_eq!(Session::from_json(&saved).unwrap(), session);
    }

    #[test]
    fn old_session_turns_without_reasoning_still_load() {
        let mut session = Session::new("cerebras", "abc".to_owned(), Path::new("/work"));
        session.add_turn("hi", "hello".to_owned(), None);
        let mut saved = session.to_json();
        saved["turns"][0]
            .as_object_mut()
            .unwrap()
            .remove("reasoning");

        assert_eq!(Session::from_json(&saved).unwrap(), session);
    }

    #[test]
    fn malformed_turn_reasoning_is_rejected() {
        let mut session = Session::new("ai-gateway", "abc".to_owned(), Path::new("/work"));
        session.add_turn("hi", "hello".to_owned(), None);
        let mut saved = session.to_json();
        saved["turns"][0]["reasoning"] = serde_json::json!(17);

        let error = Session::from_json(&saved).unwrap_err();
        assert!(error.message().contains("turn has invalid 'reasoning'"));
    }
}
