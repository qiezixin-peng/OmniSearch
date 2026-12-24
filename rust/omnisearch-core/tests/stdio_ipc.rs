use std::io::{BufRead, BufReader, Cursor, Write};
use std::process::{Command, Stdio};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use serde_json::{json, Value};
use zip::write::SimpleFileOptions;
use zip::ZipWriter;

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_omnisearch-core")
}

fn make_traversal_zip_b64() -> String {
    let mut buf = Cursor::new(Vec::new());
    {
        let mut zw = ZipWriter::new(&mut buf);
        zw.start_file("word/document.xml", SimpleFileOptions::default())
            .unwrap();
        zw.write_all(b"<w:document/>").unwrap();
        zw.start_file("../evil.xml", SimpleFileOptions::default())
            .unwrap();
        zw.write_all(b"<evil/>").unwrap();
        zw.finish().unwrap();
    }
    STANDARD.encode(buf.into_inner())
}

#[test]
fn serve_stdio_survives_invalid_json_and_security_errors() {
    let mut child = Command::new(bin_path())
        .arg("serve-stdio")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn omnisearch-core serve-stdio");

    let mut stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    let mut reader = BufReader::new(stdout);

    let send =
        |stdin: &mut std::process::ChildStdin, reader: &mut BufReader<_>, line: &str| -> Value {
            writeln!(stdin, "{line}").unwrap();
            stdin.flush().unwrap();
            let mut resp = String::new();
            reader.read_line(&mut resp).unwrap();
            serde_json::from_str(resp.trim()).expect("valid JSON line from serve-stdio")
        };

    let r1 = send(
        &mut stdin,
        &mut reader,
        r#"{"id":1,"method":"ping","params":{}}"#,
    );
    assert_eq!(r1["id"], 1);
    assert_eq!(r1["ok"], true);
    assert_eq!(r1["result"]["pong"], true);

    let r2 = send(&mut stdin, &mut reader, "{not valid json");
    assert_eq!(r2["id"], Value::Null);
    assert_eq!(r2["ok"], false);
    assert_eq!(r2["error"]["code"], "InvalidJson");

    let bad_zip = make_traversal_zip_b64();
    let req3 = json!({
        "id": "sec-1",
        "method": "extract_office",
        "params": { "content_base64": bad_zip }
    });
    let r3 = send(&mut stdin, &mut reader, &req3.to_string());
    assert_eq!(r3["id"], "sec-1");
    assert_eq!(r3["ok"], false);
    assert_eq!(r3["error"]["code"], "OfficeSecurityError");

    let r4 = send(
        &mut stdin,
        &mut reader,
        r#"{"id":4,"method":"chunk_text","params":{"text":"你好世界Rust","chunk_size":4,"overlap":1}}"#,
    );
    assert_eq!(r4["id"], 4);
    assert_eq!(r4["ok"], true);
    assert_eq!(r4["result"]["chunks"][0]["text"], "你好世界");
    assert_eq!(r4["result"]["chunks"][1]["start_offset"], 3);
    assert_eq!(r4["result"]["chunks"][1]["text"], "界Rus");

    drop(stdin);
    let status = child.wait().unwrap();
    assert!(status.success());
}

#[test]
fn cli_version_methods_and_call() {
    let ver = Command::new(bin_path()).arg("version").output().unwrap();
    assert!(ver.status.success());
    let ver_json: Value = serde_json::from_slice(&ver.stdout).unwrap();
    assert_eq!(ver_json["name"], "omnisearch-core");

    let methods = Command::new(bin_path()).arg("methods").output().unwrap();
    assert!(methods.status.success());
    let methods_json: Value = serde_json::from_slice(&methods.stdout).unwrap();
    assert_eq!(methods_json["methods"].as_array().unwrap().len(), 29);

    let call = Command::new(bin_path())
        .args([
            "call",
            "sha256_hex",
            "--params-json",
            r#"{"text":"omnisearch"}"#,
        ])
        .output()
        .unwrap();
    assert!(call.status.success());
    let call_json: Value = serde_json::from_slice(&call.stdout).unwrap();
    assert_eq!(
        call_json["hash"],
        "422deb67813de6176a6c3cff8bedffcd95b74608210ad67dee1bb56e46922333"
    );
}
