use crate::validation::*;
use serde_json::Value;
use std::{
    io::{IsTerminal, Write},
    sync::atomic::{AtomicBool, Ordering},
};

static CANCELLED: AtomicBool = AtomicBool::new(false);
extern "C" fn interrupt(_: libc::c_int) {
    CANCELLED.store(true, Ordering::Relaxed);
}
struct Interrupt(libc::sigaction);
impl Interrupt {
    fn install() -> Result<Self> {
        CANCELLED.store(false, Ordering::Relaxed);
        let mut action: libc::sigaction = unsafe { std::mem::zeroed() };
        let mut previous = action;
        action.sa_sigaction = interrupt as *const () as usize;
        unsafe {
            libc::sigemptyset(&mut action.sa_mask);
        }
        ensure(
            unsafe { libc::sigaction(libc::SIGINT, &action, &mut previous) } == 0,
            "Could not establish safe terminal confirmation",
        )?;
        Ok(Self(previous))
    }
}
impl Drop for Interrupt {
    fn drop(&mut self) {
        unsafe {
            libc::sigaction(libc::SIGINT, &self.0, std::ptr::null_mut());
        }
    }
}
fn ask(prompt: &str) -> Result<Option<String>> {
    eprint!("{prompt}");
    std::io::stderr()
        .flush()
        .map_err(|_| Error::from("Could not display terminal confirmation"))?;
    let mut bytes = Vec::new();
    loop {
        if CANCELLED.load(Ordering::Relaxed) {
            return Ok(None);
        }
        let mut item = libc::pollfd {
            fd: libc::STDIN_FILENO,
            events: libc::POLLIN,
            revents: 0,
        };
        let ready = unsafe { libc::poll(&mut item, 1, 100) };
        if ready < 0 {
            if std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err("Could not read terminal confirmation".into());
        }
        if ready == 0 {
            continue;
        }
        let mut byte = 0_u8;
        let count = unsafe { libc::read(libc::STDIN_FILENO, (&mut byte as *mut u8).cast(), 1) };
        if count == 0 {
            return Ok(None);
        }
        if count < 0 {
            if std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err("Could not read terminal confirmation".into());
        }
        if byte == b'\n' {
            if bytes.last() == Some(&b'\r') {
                bytes.pop();
            }
            return Ok(Some(String::from_utf8_lossy(&bytes).into_owned()));
        }
        bytes.push(byte);
    }
}
pub fn confirm_workspace_close(target: &Value, removing: bool) -> Result<bool> {
    ensure(
        std::io::stdin().is_terminal() && std::io::stderr().is_terminal(),
        Error {
            code: "CONFIRMATION_REQUIRED",
            message: "This workspace is not Graftr-managed. Run graftr close in an interactive terminal to confirm closing only its Herdr workspace; --yes and plugin actions cannot bypass this prompt".into(),
        },
    )?;
    let _interrupt = Interrupt::install()?;
    let prompt = format!(
        "This is not a Graftr-managed workspace.{}\n  Herdr workspace: {} ({})\n  Checkout: {}\nCloses this workspace and its panes only; files and Git branches are kept.\nNo Graftr cleanup hooks run; external services are not stopped.\nProcesses in its panes will be terminated; save your work first.\nClose in Herdr instead? [y/N] ",
        if removing {
            " Removal is not available."
        } else {
            ""
        },
        target["label"],
        target["workspaceId"],
        if target["path"].is_null() {
            "not associated".into()
        } else {
            target["path"].to_string()
        },
    );
    Ok(ask(&prompt)?
        .is_some_and(|s| ["y", "yes"].contains(&s.trim_matches(js_space).to_lowercase().as_str())))
}

