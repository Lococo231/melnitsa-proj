#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod analysis_tools;
mod app;
mod charts;
mod config;
mod cuts;
mod database;
mod editor;
mod files;
mod formulas;
mod help;
mod legacy;
mod model;
mod report;
mod timeline;

use anyhow::{Result, ensure};
use std::ffi::OsString;
use std::path::Path;
use std::sync::atomic::AtomicBool;

fn simulate(presets: &[OsString]) -> Result<()> {
    ensure!(
        presets.len() <= 2,
        "Использование: melnitsa --simulate [пресет.json] [продолжение.json]"
    );
    let input = presets.first().map_or_else(
        || Ok(config::Config::default()),
        |p| files::read_preset(Path::new(p)),
    )?;
    let cancel = AtomicBool::new(false);
    let first = timeline::simulate(&input, None, &cancel)?;
    let segment = if let Some(path) = presets.get(1) {
        let input = files::read_preset(Path::new(path))?;
        timeline::simulate(&input, Some(&first), &cancel)?
    } else {
        first
    };
    serde_json::to_writer(std::io::stdout().lock(), &segment)?;
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.first().is_some_and(|s| s == "--simulate") {
        return simulate(&args[1..]);
    }
    let opts = eframe::NativeOptions {
        viewport: eframe::egui::ViewportBuilder::default()
            .with_inner_size([1250., 830.])
            .with_min_inner_size([700., 500.]),
        ..Default::default()
    };
    if let Err(error) = eframe::run_native(
        "Цементная мельница",
        opts,
        Box::new(|cc| Ok(Box::new(app::App::new(cc)))),
    ) {
        let error = error.to_string();
        rfd::MessageDialog::new()
            .set_title("Не удалось открыть приложение")
            .set_description(&error)
            .set_level(rfd::MessageLevel::Error)
            .show();
        anyhow::bail!("{error}");
    }
    Ok(())
}
