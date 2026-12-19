//! YAML into a small tree, with the rules of the Python reader (PyYAML's SafeLoader, YAML 1.1
//! scalars) and one addition: a key written twice in one mapping is an error that names the key
//! path. Built on `saphyr-parser` (events with positions); no serde.

use std::collections::HashMap;

use saphyr_parser::{Event, Parser, ScalarStyle};

#[derive(Clone, Debug, PartialEq)]
pub enum Node {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Seq(Vec<Node>),
    /// Insertion order kept; keys are unique.
    Map(Vec<(String, Node)>),
}

impl Node {
    /// The Python type name, for messages.
    pub fn type_name(&self) -> &'static str {
        match self {
            Self::Null => "NoneType",
            Self::Bool(_) => "bool",
            Self::Int(_) => "int",
            Self::Float(_) => "float",
            Self::Str(_) => "str",
            Self::Seq(_) => "list",
            Self::Map(_) => "dict",
        }
    }

    /// Python's `repr`, for messages.
    pub fn repr(&self) -> String {
        match self {
            Self::Null => "None".into(),
            Self::Bool(true) => "True".into(),
            Self::Bool(false) => "False".into(),
            Self::Int(i) => i.to_string(),
            Self::Float(f) => format!("{f:?}"),
            Self::Str(s) => format!("'{s}'"),
            Self::Seq(v) => format!(
                "[{}]",
                v.iter().map(Self::repr).collect::<Vec<_>>().join(", ")
            ),
            Self::Map(m) => format!(
                "{{{}}}",
                m.iter()
                    .map(|(k, v)| format!("'{k}': {}", v.repr()))
                    .collect::<Vec<_>>()
                    .join(", ")
            ),
        }
    }
}

/// Parse one document. The error is the message after `invalid YAML: `.
pub fn parse(text: &str) -> Result<Node, String> {
    let mut parser = Parser::new_from_str(text);
    let mut b = Builder {
        anchors: HashMap::new(),
    };
    let mut doc = None;
    while let Some(next) = parser.next() {
        let (ev, span) =
            next.map_err(|e| e.to_string().lines().next().unwrap_or("").to_string())?;
        match ev {
            Event::StreamStart | Event::DocumentStart(_) | Event::Nothing => {}
            Event::DocumentEnd => {}
            Event::StreamEnd => break,
            first => {
                if doc.is_some() {
                    return Err("expected a single document in the stream".into());
                }
                doc = Some(b.node(first, span.start.line(), &mut parser)?);
            }
        }
    }
    Ok(doc.unwrap_or(Node::Null))
}

struct Builder {
    anchors: HashMap<usize, Node>,
}

type P<'a> = Parser<'a, saphyr_parser::StrInput<'a>>;