pub fn confirm(target: &Value, kind: &str) -> Result<bool> {
    let nuke = kind == "nuke";
    let freeze = kind == "freeze";
    ensure(
        std::io::stdin().is_terminal() && std::io::stderr().is_terminal(),
        Error {
            code: "CONFIRMATION_REQUIRED",
            message: if nuke {
                "Nuke requires terminal confirmation; use --yes only after reviewing the target and saving any ignored files. --yes never bypasses the merge, clean-checkout or protection checks, and there is no --force".into()
            } else {
                format!(
                    "{} requires terminal confirmation; use --yes only after reviewing the target and saving any ignored files",
                    if freeze { "Freeze" } else { "Removal" }
                )
            },
        },
    )?;
    let _interrupt = Interrupt::install()?;
    if nuke {
        let branch = target["branch"].as_str().unwrap();
        let prompt = format!(
            "Permanently remove worktree {} AND its local branch?\n  Folder: {}\n  Delete branch: {}\n  Branch commit: {}\n  Merged into: {} ({}){}{}\nDeletes ignored .env, node_modules and caches. Remote branches are untouched.\nType the exact branch name to continue: ",
            target["id"],
            target["path"],
            target["branch"],
            target["branchCommit"]
                .as_str()
                .unwrap_or("already absent; finish cleanup only"),
            serde_json::json!(
                target["mergeRef"]
                    .as_str()
                    .unwrap()
                    .strip_prefix("refs/heads/")
                    .unwrap_or(target["mergeRef"].as_str().unwrap())
            ),
            target["mergeCommit"].as_str().unwrap(),
            if target["mergedBy"] == "content" {
                "\n  Merged by content: its commits are not in that history (e.g. a squash merge), but merging it would change no files"
            } else {
                ""
            },
            env_edits(target, "  ")
        );
        if ask(&prompt)?.as_deref() != Some(branch) {
            return Ok(false);
        }
        return Ok(
            ask("Delete this worktree and branch? [y/N] ")?.is_some_and(|s| {
                ["y", "yes"].contains(&s.trim_matches(js_space).to_lowercase().as_str())
            }),
        );
    }
    let prompt = format!(
        "{} worktree {}?\n  Folder: {}\n  Recorded branch: {}\n  Current branch: {}\n  Current commit: {}\nKeeps all existing Git branches; no branch is deleted.\nRuns recorded cleanup hooks and closes its Herdr workspace/panes.\nDeletes the entire folder, including ignored .env, node_modules and caches.\n{}Continue? [y/N] ",
        if freeze { "Freeze" } else { "Remove" },
        target["id"],
        target["path"],
        target["branch"],
        if target["currentBranch"].is_null() {
            "unknown (checkout and registration already absent)".into()
        } else {
            target["currentBranch"].to_string()
        },
        target["currentCommit"].as_str().unwrap_or("not observed"),
        if freeze {
            "Runs retire hooks too; task databases or other configured resources may be deleted.\nKeeps a frozen recovery record, not a backup. Thaw regenerates the environment from current configuration.\n"
        } else {
            ""
        }
    );
    Ok(ask(&prompt)?
        .is_some_and(|s| ["y", "yes"].contains(&s.trim_matches(js_space).to_lowercase().as_str())))
}

/// A prompt line naming `.env` keys (never values) that differ from the
/// project's baseline, or nothing when there are none or no comparison ran.
fn env_edits(target: &Value, indent: &str) -> String {
    let keys: Vec<&str> = target["envEdits"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    if keys.is_empty() {
        return String::new();
    }
    format!(
        "\n{indent}.env differs from the project baseline (will be lost): {}",
        keys.join(", ")
    )
}

fn branch_name(target: &Value) -> &str {
    let reference = target["mergeRef"].as_str().unwrap_or("");
    reference.strip_prefix("refs/heads/").unwrap_or(reference)
}

/// One confirmation for `nuke --merged`: lists every worktree that will be
/// deleted and every one that is kept, then requires typing the count.
pub fn confirm_merged(candidates: &[Value], skipped: &[Value]) -> Result<bool> {
    ensure(
        std::io::stdin().is_terminal() && std::io::stderr().is_terminal(),
        Error {
            code: "CONFIRMATION_REQUIRED",
            message: "nuke --merged requires terminal confirmation; use --yes only after reviewing the list (run it interactively or with --json to see it) and saving any ignored files. --yes never bypasses the merge, clean-checkout or protection checks".into(),
        },
    )?;
    let _interrupt = Interrupt::install()?;
    let mut prompt = format!(
        "Permanently remove {} merged worktree{} AND {} local branch{}?\n",
        candidates.len(),
        if candidates.len() == 1 { "" } else { "s" },
        if candidates.len() == 1 {
            "its"
        } else {
            "their"
        },
        if candidates.len() == 1 { "" } else { "es" },
    );
    for target in candidates {
        prompt += &format!(
            "  {}\n    Folder: {}\n    Delete branch: {} ({})\n    Merged into: {}{}{}\n",
            target["id"].as_str().unwrap_or(""),
            target["path"].as_str().unwrap_or(""),
            target["branch"].as_str().unwrap_or(""),
            target["branchCommit"]
                .as_str()
                .unwrap_or("already absent; finish cleanup only"),
            branch_name(target),
            if target["mergedBy"] == "content" {
                " (by content, e.g. a squash merge)"
            } else {
                ""
            },
            env_edits(target, "    "),
        );
    }
    if !skipped.is_empty() {
        prompt += "Kept (a check failed; nothing is forced):\n";
        for item in skipped {
            prompt += &format!(
                "  {}: {}\n",
                item["id"].as_str().unwrap_or(""),
                item["reason"].as_str().unwrap_or("")
            );
        }
    }
    prompt += &format!(
        "Deletes each checkout's ignored .env, node_modules and caches. Remote branches are untouched.\nType {} to delete these worktrees and branches: ",
        candidates.len()
    );
    Ok(ask(&prompt)?.is_some_and(|s| s.trim_matches(js_space) == candidates.len().to_string()))
}
