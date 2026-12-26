//! Offline Chinese embeddings. The cache is an optimization, never a visibility index.
use crate::{Error, Result};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD as B64, Engine};
use rusqlite::{params, Connection};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs,
    io::{Cursor, Read},
    path::Path,
};

pub(crate) const MIN_SCORE: u8 = 55;
const RANKER: &str = "profile-cosine-max-clauses-v1";

pub struct Model {
    pub(crate) id: String,
    dim: usize,
    longest: usize,
    vectors: HashMap<String, Vec<i8>>,
}

pub(crate) fn unavailable() -> Error {
    Error::new("SEMANTIC_UNAVAILABLE")
}

impl Model {
    pub fn load(dir: &Path) -> Option<Self> {
        let file = fs::File::open(dir.join("vectors.bin")).ok()?;
        let mut data = Vec::new();
        if file.metadata().ok()?.len() > 256 * 1024 * 1024 {
            return None;
        }
        file.take(256 * 1024 * 1024 + 1)
            .read_to_end(&mut data)
            .ok()?;
        let id = format!("{}:{}", RANKER, B64.encode(Sha256::digest(&data)));
        let mut reader = Cursor::new(data.as_slice());
        let mut magic = [0u8; 8];
        reader.read_exact(&mut magic).ok()?;
        if &magic != b"OPAEMB01" {
            return None;
        }
        let read_number = |reader: &mut Cursor<&[u8]>| {
            let mut bytes = [0; 4];
            reader.read_exact(&mut bytes).ok()?;
            Some(u32::from_le_bytes(bytes) as usize)
        };
        let dim = read_number(&mut reader)?;
        let count = read_number(&mut reader)?;
        if !(1..=2048).contains(&dim)
            || !(1..=1_000_000).contains(&count)
            || count.checked_mul(dim + 3)? > data.len()
        {
            return None;
        }
        let mut vectors = HashMap::with_capacity(count);
        let mut longest = 0;
        for _ in 0..count {
            let mut len = [0; 2];
            reader.read_exact(&mut len).ok()?;
            let mut word = vec![0; u16::from_le_bytes(len) as usize];
            reader.read_exact(&mut word).ok()?;
            let word = String::from_utf8(word).ok()?;
            let chars = word.chars().count();
            if !(1..=128).contains(&chars) {
                return None;
            }
            longest = longest.max(chars);
            let mut vec = vec![0; dim];
            reader.read_exact(&mut vec).ok()?;
            if vectors
                .insert(word, vec.into_iter().map(|x| x as i8).collect())
                .is_some()
            {
                return None;
            }
        }
        if reader.position() != data.len() as u64 {
            return None;
        }
        Some(Self {
            id,
            dim,
            longest,
            vectors,
        })
    }

    pub(crate) fn embed(&self, text: &str) -> Vec<f32> {
        let text = text.to_lowercase();
        let mut sum = vec![0.0f32; self.dim];
        // Remove only conversational prefixes, leaving domain terms intact inside the request.
        let mut remaining = text.trim();
        while let Some(prefix) = [
            "请问",
            "我想找",
            "我需要",
            "有没有人",
            "谁可以",
            "谁能提供",
            "谁负责",
            "谁能",
            "请帮我",
            "帮我",
            "一个",
        ]
        .into_iter()
        .find(|p| remaining.starts_with(p))
        {
            remaining = remaining[prefix.len()..].trim_start();
        }
        while !remaining.is_empty() {
            let ch = remaining.chars().next().unwrap();
            if !ch.is_alphanumeric() {
                remaining = &remaining[ch.len_utf8()..];
                continue;
            }
            let mut end = remaining
                .char_indices()
                .take_while(|(_, c)| c.is_alphanumeric())
                .take(self.longest)
                .last()
                .map(|(i, c)| i + c.len_utf8())
                .unwrap();
            while end > 0 {
                if let Some(vector) = self.vectors.get(&remaining[..end]) {
                    for (sum, term) in sum.iter_mut().zip(vector) {
                        *sum += *term as f32;
                    }
                    break;
                }
                end -= remaining[..end].chars().next_back().unwrap().len_utf8();
            }
            remaining = &remaining[end.max(ch.len_utf8())..];
        }
        let norm = sum.iter().map(|v| v * v).sum::<f32>().sqrt().max(1.0);
        for val in &mut sum {
            *val /= norm;
        }
        sum
    }
}

