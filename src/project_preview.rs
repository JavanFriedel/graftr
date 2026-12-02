//! Read-only preview of what a new worktree of a repository's project would get.
//! Projects only names and outcomes: never environment values, hook commands,
//! installer arguments or log paths.
use crate::{
    human, inventory,
    paths::{self, Paths},
    profiles, system, targets,
    terminal::wrap,
    validation::*,
};
use serde_json::{Value, json};
use std::path::Path;

/// Herdr tabs Graftr prepares for each managed workspace, in creation order.
const TABS: [&str; 4] = ["agent", "editor", "terminal", "server"];

/// Main checkout of the repository containing `path`, or `None` outside Git.
fn repository(path: &Path) -> Result<Option<String>> {
    let path = path
        .to_str()
        .ok_or_else(|| Error::from("Path is not valid UTF-8"))?;
    let listed = system::run(
        &["git", "-C", path, "worktree", "list", "--porcelain", "-z"],
        None,
        false,
    )?;
    if listed.exit_code != 0 {
        return Ok(None);
    }
    Ok(inventory::parse(&listed.stdout)?
        .into_iter()
        .next()
        .map(|tree| tree.path))
}

pub fn inspect(paths: &Paths, selector: Option<&str>) -> Result<Value> {
    let cwd = std::env::current_dir().map_err(|_| Error::from("Current directory unavailable"))?;
    let path = targets::resolve_path(&cwd, selector.filter(|s| *s != "@").unwrap_or("."))?;
    ensure(
        path.is_dir(),
        Error {
            code: "TARGET_NOT_FOUND",
            message: "project requires an existing directory; supply @ or a folder path".into(),
        },
    )?;
    let Some(repo) = repository(&path)? else {
        return Ok(Value::Null);
    };
    if !paths::exists(&paths.config)? {
        return Ok(Value::Null);
    }
    let Some((project, settings)) = profiles::for_repo(paths, &repo)? else {
        return Ok(Value::Null);
    };
    let profile = profiles::parse(&Value::Object(settings))?;
    Ok(preview(
        &project,
        profile.value(),
        &profiles::herdr_mode(paths)?,
    ))
}

fn preview(project: &str, profile: &Value, herdr: &str) -> Value {
    let text = |key: &str, default: &str| profile[key].as_str().unwrap_or(default).to_owned();
    let root = text("worktreeRoot", "");
    let installer = profile["installCommand"][0]
        .as_str()
        .map(|executable| targets::basename(executable).to_owned());
    let environment = profile.get("envSource").is_some()
        || profile["envOverrides"]
            .as_object()
            .is_none_or(|overrides| !overrides.is_empty());
    let mut ports = vec!["local".to_owned()];
    if profile.get("httpsPorts").is_some() {
        ports.push("https".into());
    }
    if let Some(named) = profile["ports"].as_object() {
        ports.extend(named.keys().cloned());
    }
    let hooks: usize = ["afterEnvironment", "afterDependencies"]
        .iter()
        .filter_map(|phase| profile["hooks"][phase].as_array())
        .map(Vec::len)
        .sum();
    json!({
        "schemaVersion": 1,
        "project": project,
        "repo": profile["repo"],
        "herdr": herdr,
        "autoSetup": profile["autoSetup"] == true,
        "branchTemplate": text("branchName", "task/{{task}}"),
        "worktreePath": format!("{}/{}", root.trim_end_matches('/'), text("worktreePath", "{{task}}")),
        "setup": {
            "installer": installer,
            "tabs": if herdr == "off" { json!([]) } else { json!(TABS) },
            "environment": environment,
            "ports": ports,
            "url": profile.get("url").is_some(),
            "hooks": hooks,
        },
    })
}

