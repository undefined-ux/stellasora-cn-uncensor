use super::*;
use crate::patch::{MANI, MANIFEST, VERSIONS};
use tempfile::TempDir;

const OTHER: &str = "\\Persistent_Store\\other|123\r\n";

#[test]
fn local_data_is_isolated_and_game_contains_only_game_files() -> Result<()> {
    let (dir, data, patch) = fixture()?;
    let (other, _, _) = fixture()?;
    let ins = Installer::open_in(dir.path(), data.path())?;
    let second = Installer::open_in(other.path(), data.path())?;
    assert_ne!(ins.state, second.state);
    assert!(ins.cache.starts_with(data.path()) && ins.backups.starts_with(data.path()));
    assert!(Installer::open_in(&dir.path().join("."), data.path()).is_err());
    assert!(Installer::open_in(dir.path(), &dir.path().join("local")).is_err());
    fs::create_dir_all(dir.path().join(BUNDLES))?;
    let original = dir.path().join(BUNDLES).join("abc.unity3d");
    fs::write(&original, "original")?;
    ins.apply(Some(&patch), drop)?;
    assert_eq!(second.installed()?, None);
    assert_eq!(ins.installed()?, Some(patch.release.clone()));
    assert_eq!(ins.cache.read_dir()?.count(), 0);
    assert_eq!(ins.backups.read_dir()?.count(), 1);
    assert_eq!(
        fs::read_to_string(ins.backups.join(digest(b"original")))?,
        "original"
    );
    assert_eq!(dir.path().read_dir()?.count(), 5);
    assert_eq!(dir.path().join(BUNDLES).read_dir()?.count(), 1);
    assert!(!dir.path().join(".stella-helper").exists());
    drop(ins);
    let reopened = Installer::open_in(dir.path(), data.path())?;
    reopened.apply(None, drop)?;
    assert_eq!(fs::read_to_string(original)?, "original");
    assert_eq!(reopened.cache.read_dir()?.count(), 0);
    assert_eq!(reopened.backups.read_dir()?.count(), 0);
    assert!(!dir.path().join(CONFIG).exists());
    assert!(!dir.path().join(".stella-helper").exists());
    Ok(())
}

#[test]
fn migrates_legacy_backups_and_incomplete_downloads() -> Result<()> {
    let (dir, data, p) = fixture()?;
    let root = dir.path();
    let ins = Installer::open_in(root, data.path())?;
    fs::create_dir_all(root.join(BUNDLES))?;
    let bundle = root.join(BUNDLES).join("abc.unity3d");
    fs::write(&bundle, "old")?;
    ins.apply(Some(&p), drop)?;
    let old = root.join(".stella-helper");
    fs::create_dir_all(old.join("cache"))?;
    fs::write(old.join("lock"), [])?;
    fs::write(old.join("cache/.tmp123abc"), "partial")?;
    fs::write(old.join("cache").join(digest(b"ready")), "ready")?;
    let id = digest(b"old");
    fs::rename(ins.backups.join(&id), old.join("cache").join(&id))?;
    fs::rename(ins.state.join(INSTALLED), old.join(INSTALLED))?;
    drop(ins);
    let old_lock = File::options().write(true).open(old.join("lock"))?;
    old_lock.try_lock()?;
    assert!(Installer::open_in(root, data.path()).is_err());
    assert!(old.join(INSTALLED).is_file());
    drop(old_lock);
    let ins = Installer::open_in(root, data.path())?;
    assert!(!old.exists());
    assert_eq!(ins.installed()?, Some(p.release));
    assert_eq!(ins.cache.read_dir()?.count(), 1);
    assert!(ins.cache.join(digest(b"ready")).exists());
    assert!(ins.backups.join(&id).exists());
    ins.apply(None, drop)?;
    assert_eq!(fs::read_to_string(bundle)?, "old");
    assert_eq!(ins.cache.read_dir()?.count(), 0);
    Ok(())
}