impl Builder {
    fn node(&mut self, ev: Event<'_>, line: usize, p: &mut P<'_>) -> Result<Node, String> {
        let (node, anchor) = match ev {
            Event::Scalar(text, style, anchor, tag) => {
                if tag.is_some() {
                    return Err(format!("line {line}: tags are not supported"));
                }
                (scalar(&text, style), anchor)
            }
            Event::SequenceStart(anchor, tag) => {
                if tag.is_some() {
                    return Err(format!("line {line}: tags are not supported"));
                }
                let mut items = Vec::new();
                loop {
                    let (ev, span) = next(p)?;
                    if matches!(ev, Event::SequenceEnd) {
                        break;
                    }
                    items.push(self.node(ev, span.start.line(), p)?);
                }
                (Node::Seq(items), anchor)
            }
            Event::MappingStart(anchor, tag) => {
                if tag.is_some() {
                    return Err(format!("line {line}: tags are not supported"));
                }
                let mut items: Vec<(String, Node)> = Vec::new();
                loop {
                    let (ev, span) = next(p)?;
                    if matches!(ev, Event::MappingEnd) {
                        break;
                    }
                    let kline = span.start.line();
                    let key = match self.node(ev, kline, p)? {
                        Node::Str(s) => s,
                        Node::Int(i) => i.to_string(),
                        Node::Bool(true) => "True".into(),
                        Node::Bool(false) => "False".into(),
                        Node::Null => "None".into(),
                        Node::Float(f) => format!("{f:?}"),
                        _ => return Err(format!("line {kline}: a mapping key must be a scalar")),
                    };
                    if key == "<<" {
                        return Err(format!("line {kline}: merge keys (<<) are not supported"));
                    }
                    if items.iter().any(|(k, _)| *k == key) {
                        return Err(format!("duplicate key '{key}' (line {kline})"));
                    }
                    let (vev, vspan) = next(p)?;
                    let value = self.node(vev, vspan.start.line(), p)?;
                    items.push((key, value));
                }
                (Node::Map(items), anchor)
            }
            Event::Alias(id) => {
                return self
                    .anchors
                    .get(&id)
                    .cloned()
                    .ok_or_else(|| format!("line {line}: unknown anchor"));
            }
            _ => return Err(format!("line {line}: unexpected YAML structure")),
        };
        if anchor != 0 {
            self.anchors.insert(anchor, node.clone());
        }
        Ok(node)
    }
}

fn next<'a>(p: &mut P<'a>) -> Result<(Event<'a>, saphyr_parser::Span), String> {
    match p.next() {
        Some(Ok(x)) => Ok(x),
        Some(Err(e)) => Err(e.to_string().lines().next().unwrap_or("").to_string()),
        None => Err("unexpected end of the document".into()),
    }
}

fn scalar(text: &str, style: ScalarStyle) -> Node {
    if style == ScalarStyle::Plain {
        resolve(text)
    } else {
        Node::Str(text.to_string())
    }
}

/// PyYAML's implicit resolvers for plain scalars (YAML 1.1) except sexagesimal numbers
/// (`1:30`), which stay strings here.
fn resolve(s: &str) -> Node {
    match s {
        "" | "~" | "null" | "Null" | "NULL" => return Node::Null,
        "yes" | "Yes" | "YES" | "true" | "True" | "TRUE" | "on" | "On" | "ON" => {
            return Node::Bool(true);
        }
        "no" | "No" | "NO" | "false" | "False" | "FALSE" | "off" | "Off" | "OFF" => {
            return Node::Bool(false);
        }
        _ => {}
    }
    if let Some(i) = int(s) {
        return Node::Int(i);
    }
    if let Some(f) = float(s) {
        return Node::Float(f);
    }
    Node::Str(s.to_string())
}

fn int(s: &str) -> Option<i64> {
    let (neg, body) = match s.as_bytes().first()? {
        b'-' => (true, &s[1..]),
        b'+' => (false, &s[1..]),
        _ => (false, s),
    };
    let clean = |t: &str, ok: fn(char) -> bool| -> Option<String> {
        (!t.is_empty() && t.chars().all(|c| ok(c) || c == '_')).then(|| t.replace('_', ""))
    };
    let v = if let Some(h) = body.strip_prefix("0x") {
        i64::from_str_radix(&clean(h, |c| c.is_ascii_hexdigit())?, 16).ok()?
    } else if let Some(b) = body.strip_prefix("0b") {
        i64::from_str_radix(&clean(b, |c| c == '0' || c == '1')?, 2).ok()?
    } else if body.len() > 1 && body.starts_with('0') {
        i64::from_str_radix(&clean(&body[1..], |c| ('0'..='7').contains(&c))?, 8).ok()?
    } else if body == "0" {
        0
    } else {
        if !body.starts_with(|c: char| c.is_ascii_digit()) {
            return None;
        }
        clean(body, |c| c.is_ascii_digit())?.parse::<i64>().ok()?
    };
    Some(if neg { -v } else { v })
}

