//! QuestDB's HTTP `/exec` endpoint: DDL, small queries and the stats inserts.
//!
//! Plain HTTP on purpose, separate from the QWP sender: schema, seeding and health keep working while the
//! writer's connection is down or latched.

use serde_json::Value;
use std::fmt;
use std::time::Duration;

#[derive(Debug)]
pub enum SqlError {
    /// No answer: connection refused, timeout, broken body.
    Transport(String),
    /// QuestDB answered with an error (HTTP 4xx/5xx or an `error` member).
    Server(String),
    /// The answer was not the JSON we expect.
    Format(String),
}

impl fmt::Display for SqlError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Transport(m) => write!(f, "QuestDB unreachable: {m}"),
            Self::Server(m) => write!(f, "QuestDB rejected the statement: {m}"),
            Self::Format(m) => write!(f, "unexpected QuestDB answer: {m}"),
        }
    }
}

impl std::error::Error for SqlError {}

/// Result rows of a query, as QuestDB's JSON gives them.
#[derive(Debug, Default, Clone, PartialEq)]
pub struct Rows(pub Vec<Vec<Value>>);

impl Rows {
    pub fn len(&self) -> usize {
        self.0.len()
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub fn iter(&self) -> impl Iterator<Item = &[Value]> {
        self.0.iter().map(Vec::as_slice)
    }

    /// The first cell of the first row.
    pub fn scalar(&self) -> Option<&Value> {
        self.0.first().and_then(|r| r.first())
    }
}

/// What `/exec` answered, parsed.
#[derive(Debug, PartialEq)]
pub enum Answer {
    /// `{"ddl":"OK"}` or an empty body.
    Ok,
    Rows(Rows),
}

/// Parse an `/exec` response body. An `error` member is a [`SqlError::Server`].
pub fn parse_answer(body: &str) -> Result<Answer, SqlError> {
    if body.trim().is_empty() {
        return Ok(Answer::Ok);
    }
    let json: Value = serde_json::from_str(body).map_err(|e| SqlError::Format(e.to_string()))?;
    if let Some(err) = json.get("error") {
        return Err(SqlError::Server(
            err.as_str().unwrap_or("unknown error").to_string(),
        ));
    }
    match json.get("dataset") {
        Some(Value::Array(rows)) => {
            let rows = rows
                .iter()
                .map(|r| r.as_array().cloned().unwrap_or_default())
                .collect();
            Ok(Answer::Rows(Rows(rows)))
        }
        _ => Ok(Answer::Ok),
    }
}

/// Connection settings of the HTTP side.
#[derive(Clone, Debug)]
pub struct SqlConfig {
    /// `host:port` of QuestDB's HTTP port.
    pub addr: String,
    /// Bearer token (multi-tenant mode).
    pub token: Option<String>,
    pub timeout: Duration,
}

impl SqlConfig {
    pub fn new(addr: impl Into<String>) -> Self {
        Self {
            addr: addr.into(),
            token: None,
            timeout: Duration::from_secs(30),
        }
    }
}

/// Anything that runs SQL: the real client, or a fake in tests.
pub trait Sql {
    fn exec(&self, sql: &str) -> Result<Answer, SqlError>;

    /// A statement that must succeed and return no rows we care about.
    fn run(&self, sql: &str) -> Result<(), SqlError> {
        self.exec(sql).map(|_| ())
    }

    fn query(&self, sql: &str) -> Result<Rows, SqlError> {
        match self.exec(sql)? {
            Answer::Rows(r) => Ok(r),
            Answer::Ok => Ok(Rows::default()),
        }
    }
}

/// `/exec` over HTTP with one pooled connection.
pub struct SqlClient {
    agent: ureq::Agent,
    url: String,
    auth: Option<String>,
}

impl SqlClient {
    pub fn new(config: &SqlConfig) -> Self {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .timeout_global(Some(config.timeout))
            .http_status_as_error(false)
            .build()
            .into();
        Self {
            agent,
            url: format!("http://{}/exec", config.addr),
            auth: config.token.as_ref().map(|t| format!("Bearer {t}")),
        }
    }
}

impl Sql for SqlClient {
    fn exec(&self, sql: &str) -> Result<Answer, SqlError> {
        let mut req = self.agent.get(&self.url).query("query", sql);
        if let Some(auth) = &self.auth {
            req = req.header("Authorization", auth);
        }
        let mut resp = req.call().map_err(|e| SqlError::Transport(e.to_string()))?;
        let status = resp.status().as_u16();
        let body = resp
            .body_mut()
            .with_config()
            .limit(512 << 20)
            .read_to_string()
            .map_err(|e| SqlError::Transport(e.to_string()))?;
        match parse_answer(&body) {
            Err(SqlError::Format(m)) if status >= 400 => {
                Err(SqlError::Server(format!("HTTP {status}: {m}")))
            }
            other => other,
        }
    }
}

/// Quote a string literal for SQL.
pub fn quote(text: &str) -> String {
    format!("'{}'", text.replace('\'', "''"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_and_ddl_bodies_are_ok() {
        assert_eq!(parse_answer("").unwrap(), Answer::Ok);
        assert_eq!(parse_answer(r#"{"ddl":"OK"}"#).unwrap(), Answer::Ok);
    }

    #[test]
    fn dataset_becomes_rows() {
        let Answer::Rows(r) =
            parse_answer(r#"{"query":"x","dataset":[[1,"a"],[2,null]],"count":2}"#).unwrap()
        else {
            panic!("rows expected");
        };
        assert_eq!(r.len(), 2);
        assert_eq!(r.scalar().and_then(Value::as_i64), Some(1));
    }

    #[test]
    fn error_member_is_a_server_error() {
        let e = parse_answer(r#"{"query":"x","error":"table does not exist","position":3}"#)
            .unwrap_err();
        assert!(matches!(e, SqlError::Server(m) if m.contains("does not exist")));
    }

    #[test]
    fn quote_doubles_single_quotes() {
        assert_eq!(quote("it's"), "'it''s'");
    }
}
