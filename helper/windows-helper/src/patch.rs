use anyhow::{Context, Result, ensure};
use md5::{Digest, Md5};
use serde_json::Value;
use std::{
    collections::{HashMap, HashSet},
    fs::File,
    io::{self, BufRead, BufReader},
    path::Path,
};

pub const MANIFEST: &str = "Persistent_Store/ss_win.mani";
pub const SERVER: &str = "https://xtlr.genermanium.top/patch";
pub const BUNDLES: &str = "Patch_Store/AssetBundles";

#[derive(Clone, Debug)]
pub struct Bundle {
    pub name: String,
    pub md5: String,
    pub size: u64,
}

pub fn valid_name(name: &str) -> bool {
    let Some(stem) = name.strip_suffix(".unity3d") else {
        return false;
    };
    let upper = stem.to_ascii_uppercase();
    !stem.is_empty()
        && name.len() <= 255
        && stem
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
        && !matches!(upper.as_str(), "CON" | "NUL" | "AUX" | "PRN")
        && !(upper.len() == 4
            && (upper.starts_with("COM") || upper.starts_with("LPT"))
            && upper.as_bytes()[3].is_ascii_digit())
}

pub fn hex_id(s: &str, len: usize) -> bool {
    s.len() == len
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub fn hash(path: &Path) -> Result<Option<String>> {
    let mut input = match File::open(path) {
        Ok(f) => f,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(err).with_context(|| path.display().to_string()),
    };
    let mut md5 = Md5::new();
    io::copy(&mut input, &mut md5)?;
    Ok(Some(format!("{:x}", md5.finalize())))
}

impl Bundle {
    pub fn matches(&self, path: &Path) -> Result<bool> {
        Ok(path.is_file()
            && path.metadata()?.len() == self.size
            && hash(path)?.as_ref() == Some(&self.md5))
    }
}

#[derive(Clone, Debug)]
pub struct Patch {
    pub release: String,
    pub cn: u64,
    pub client: String,
    pub files: Vec<Bundle>,
}

impl Patch {
    pub fn parse(versions: &str, manifest: &str) -> Result<Self> {
        let json: Value = serde_json::from_str(versions).context("版本信息不是有效的 JSON")?;
        let release = json["release_version"].as_str().context("缺少补丁版本")?;
        let cn = json["platforms"]["windows"]["cn"]
            .as_u64()
            .context("缺少 Windows 国服版本")?;
        let mut lines = manifest.trim_start_matches('\u{feff}').lines();
        ensure!(
            cn > 0
                && !release.is_empty()
                && release.bytes().all(|b| b.is_ascii_digit())
                && lines.next() == Some(format!("$RES_VER:{release}").as_str()),
            "补丁版本与清单不符，请稍后重新检查"
        );
        let client = lines
            .next()
            .and_then(|s| s.strip_prefix("$CLIENT_VER:"))
            .filter(|s| !s.trim().is_empty())
            .context("清单缺少客户端版本")?;
        let mut names = HashSet::new();
        let mut sizes = HashMap::new();
        let mut files = Vec::new();
        for line in lines.filter(|s| !s.trim().is_empty() && !s.starts_with('$')) {
            let mut fields = line.split('|');
            let name = fields.next().unwrap();
            let md5 = fields.next().context("缺少 MD5")?;
            let size: u64 = fields.next().context("缺少资源大小")?.parse()?;
            ensure!(
                valid_name(name)
                    && names.insert(name.to_ascii_lowercase())
                    && hex_id(md5, 32)
                    && (1..=1 << 30).contains(&size)
                    && *sizes.entry(md5).or_insert(size) == size,
                "清单包含无效或重复的资源 · {name}"
            );
            files.push(Bundle {
                name: name.into(),
                md5: md5.into(),
                size,
            });
        }
        ensure!(!files.is_empty(), "补丁清单为空");
        Ok(Self {
            release: release.into(),
            cn,
            client: client.into(),
            files,
        })
    }

    pub fn check_game(&self, root: &Path) -> Result<()> {
        ensure!(
            root.join(crate::discovery::EXE).is_file(),
            "目录中没有 xtlr.exe"
        );
        let (cn, client) = game_version(root)?;
        ensure!(
            cn == self.cn && client == self.client,
            "补丁需要国服 {}、客户端 {}。请更新游戏或等待匹配的补丁。",
            self.cn,
            self.client
        );
        Ok(())
    }
}

pub fn game_version(root: &Path) -> Result<(u64, String)> {
    let mut lines = BufReader::new(
        File::open(root.join(MANIFEST)).context("未找到国服清单，请启动游戏完成资源更新后退出")?,
    )
    .lines();
    let first = lines.next().context("国服清单为空")??;
    let second = lines.next().context("国服清单不完整")??;
    let cn = first
        .trim_start_matches('\u{feff}')
        .strip_prefix("$RES_VER:")
        .context("国服资源版本异常")?
        .parse()?;
    let client = second
        .strip_prefix("$CLIENT_VER:")
        .context("客户端版本异常")?;
    Ok((cn, client.into()))
}

#[cfg(test)]
pub const VERSIONS: &str =
    r#"{"release_version":"42","platforms":{"windows":{"cn":123},"android":{"cn":124}}}"#;
#[cfg(test)]
pub const MANI: &str =
    "$RES_VER:42\r\n$CLIENT_VER:2.0\r\nabc.unity3d|900150983cd24fb0d6963f7d28e17f72|3|123|\r\n";

#[cfg(test)]
#[test]
fn validates_windows_manifest() {
    assert_eq!(Patch::parse(VERSIONS, MANI).unwrap().cn, 123);
    for bad in ["../a", "CON", "A:B", r"a\b", "LPT1"] {
        assert!(Patch::parse(VERSIONS, &MANI.replace("abc.", &format!("{bad}."))).is_err());
    }
    assert!(Patch::parse(VERSIONS, &MANI.replace(":42", ":41")).is_err());
    assert!(
        Patch::parse(
            VERSIONS,
            &format!("{MANI}ABC.unity3d|900150983cd24fb0d6963f7d28e17f72|3")
        )
        .is_err()
    );
}