#[test]
fn legacy_journal_restores_into_local_data() -> Result<()> {
    let (dir, data, _) = fixture()?;
    let old = dir.path().join(".stella-helper");
    fs::create_dir_all(old.join("cache"))?;
    let prior = serde_json::to_vec(&Installed {
        release: "before".into(),
        ..Default::default()
    })?;
    let after = serde_json::to_vec(&Installed {
        release: "after".into(),
        ..Default::default()
    })?;
    let change = Change {
        name: ".stella-helper/installed.json".into(),
        before: Some(digest(&prior)),
        after: Some(digest(&after)),
    };
    fs::write(old.join("cache").join(digest(&prior)), prior)?;
    fs::write(old.join(INSTALLED), after)?;
    fs::write(old.join(JOURNAL), serde_json::to_vec(&[change])?)?;
    let ins = Installer::open_in(dir.path(), data.path())?;
    assert!(ins.pending()?);
    ins.recover()?;
    assert_eq!(ins.installed()?, Some("before".into()));
    assert!(!old.exists());
    assert!(!ins.pending()?);
    Ok(())
}

#[test]
fn refuses_to_overwrite_conflicting_records_or_unrelated_files() -> Result<()> {
    let (dir, data, p) = fixture()?;
    let ins = Installer::open_in(dir.path(), data.path())?;
    ins.apply(Some(&p), drop)?;
    let current = ins.state.join(INSTALLED);
    let bytes = fs::read(&current)?;
    drop(ins);
    let old = dir.path().join(".stella-helper");
    fs::create_dir(&old)?;
    let other = serde_json::to_vec(&Installed::default())?;
    fs::write(old.join(INSTALLED), &other)?;
    assert!(Installer::open_in(dir.path(), data.path()).is_err());
    assert_eq!(fs::read(&current)?, bytes);
    assert_eq!(fs::read(old.join(INSTALLED))?, other);
    fs::write(old.join(INSTALLED), &bytes)?;
    fs::write(old.join("notes.txt"), "keep")?;
    assert!(Installer::open_in(dir.path(), data.path()).is_err());
    assert_eq!(fs::read_to_string(old.join("notes.txt"))?, "keep");
    Ok(())
}

fn fixture() -> Result<(TempDir, TempDir, Patch)> {
    let data = tempfile::tempdir()?;
    let dir = tempfile::tempdir()?;
    let root = dir.path();
    fs::write(root.join(EXE), [])?;
    fs::create_dir(root.join("Persistent_Store"))?;
    fs::write(root.join(MANIFEST), "$RES_VER:123\n$CLIENT_VER:2.0\n")?;
    fs::write(root.join(INDEX), OTHER)?;
    let patch = Patch::parse(VERSIONS, MANI)?;
    let installer = Installer::open_in(root, data.path())?;
    fs::write(installer.cache.join(&patch.files[0].md5), "abc")?;
    Ok((dir, data, patch))
}

#[test]
fn cleanup_requires_lock_and_keeps_complete_files() -> Result<()> {
    let (dir, data, p) = fixture()?;
    let ins = Installer::open_in(dir.path(), data.path())?;
    let (file, partial) = NamedTempFile::new_in(&ins.cache)?.keep()?;
    drop(file);
    let unrelated = ins.cache.join("notes.txt");
    fs::write(&unrelated, "keep")?;
    assert!(Installer::open_in(dir.path(), data.path()).is_err());
    assert!(partial.exists());
    drop(ins);
    let ins = Installer::open_in(dir.path(), data.path())?;
    assert!(!partial.exists());
    assert!(unrelated.exists());
    assert!(ins.cache.join(&p.files[0].md5).exists());
    ins.apply(Some(&p), drop)?;
    assert!(!ins.cache.join(&p.files[0].md5).exists());
    Ok(())
}