pub fn format(data: &Value, columns: usize) -> String {
    if data.is_null() {
        return wrap(
            "Not a configured Graftr project: this folder is outside Git, or no profile claims its repository.",
            columns,
        );
    }
    let setup = &data["setup"];
    let yes_no = |value: &Value| if value == true { "yes" } else { "no" }.to_owned();
    let tabs: Vec<_> = setup["tabs"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let ports: Vec<_> = setup["ports"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let herdr = data["herdr"].as_str().unwrap();
    let message = if herdr == "off" {
        "Herdr is off: graftr create prepares new worktrees; Herdr-created worktrees are not set up."
    } else if data["autoSetup"] == true {
        "Worktrees created through Herdr are set up automatically; graftr create always sets up."
    } else {
        "autoSetup is off: Herdr-created worktrees stay plain until graftr setup; graftr create always sets up."
    };
    human::fields(
        &format!("{}: configured project", data["project"].as_str().unwrap()),
        &[
            ("Repository", data["repo"].as_str().map(str::to_owned)),
            ("Herdr", Some(herdr.to_owned())),
            ("Automatic setup", Some(yes_no(&data["autoSetup"]))),
            ("Branch", data["branchTemplate"].as_str().map(str::to_owned)),
            ("Path", data["worktreePath"].as_str().map(str::to_owned)),
            (
                "Installer",
                Some(
                    setup["installer"]
                        .as_str()
                        .unwrap_or("not configured")
                        .to_owned(),
                ),
            ),
            (
                "Tabs",
                Some(if tabs.is_empty() {
                    "none".into()
                } else {
                    tabs.join(", ")
                }),
            ),
            ("Environment", Some(yes_no(&setup["environment"]))),
            ("Ports", Some(ports.join(", "))),
            ("URL", Some(yes_no(&setup["url"]))),
            ("Setup hooks", Some(setup["hooks"].to_string())),
        ],
        Some(message),
        "configured",
        columns,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preview_projects_names_and_outcomes_only() {
        let profile = profiles::parse(&json!({
            "repo": "/repo", "worktreeRoot": "/trees/", "localPorts": [3200, 3300],
            "httpsPorts": [5200, 5300], "ports": {"db": [6000, 6100]},
            "url": "https://dev.example.test:{{httpsPort}}", "autoSetup": true,
            "envSource": "/repo/.env", "envOverrides": {"APP_MODE": "synthetic-private"},
            "installCommand": ["/usr/local/bin/bun", "install", "--secret-flag"],
            "hooks": {
                "afterEnvironment": [{"name": "a", "command": ["private-hook"]}],
                "afterDependencies": [{"name": "b", "command": ["private-hook"]}],
                "cleanup": [{"name": "c", "command": ["private-hook"]}]
            }
        }))
        .unwrap();
        let data = preview("demo", profile.value(), "auto");
        assert_eq!(
            data,
            json!({"schemaVersion": 1, "project": "demo", "repo": "/repo", "herdr": "auto", "autoSetup": true,
                "branchTemplate": "task/{{task}}", "worktreePath": "/trees/{{task}}",
                "setup": {"installer": "bun", "tabs": TABS, "environment": true,
                    "ports": ["local", "https", "db"], "url": true, "hooks": 2}})
        );
        let text = data.to_string();
        for private in [
            "synthetic-private",
            "private-hook",
            "--secret-flag",
            "/usr/local",
        ] {
            assert!(!text.contains(private));
        }
    }

    #[test]
    fn minimal_profile_with_herdr_off() {
        let profile = profiles::parse(&json!({
            "repo": "/repo", "worktreeRoot": "/trees", "localPorts": [3200, 3300],
            "envOverrides": {}, "branchName": "{{project}}/{{task}}", "worktreePath": "{{repoName}}/{{task}}"
        }))
        .unwrap();
        let data = preview("demo", profile.value(), "off");
        assert_eq!(data["autoSetup"], false);
        assert_eq!(data["branchTemplate"], "{{project}}/{{task}}");
        assert_eq!(data["worktreePath"], "/trees/{{repoName}}/{{task}}");
        assert_eq!(
            data["setup"],
            json!({"installer": null, "tabs": [], "environment": false, "ports": ["local"], "url": false, "hooks": 0})
        );
    }
}
