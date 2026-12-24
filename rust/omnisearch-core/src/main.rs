use std::io::{self, BufRead, BufWriter, Read, Write};
use std::process::ExitCode;

use omnisearch_core::rpc::{dispatch, RpcError};
use omnisearch_core::{METHODS, VERSION};
use serde_json::{json, Value};

fn write_json_line(out: &mut impl Write, value: &Value) -> io::Result<()> {
    let mut line = serde_json::to_string(value)
        .unwrap_or_else(|_| r#"{"id":null,"ok":false,"error":{"code":"SerializeError","message":"failed to serialize response"}}"#.to_string());
    line.push('\n');
    out.write_all(line.as_bytes())?;
    out.flush()
}

fn serve_stdio() -> ExitCode {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = io::BufReader::new(stdin.lock());
    let mut writer = BufWriter::new(stdout.lock());
    let mut line = String::new();

    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }
                let req: Value = match serde_json::from_str(trimmed) {
                    Ok(v) => v,
                    Err(err) => {
                        let resp = json!({
                            "id": Value::Null,
                            "ok": false,
                            "error": {
                                "code": "InvalidJson",
                                "message": err.to_string(),
                            }
                        });
                        if write_json_line(&mut writer, &resp).is_err() {
                            break;
                        }
                        continue;
                    }
                };
                let id = req.get("id").cloned().unwrap_or(Value::Null);
                let Some(method) = req.get("method").and_then(Value::as_str) else {
                    let resp = json!({
                        "id": id,
                        "ok": false,
                        "error": {
                            "code": "InvalidRequest",
                            "message": "missing or non-string 'method'",
                        }
                    });
                    if write_json_line(&mut writer, &resp).is_err() {
                        break;
                    }
                    continue;
                };
                let params = req.get("params").cloned().unwrap_or_else(|| json!({}));
                let resp = match dispatch(method, params) {
                    Ok(result) => json!({
                        "id": id,
                        "ok": true,
                        "result": result,
                    }),
                    Err(err) => json!({
                        "id": id,
                        "ok": false,
                        "error": {
                            "code": err.code,
                            "message": err.message,
                        }
                    }),
                };
                if write_json_line(&mut writer, &resp).is_err() {
                    break;
                }
            }
            Err(err) => {
                let _ = writeln!(io::stderr(), "stdin read error: {err}");
                break;
            }
        }
    }
    ExitCode::SUCCESS
}

fn run_call(args: &[String]) -> ExitCode {
    if args.is_empty() {
        let err = json!({"code": "InvalidArgs", "message": "usage: call <method> [--params-json <json>]"});
        let _ = writeln!(io::stderr(), "{err}");
        return ExitCode::FAILURE;
    }
    let method = &args[0];
    let mut params_json: Option<String> = None;
    let mut i = 1;
    while i < args.len() {
        if args[i] == "--params-json" {
            if i + 1 >= args.len() {
                let err =
                    json!({"code": "InvalidArgs", "message": "missing value for --params-json"});
                let _ = writeln!(io::stderr(), "{err}");
                return ExitCode::FAILURE;
            }
            params_json = Some(args[i + 1].clone());
            i += 2;
        } else {
            let err = json!({"code": "InvalidArgs", "message": format!("unexpected argument: {}", args[i])});
            let _ = writeln!(io::stderr(), "{err}");
            return ExitCode::FAILURE;
        }
    }

    let raw_params = match params_json {
        Some(s) => s,
        None => {
            let mut buf = String::new();
            if let Err(err) = io::stdin().read_to_string(&mut buf) {
                let _ = writeln!(
                    io::stderr(),
                    "{}",
                    json!({"code": "IoError", "message": err.to_string()})
                );
                return ExitCode::FAILURE;
            }
            buf
        }
    };
    let params: Value = if raw_params.trim().is_empty() {
        json!({})
    } else {
        match serde_json::from_str(&raw_params) {
            Ok(v) => v,
            Err(err) => {
                let _ = writeln!(
                    io::stderr(),
                    "{}",
                    json!({"code": "InvalidJson", "message": err.to_string()})
                );
                return ExitCode::FAILURE;
            }
        }
    };

    match dispatch(method, params) {
        Ok(result) => {
            let mut stdout = io::stdout().lock();
            if write_json_line(&mut stdout, &result).is_err() {
                return ExitCode::FAILURE;
            }
            ExitCode::SUCCESS
        }
        Err(RpcError { code, message }) => {
            let _ = writeln!(
                io::stderr(),
                "{}",
                json!({"code": code, "message": message})
            );
            ExitCode::FAILURE
        }
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let Some(cmd) = args.first().map(String::as_str) else {
        let _ = writeln!(
            io::stderr(),
            "usage: omnisearch-core <serve-stdio|call <method> [--params-json <json>]|version|methods>"
        );
        return ExitCode::FAILURE;
    };

    match cmd {
        "serve-stdio" => serve_stdio(),
        "call" => run_call(&args[1..]),
        "version" => {
            let mut stdout = io::stdout().lock();
            let _ = write_json_line(
                &mut stdout,
                &json!({"name": "omnisearch-core", "version": VERSION}),
            );
            ExitCode::SUCCESS
        }
        "methods" => {
            let mut stdout = io::stdout().lock();
            let _ = write_json_line(&mut stdout, &json!({"methods": METHODS}));
            ExitCode::SUCCESS
        }
        other => {
            let _ = writeln!(
                io::stderr(),
                "{}",
                json!({"code": "UnknownCommand", "message": format!("unknown subcommand: {other}")})
            );
            ExitCode::FAILURE
        }
    }
}
