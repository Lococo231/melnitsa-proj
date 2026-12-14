use crate::config::Config;
use crate::files::{self, Journal, Sheet, SourceBook};
use anyhow::{Context, Result, ensure};
use postgres::{Client, NoTls, Transaction, config::Host};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::Path;
use std::time::Duration;

pub const DEFAULT_DSN: &str = "host=127.0.0.1 port=5433 dbname=melnitsa user=melnitsa";

#[derive(Clone)]
pub struct Connection {
    pub dsn: String,
    pub password: String,
}
impl Default for Connection {
    fn default() -> Self {
        Self {
            dsn: std::env::var("MELNITSA_DATABASE_URL")
                .or_else(|_| std::env::var("MELNITSA_DSN"))
                .unwrap_or_else(|_| DEFAULT_DSN.into()),
            password: std::env::var("PGPASSWORD").unwrap_or_default(),
        }
    }
}
impl Connection {
    pub fn open(&self) -> Result<Client> {
        let mut connection: postgres::Config = self
            .dsn
            .parse()
            .map_err(|_| anyhow::anyhow!("Проверьте параметры PostgreSQL"))?;
        ensure!(!connection.get_hosts().is_empty() && connection.get_hostaddrs().iter().all(std::net::IpAddr::is_loopback) && connection.get_hosts().iter().all(|host|
            matches!(host, Host::Tcp(name) if name.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback()))),
            "Для PostgreSQL укажите loopback-адрес 127.0.0.1 или ::1");
        connection.connect_timeout(Duration::from_secs(5));
        if !self.password.is_empty() {
            connection.password(&self.password);
        }
        let mut db = connection
            .connect(NoTls)
            .context("Не удалось подключиться к PostgreSQL")?;
        db.batch_execute("SET statement_timeout = '30s'")?;
        Ok(db)
    }
}

pub fn init(db: &mut Client) -> Result<()> {
    db.batch_execute(include_str!("../scripts/rust_schema.sql"))?;
    db.batch_execute(
        "CREATE TABLE IF NOT EXISTS melnitsa.rust_journals (
        name text PRIMARY KEY, journal jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
    )",
    )?;
    Ok(())
}

#[derive(Clone, Debug)]
pub struct Entry {
    pub kind: &'static str,
    pub key: String,
    pub label: String,
}

pub fn catalog(db: &mut Client) -> Result<Vec<Entry>> {
    let mut list = Vec::new();
    for row in db.query(
        "SELECT name FROM melnitsa.presets ORDER BY name LIMIT 500",
        &[],
    )? {
        let name: String = row.get(0);
        list.push(Entry {
            kind: "Пресет мельницы",
            key: name.clone(),
            label: name,
        });
    }
    for row in db.query(
        "SELECT id, archive, entry FROM melnitsa.workbooks ORDER BY id DESC LIMIT 500",
        &[],
    )? {
        let id: i64 = row.get(0);
        let source: String = row.get(1);
        let entry: String = row.get(2);
        list.push(Entry {
            kind: "Книга Excel",
            key: id.to_string(),
            label: if source.is_empty() || source == entry {
                entry
            } else {
                format!("{source} / {entry}")
            },
        });
    }
    for row in db.query(
        "SELECT name FROM melnitsa.rust_journals ORDER BY updated_at DESC LIMIT 500",
        &[],
    )? {
        let name: String = row.get(0);
        list.push(Entry {
            kind: "Журнал Rust",
            key: name.clone(),
            label: name,
        });
    }
    for row in db.query(
        "SELECT series_id::text, min(mill), count(*) FROM melnitsa.simulation_segments
                         GROUP BY series_id ORDER BY max(created_at) DESC LIMIT 500",
        &[],
    )? {
        let series: String = row.get(0);
        let mill: String = row.get(1);
        let count: i64 = row.get(2);
        list.push(Entry {
            kind: "Журнал Python",
            label: format!("{mill} · {count} отрезков · {series}"),
            key: series,
        });
    }
    for row in db.query("SELECT digest, mill, source FROM melnitsa.production_journals ORDER BY created_at DESC LIMIT 500", &[])? {
        list.push(Entry { kind: "Производственный CSV", key: row.get(0),
            label: format!("{} · {}", row.get::<_, String>(1), row.get::<_, String>(2)) });
    }
    for row in db.query(
        "SELECT kind, name FROM melnitsa.component_presets ORDER BY kind, name LIMIT 500",
        &[],
    )? {
        let kind: String = row.get(0);
        list.push(Entry {
            kind: if kind == "clinker" {
                "Пресет клинкера"
            } else {
                "Пресет тел"
            },
            key: row.get(1),
            label: row.get(1),
        });
    }
    Ok(list)
}