fn indexed_text(display: &str, description: &str, skills: &str) -> Result<Vec<String>> {
    let skills: Vec<Value> = serde_json::from_str(skills).map_err(|_| unavailable())?;
    let mut terms = vec![display.trim().to_owned(), description.trim().to_owned()];
    let mut names = vec![];
    let mut examples = vec![];
    for skill in &skills {
        for field in ["name", "description"] {
            if let Some(value) = skill[field].as_str() {
                terms.push(value.trim().to_owned());
            }
        }
        if let Some(name) = skill["name"].as_str().filter(|v| !v.trim().is_empty()) {
            names.push(name.trim());
        }
        for tag in skill["tags"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            terms.push(tag.trim().to_owned());
        }
        for example in skill["examples"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            if !example.trim().is_empty() {
                examples.push(example.trim().to_owned());
            }
        }
    }
    if examples.is_empty() {
        if names.is_empty() && !description.trim().is_empty() {
            examples.push(format!("谁负责{}？", description.trim()));
        }
        examples.extend(names.into_iter().map(|name| format!("谁能提供{name}？")));
    }
    terms.extend(examples);
    // Distinct clauses often describe independent abilities. Keep each clause as well
    // as its full field so that unrelated responsibilities do not dilute a good match.
    let clauses: Vec<String> = terms
        .iter()
        .flat_map(|field| field.split(['，', '；', '。', ',', ';', '\n']))
        .map(str::trim)
        .filter(|clause| clause.chars().count() >= 2)
        .map(str::to_owned)
        .collect();
    terms.extend(clauses);
    terms.retain(|v| !v.is_empty());
    terms.sort();
    terms.dedup();
    Ok(terms)
}

impl Model {
    fn encode(&self, display: &str, description: &str, skills: &str) -> Result<Vec<u8>> {
        let terms = indexed_text(display, description, skills)?;
        let mut bytes = Vec::new();
        bytes
            .try_reserve_exact(terms.len() * self.dim * 4)
            .map_err(|_| unavailable())?;
        for text in terms {
            for value in self.embed(&text) {
                bytes.extend_from_slice(&value.to_le_bytes());
            }
        }
        Ok(bytes)
    }

    fn cached_score(&self, query: &[f32], data: &[u8]) -> Option<f32> {
        if data.is_empty() || !data.len().is_multiple_of(4 * self.dim) {
            return None;
        }
        let mut best = 0f32;
        for vector in data.chunks_exact(4 * self.dim) {
            let dot = vector
                .chunks_exact(4)
                .zip(query)
                .map(|(v, q)| f32::from_le_bytes(v.try_into().unwrap()) * q)
                .sum::<f32>();
            if !dot.is_finite() {
                return None;
            }
            best = best.max(dot);
        }
        Some(best)
    }

    pub(crate) fn score(
        &self,
        query: &[f32],
        cache: Option<&[u8]>,
        display: &str,
        description: &str,
        skills: &str,
    ) -> Result<u8> {
        let best = match cache.and_then(|bytes| self.cached_score(query, bytes)) {
            Some(score) => score,
            None => {
                // Score one clause at a time. A request need not allocate the
                // full index for a large or not-yet-indexed profile.
                let mut best = 0f32;
                for text in indexed_text(display, description, skills)? {
                    let dot = self
                        .embed(&text)
                        .into_iter()
                        .zip(query)
                        .map(|(v, q)| v * q)
                        .sum::<f32>();
                    best = best.max(dot);
                }
                best
            }
        };
        Ok((best.clamp(0.0, 1.0) * 100.0).round() as u8)
    }
}

pub(crate) fn init(db: &Connection) -> Result<()> {
    db.execute_batch(
        "CREATE TABLE IF NOT EXISTS profile_vectors(
            name TEXT NOT NULL REFERENCES profiles(name) ON DELETE CASCADE,
            model TEXT NOT NULL, revision TEXT NOT NULL, vector BLOB NOT NULL,
            PRIMARY KEY(name, model)
        );
        CREATE TRIGGER IF NOT EXISTS invalidate_profile_vector
            AFTER UPDATE ON profiles
            WHEN NEW.semantic=0 OR NEW.revision<>OLD.revision
            BEGIN DELETE FROM profile_vectors WHERE name=OLD.name; END;",
    )?;
    Ok(())
}

struct Job {
    name: String,
    agent: String,
    generation: String,
    revision: String,
    display: String,
    description: String,
    skills: String,
}