fn float(s: &str) -> Option<f64> {
    let (neg, body) = match s.as_bytes().first()? {
        b'-' => (true, &s[1..]),
        b'+' => (false, &s[1..]),
        _ => (false, s),
    };
    let sign = if neg { -1.0 } else { 1.0 };
    if matches!(body, ".inf" | ".Inf" | ".INF") {
        return Some(sign * f64::INFINITY);
    }
    if matches!(s, ".nan" | ".NaN" | ".NAN") {
        return Some(f64::NAN);
    }
    // digits[_]* "." [digits_]* (("e"|"E") sign digits+)?   or   "." digit[digits_]* (exp)?
    let (mant, exp) = match body.find(['e', 'E']) {
        Some(i) => (&body[..i], Some(&body[i + 1..])),
        None => (body, None),
    };
    let (int_part, frac) = mant.split_once('.')?;
    let ok_digits = |t: &str| t.chars().all(|c| c.is_ascii_digit() || c == '_');
    if !ok_digits(int_part) || !ok_digits(frac) {
        return None;
    }
    if int_part.is_empty() {
        if !frac.starts_with(|c: char| c.is_ascii_digit()) {
            return None;
        }
    } else if !int_part.starts_with(|c: char| c.is_ascii_digit()) {
        return None;
    }
    if let Some(e) = exp {
        let digits = e.strip_prefix(['+', '-'])?;
        if digits.is_empty() || !digits.chars().all(|c| c.is_ascii_digit()) {
            return None;
        }
    }
    let text: String = format!(
        "{}{}.{}{}",
        if int_part.is_empty() { "0" } else { "" },
        int_part.replace('_', ""),
        frac.replace('_', ""),
        exp.map(|e| format!("e{e}")).unwrap_or_default()
    );
    text.parse::<f64>().ok().map(|f| sign * f)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scalars_follow_pyyaml() {
        assert_eq!(resolve("yes"), Node::Bool(true));
        assert_eq!(resolve("Off"), Node::Bool(false));
        assert_eq!(resolve("y"), Node::Str("y".into()));
        assert_eq!(resolve("20"), Node::Int(20));
        assert_eq!(resolve("1_000"), Node::Int(1000));
        assert_eq!(resolve("0x1F"), Node::Int(31));
        assert_eq!(resolve("010"), Node::Int(8));
        assert_eq!(resolve("-5"), Node::Int(-5));
        assert_eq!(resolve("0.5"), Node::Float(0.5));
        assert_eq!(resolve(".5"), Node::Float(0.5));
        assert_eq!(resolve("1.5e+3"), Node::Float(1500.0));
        assert_eq!(resolve("1e3"), Node::Str("1e3".into()));
        assert_eq!(resolve("5.0"), Node::Float(5.0));
        assert_eq!(resolve("~"), Node::Null);
        assert_eq!(resolve("BTC-USD"), Node::Str("BTC-USD".into()));
        assert_eq!(resolve("-"), Node::Str("-".into()));
        assert_eq!(resolve("."), Node::Str(".".into()));
    }

    #[test]
    fn quoted_stays_string() {
        let n = parse("a: \"20\"\nb: 20\n").unwrap();
        assert_eq!(
            n,
            Node::Map(vec![
                ("a".into(), Node::Str("20".into())),
                ("b".into(), Node::Int(20))
            ])
        );
    }

    #[test]
    fn duplicate_key_is_an_error() {
        let e = parse("a: 1\nb:\n  c: 1\n  c: 2\n").unwrap_err();
        assert!(
            e.contains("duplicate key 'c'") && e.contains("line 4"),
            "{e}"
        );
    }

    #[test]
    fn flow_and_aliases() {
        let n = parse("x: &a [1, 2]\ny: *a\n").unwrap();
        let Node::Map(m) = n else { panic!() };
        assert_eq!(m[0].1, m[1].1);
    }

    #[test]
    fn syntax_error_is_reported() {
        assert!(parse("a: [1, 2\n").is_err());
        assert!(parse("a: 1\n---\nb: 2\n").is_err());
    }
}