pub enum Contents {
    Preset(Box<Config>),
    Workbook(i64, Vec<Sheet>),
    Journal(Journal),
    Table(Sheet),
    Clinker(Value),
    Media(Value),
}
pub fn load(db: &mut Client, entry: &Entry) -> Result<Contents> {
    Ok(match entry.kind {
        "Пресет мельницы" => Contents::Preset(Box::new(files::preset(
            db.query_one(
                "SELECT config FROM melnitsa.presets WHERE name=$1",
                &[&entry.key],
            )?
            .get(0),
        )?)),
        "Книга Excel" => {
            let id: i64 = entry.key.parse()?;
            let sheets = db.query("SELECT title, visibility, rows FROM melnitsa.workbook_sheets WHERE workbook_id=$1 ORDER BY position", &[&id])?
                .into_iter().map(|row| Ok(Sheet { title: row.get(0), visibility: row.get(1), cells: serde_json::from_value(row.get(2))? }))
                .collect::<Result<Vec<_>>>()?;
            Contents::Workbook(id, sheets)
        }
        "Журнал Rust" => {
            let journal: Journal = serde_json::from_value(
                db.query_one(
                    "SELECT journal FROM melnitsa.rust_journals WHERE name=$1",
                    &[&entry.key],
                )?
                .get(0),
            )?;
            journal.validate()?;
            Contents::Journal(journal)
        }
        "Журнал Python" => {
            let rows = db.query("SELECT segment FROM melnitsa.simulation_segments WHERE series_id=$1::text::uuid ORDER BY segment_no", &[&entry.key])?;
            let mut series = Vec::with_capacity(rows.len());
            for row in rows {
                series.push(crate::legacy::segment(row.get(0), series.last())?);
            }
            ensure!(!series.is_empty(), "Серия Python не найдена");
            let journal = Journal {
                series: vec![series],
                active: Some(0),
                ..Journal::default()
            };
            journal.validate()?;
            Contents::Journal(journal)
        }
        "Пресет клинкера" | "Пресет тел" => {
            let kind = if entry.kind == "Пресет клинкера" {
                "clinker"
            } else {
                "media"
            };
            let data = db
                .query_one(
                    "SELECT data FROM melnitsa.component_presets WHERE kind=$1 AND name=$2",
                    &[&kind, &entry.key],
                )?
                .get(0);
            if kind == "clinker" {
                Contents::Clinker(data)
            } else {
                Contents::Media(data)
            }
        }
        _ => {
            let data: Vec<Value> = serde_json::from_value(
                db.query_one(
                    "SELECT rows FROM melnitsa.production_journals WHERE digest=$1",
                    &[&entry.key],
                )?
                .get(0),
            )?;
            let headers = [
                "period",
                "production_t",
                "start_media_t",
                "reload_t",
                "end_media_t",
                "removed_media_t",
                "loss_t",
                "gmcr_g_t",
            ];
            let cells = std::iter::once(headers.iter().map(|key| json!(key)).collect())
                .chain(
                    data.into_iter()
                        .map(|r| headers.iter().map(|key| r[*key].clone()).collect()),
                )
                .collect();
            Contents::Table(Sheet {
                title: entry.label.clone(),
                visibility: "visible".into(),
                cells,
            })
        }
    })
}

pub fn original(db: &mut Client, id: i64, path: &Path) -> Result<()> {
    let data: Vec<u8> = db
        .query_one("SELECT content FROM melnitsa.workbooks WHERE id=$1", &[&id])?
        .get(0);
    files::atomic_output(path, |mut out| {
        std::io::Write::write_all(&mut out, &data)?;
        Ok(())
    })
}
pub fn save_preset(db: &mut Client, name: &str, cfg: &Config) -> Result<()> {
    cfg.validate()?;
    cfg.validate_events(&cfg.events(), f64::INFINITY)?;
    let value = serde_json::to_value(cfg)?;
    files::preset(value.clone())?;
    let rows = db.execute(
        "INSERT INTO melnitsa.presets (name, config) VALUES ($1,$2)
                ON CONFLICT (name) DO NOTHING",
        &[&name, &value],
    )?;
    ensure!(rows == 1, "Пресет с таким именем уже существует");
    Ok(())
}

