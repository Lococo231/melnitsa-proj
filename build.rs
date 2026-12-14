use latex_rust::{Color, Dim, MathFont, PngOptions, latex_to_png};
use std::{env, fs, path::PathBuf};

#[path = "src/formulas.rs"]
mod formulas;

fn main() {
    println!("cargo:rerun-if-changed=src/formulas.rs");
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let font = MathFont::stix_two_math().expect("STIX Two Math");
    let options = PngOptions {
        display: true,
        dpi: Dim::from_i64(288),
        color: Color::rgb(235, 244, 255),
        ..Default::default()
    };
    // Compile the fixed reference at 2×. No TeX engine or external fonts at runtime.
    let mut images = String::from("&[\n");
    for (i, section) in formulas::SECTIONS.iter().enumerate() {
        assert!(
            !section.key.is_empty() && !section.definitions.is_empty() && !section.note.is_empty()
        );
        images.push_str("&[\n");
        for (j, &(caption, source)) in section.equations.iter().enumerate() {
            let png = latex_to_png(source, &font, &options)
                .unwrap_or_else(|e| panic!("{} / {caption}: {e}", section.title));
            let name = format!("eq-{i}-{j}.png");
            fs::write(out.join(&name), png).unwrap();
            images.push_str(&format!("include_bytes!(\"{name}\") as &[u8],\n"));
        }
        images.push_str("],\n");
    }
    images.push(']');
    fs::write(out.join("equations.rs"), images).unwrap();
}