impl Job {
    // Encoding runs outside a write transaction. A delayed job may never revive
    // an old generation, a deleted profile, or one that opted out in the meantime.
    fn publish(&self, db: &Connection, model: &Model) -> Result<usize> {
        let data = model.encode(&self.display, &self.description, &self.skills)?;
        Ok(db.execute(
            "INSERT INTO profile_vectors(name, model, revision, vector)
             SELECT p.name, ?1, p.revision, ?2 FROM profiles p
             JOIN agents a ON a.name=p.agent JOIN users u ON u.username=a.username
             WHERE p.name=?3 AND p.agent=?4 AND u.generation=?5 AND p.revision=?6 AND p.semantic=1
             ON CONFLICT(name, model) DO UPDATE SET revision=excluded.revision, vector=excluded.vector",
            params![model.id, data, self.name, self.agent, self.generation, self.revision],
        )?)
    }
}

fn pending(db: &Connection, model: &Model) -> Result<Vec<Job>> {
    let mut stmt = db.prepare_cached(
        "SELECT p.name, p.agent, u.generation, p.revision, p.display, p.description, p.skills
         FROM profiles p JOIN agents a ON a.name=p.agent JOIN users u ON u.username=a.username
         LEFT JOIN profile_vectors v ON v.name=p.name AND v.model=?1 AND v.revision=p.revision
         WHERE p.semantic=1 AND v.name IS NULL LIMIT 32",
    )?;
    let jobs = stmt.query_map([&model.id], |r| {
        Ok(Job {
            name: r.get(0)?,
            agent: r.get(1)?,
            generation: r.get(2)?,
            revision: r.get(3)?,
            display: r.get(4)?,
            description: r.get(5)?,
            skills: r.get(6)?,
        })
    })?;
    Ok(jobs.collect::<rusqlite::Result<Vec<_>>>()?)
}

/// Called periodically on a separate SQLite connection, without an outer transaction.
pub fn index_batch(db: &Connection, model: &Model) -> Result<usize> {
    let jobs = pending(db, model)?;
    for job in &jobs {
        job.publish(db, model)?;
    }
    Ok(jobs.len())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn load() -> Model {
        Model::load(&Path::new(env!("CARGO_MANIFEST_DIR")).join("models/zh-static-v1")).unwrap()
    }

    #[test]
    fn rank_display_clauses_and_paraphrases_identically_before_and_after_indexing() {
        let model = load();
        let score = |query, display, description| {
            let q = model.embed(query);
            let cached = model.encode(display, description, "[]").unwrap();
            let s = model.score(&q, None, display, description, "[]").unwrap();
            assert_eq!(
                model
                    .score(&q, Some(&[0]), display, description, "[]")
                    .unwrap(),
                s
            );
            assert_eq!(
                model
                    .score(&q, Some(&cached), display, description, "[]")
                    .unwrap(),
                s
            );
            s
        };
        assert!(score("谁能总结讨论要点", "", "整理会议纪要") >= MIN_SCORE);
        assert!(score("谁能总结讨论要点", "", "财务报销") < MIN_SCORE);
        assert!(score("修复故障", "", "整理会议纪要") < MIN_SCORE);
        assert_eq!(score("安排会议", "", "统筹项目进度，安排会议"), 100);
        assert_eq!(score("安排会议", "安排会议", "财务报销"), 100);
        assert_eq!(score("？", "安排会议", "财务报销"), 0);
    }

    #[test]
    fn old_jobs_never_republish_changed_or_disabled_profiles() {
        let model = load();
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch("
            PRAGMA foreign_keys=ON;
            CREATE TABLE users(username,generation);
            CREATE TABLE agents(name,username);
            CREATE TABLE profiles(name TEXT PRIMARY KEY,agent,revision,display,description,skills,semantic);
            INSERT INTO users VALUES ('u','g');
            INSERT INTO agents VALUES ('a','u');
            INSERT INTO profiles VALUES ('p','a','v1','秘书','安排会议','[]',1);
        ").unwrap();
        init(&db).unwrap();
        let job = pending(&db, &model).unwrap().pop().unwrap();
        assert_eq!(index_batch(&db, &model).unwrap(), 1);
        assert_eq!(index_batch(&db, &model).unwrap(), 0);
        db.execute(
            "UPDATE profiles SET revision='v2',description='财务报销'",
            [],
        )
        .unwrap();
        assert_eq!(job.publish(&db, &model).unwrap(), 0);
        let job = pending(&db, &model).unwrap().pop().unwrap();
        assert_eq!(job.publish(&db, &model).unwrap(), 1);
        db.execute("UPDATE profiles SET semantic=0", []).unwrap();
        assert_eq!(job.publish(&db, &model).unwrap(), 0);
        assert_eq!(index_batch(&db, &model).unwrap(), 0);
        assert_eq!(
            db.query_row("SELECT count(*) FROM profile_vectors", [], |r| r
                .get::<_, i32>(0))
                .unwrap(),
            0
        );
    }
}