pub fn sync_journal(connection: &Connection, journal: &Journal) -> Result<()> {
    let mut db = connection.open()?;
    init(&mut db)?;
    let value = serde_json::to_value(journal)?;
    let name = format!("Архив Rust · {}", journal.archive_id);
    // A synchronized copy can only be extended. A stale or diverging workstation keeps its local journal.
    let rows = db.execute(
        "INSERT INTO melnitsa.rust_journals AS old (name,journal) VALUES ($1,$2)
         ON CONFLICT (name) DO UPDATE SET journal=EXCLUDED.journal, updated_at=now()
         WHERE NOT EXISTS (
             SELECT 1 FROM jsonb_array_elements(old.journal->'series') WITH ORDINALITY AS series(segments, i)
             CROSS JOIN LATERAL jsonb_array_elements(series.segments) WITH ORDINALITY AS segment(snapshot, j)
             WHERE (EXCLUDED.journal->'series'->(series.i::int - 1)->(segment.j::int - 1))
                 IS DISTINCT FROM segment.snapshot
         )", &[&name, &value])?;
    ensure!(
        rows == 1,
        "В PostgreSQL уже есть более полная или отличающаяся история для этого архива"
    );
    Ok(())
}
pub fn save_journal(db: &mut Client, name: &str, journal: &Journal) -> Result<()> {
    let value = serde_json::to_value(journal)?;
    let rows = db.execute("INSERT INTO melnitsa.rust_journals (name,journal) VALUES ($1,$2) ON CONFLICT (name) DO NOTHING", &[&name, &value])?;
    ensure!(rows == 1, "Архив с таким именем уже существует");
    Ok(())
}
pub fn save_component(
    db: &mut Client,
    kind: &str,
    name: &str,
    data: &Value,
    id: i64,
    sheet: i32,
    ranges: &[String],
) -> Result<()> {
    let source = db.query("SELECT position FROM melnitsa.workbook_sheets WHERE workbook_id=$1 ORDER BY position OFFSET $2 LIMIT 1", &[&id, &i64::from(sheet)])?;
    let position: i32 = source.first().context("Лист не найден")?.get(0);
    let rows = db.execute("INSERT INTO melnitsa.component_presets (kind,name,data,workbook_id,sheet_position,ranges) VALUES ($1,$2,$3,$4,$5,$6)
        ON CONFLICT (kind,name) DO NOTHING",
        &[&kind, &name, &data, &id, &position, &ranges])?;
    ensure!(rows == 1, "Компонент с таким именем уже существует");
    Ok(())
}
pub fn import(db: &mut Client, books: &[SourceBook]) -> Result<usize> {
    let mut tx = db.transaction()?;
    let mut imported = 0;
    for book in books {
        imported += usize::from(store_book(&mut tx, book)?);
    }
    tx.commit()?;
    Ok(imported)
}
fn store_book(tx: &mut Transaction<'_>, book: &SourceBook) -> Result<bool> {
    let digest = format!("{:x}", Sha256::digest(&book.bytes));
    let Some(row) = tx.query_opt(
        "INSERT INTO melnitsa.workbooks (archive,entry,digest,content)
        VALUES ($1,$2,$3,$4) ON CONFLICT (archive,entry,digest) DO NOTHING RETURNING id",
        &[&book.archive, &book.entry, &digest, &book.bytes],
    )?
    else {
        return Ok(false);
    };
    let id: i64 = row.get(0);
    for (i, sheet) in book.sheets.iter().enumerate() {
        let rows = serde_json::to_value(&sheet.cells)?;
        let rows_count = sheet.cells.len() as i32;
        let width = sheet.cells.iter().map(Vec::len).max().unwrap_or_default() as i32;
        ensure!(
            serde_json::to_vec(&rows)?.len() <= 50 * 1024 * 1024,
            "Лист превышает предел PostgreSQL"
        );
        tx.execute("INSERT INTO melnitsa.workbook_sheets (workbook_id,position,title,visibility,row_count,column_count,rows)
                    VALUES ($1,$2,$3,$4,$5,$6,$7)", &[&id,&(i as i32),&sheet.title,&sheet.visibility,&rows_count,&width,&rows])?;
    }
    Ok(true)
}

pub fn save_history(db: &mut Client, mill: &str, source: &str, data: &[Value]) -> Result<()> {
    let rows = serde_json::to_value(data)?;
    let digest = format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&json!([mill, source, &rows]))?)
    );
    db.execute(
        "INSERT INTO melnitsa.production_journals (digest,mill,source,rows) VALUES ($1,$2,$3,$4)
        ON CONFLICT (digest) DO NOTHING",
        &[&digest, &mill, &source, &rows],
    )?;
    Ok(())
}