#[test]
fn install_repeat_and_remove() -> Result<()> {
    let (dir, data, p) = fixture()?;
    let root = dir.path();
    let ins = Installer::open_in(root, data.path())?;
    assert!(Installer::open_in(root, data.path()).is_err());
    let config = root.join(CONFIG);
    fs::write(&config, r#"{"extra":[1],"PatchResServerUrl":"old"}"#)?;
    ins.apply(Some(&p), drop)?;
    ins.apply(Some(&p), drop)?;
    let bundle = root.join(BUNDLES).join("abc.unity3d");
    assert_eq!(fs::read_to_string(&bundle)?, "abc");
    let read = || -> Result<Value> { Ok(serde_json::from_slice(&fs::read(&config)?)?) };
    assert_eq!(read()?["extra"][0], 1);
    assert_eq!(read()?[KEY], SERVER);
    assert_eq!(
        fs::read_to_string(root.join(INDEX))?,
        format!("{OTHER}{PREFIX}abc.unity3d|{}\r\n", p.files[0].md5)
    );
    ins.apply(None, drop)?;
    assert_eq!(read()?[KEY], "old");
    assert!(!bundle.exists());
    assert_eq!(fs::read_to_string(root.join(INDEX))?, OTHER);
    Ok(())
}

#[test]
fn restores_prior_bundle_and_respects_external_changes() -> Result<()> {
    let (dir, data, p) = fixture()?;
    let root = dir.path();
    let ins = Installer::open_in(root, data.path())?;
    fs::create_dir_all(root.join(BUNDLES))?;
    let path = root.join(BUNDLES).join("abc.unity3d");
    fs::write(&path, "previous")?;
    ins.apply(Some(&p), drop)?;
    fs::write(root.join(CONFIG), r#"{"PatchResServerUrl":"custom"}"#)?;
    ins.apply(None, drop)?;
    assert_eq!(fs::read_to_string(&path)?, "previous");
    assert_eq!(
        fs::read_to_string(root.join(CONFIG))?,
        r#"{"PatchResServerUrl":"custom"}"#
    );
    Ok(())
}

#[test]
fn rejects_incompatible_or_invalid_inputs_before_writing() -> Result<()> {
    let (dir, data, mut p) = fixture()?;
    let root = dir.path();
    let ins = Installer::open_in(root, data.path())?;
    p.cn += 1;
    assert!(ins.apply(Some(&p), drop).is_err());
    assert!(!root.join(CONFIG).exists());
    p.cn -= 1;
    fs::write(root.join(CONFIG), "not json")?;
    assert!(ins.apply(Some(&p), drop).is_err());
    assert_eq!(fs::read_to_string(root.join(CONFIG))?, "not json");
    assert_eq!(fs::read_to_string(root.join(INDEX))?, OTHER);
    Ok(())
}

#[test]
fn preserves_preexisting_patch_and_custom_index_changes() -> Result<()> {
    let (dir, data, p) = fixture()?;
    let root = dir.path();
    let ins = Installer::open_in(root, data.path())?;
    fs::create_dir_all(root.join(BUNDLES))?;
    let file = root.join(BUNDLES).join(&p.files[0].name);
    fs::write(&file, "abc")?;
    let index = format!("{OTHER}{PREFIX}abc.unity3d|{}\r\n", p.files[0].md5);
    fs::write(root.join(INDEX), &index)?;
    ins.apply(Some(&p), drop)?;
    ins.apply(None, drop)?;
    assert_eq!(fs::read_to_string(&file)?, "abc");
    assert_eq!(fs::read_to_string(root.join(INDEX))?, index);
    ins.apply(Some(&p), drop)?;
    let edited = format!("{OTHER}{PREFIX}abc.unity3d|external\r\n");
    fs::write(root.join(INDEX), &edited)?;
    ins.apply(None, drop)?;
    assert_eq!(fs::read_to_string(root.join(INDEX))?, edited);
    Ok(())
}

#[test]
fn journal_replay_protects_external_edits() -> Result<()> {
    let (dir, data, _) = fixture()?;
    let root = dir.path();
    let ins = Installer::open_in(root, data.path())?;
    let change = Change {
        name: CONFIG.into(),
        before: None,
        after: Some(digest(b"new")),
    };
    fs::write(ins.state.join(JOURNAL), serde_json::to_vec(&[change])?)?;
    fs::write(root.join(CONFIG), "external")?;
    assert!(ins.recover().is_err());
    assert!(ins.pending()?);
    fs::write(root.join(CONFIG), "new")?;
    ins.recover()?;
    assert!(!root.join(CONFIG).exists() && !ins.pending()?);
    Ok(())
}
