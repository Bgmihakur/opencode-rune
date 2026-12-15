use std::io::{self, Read};

fn main() {
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).unwrap();
    for line in input.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let parts: Vec<&str> = trimmed.split(',').collect();
        if parts.len() != 4 {
            continue;
        }
        let name = parts[0].trim();
        let qty: i64 = match parts[1].trim().parse() {
            Ok(v) => v,
            Err(_) => continue,
        };
        let unit_cents: i64 = match parts[2].trim().parse() {
            Ok(v) => v,
            Err(_) => continue,
        };
        let discount: i64 = match parts[3].trim().parse() {
            Ok(v) => v,
            Err(_) => continue,
        };
        // BUG: truncates fractional cents instead of rounding half-up.
        let total = (qty * unit_cents * (100 - discount)) / 100;
        println!("{},{}", name, total);
    }
}
