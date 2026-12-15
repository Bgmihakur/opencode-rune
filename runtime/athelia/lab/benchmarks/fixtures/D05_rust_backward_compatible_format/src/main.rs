use std::env;

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.iter().any(|a| a == "--help") {
        println!("usage: tool [--format json|csv] [--legacy] NAME");
        return;
    }
    let legacy = args.iter().any(|a| a == "--legacy");
    let mut format = String::from("json");
    let mut name: Option<String> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--format" => {
                i += 1;
                if i < args.len() {
                    format = args[i].clone();
                }
            }
            "--legacy" => {}
            other => name = Some(other.to_string()),
        }
        i += 1;
    }
    let name = match name {
        Some(n) => n,
        None => {
            eprintln!("missing name");
            std::process::exit(2);
        }
    };
    if format == "json" {
        if legacy {
            println!("{{\"name\":\"{}\",\"legacy\":true}}", name);
        } else {
            println!("{{\"name\":\"{}\",\"format\":\"json\"}}", name);
        }
    } else {
        eprintln!("unsupported format");
        std::process::exit(2);
    }
}
