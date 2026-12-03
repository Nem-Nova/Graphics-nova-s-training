// Tiny CLI: mathcat-cli <Nemeth|UEB> <rules_dir>  (MathML on stdin) -> braille (Unicode) on stdout
use std::io::Read;
fn main() {
    let args: Vec<String> = std::env::args().collect();
    let code = args.get(1).map(|s| s.as_str()).unwrap_or("Nemeth");
    let rules = args.get(2).cloned().unwrap_or_else(|| "Rules".into());
    let mut mathml = String::new();
    std::io::stdin().read_to_string(&mut mathml).unwrap();
    libmathcat::set_rules_dir(rules).expect("rules dir");
    libmathcat::set_preference("BrailleCode".to_string(), code.to_string()).unwrap();
    libmathcat::set_mathml(mathml).expect("bad MathML");
    println!("{}", libmathcat::get_braille("".to_string()).expect("braille"));
}
