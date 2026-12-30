/**
 * Locate the project's GitHub repo by reading its git config (pure, read-only). Used by both the
 * plugin's `detect` (is this a GitHub project?) and its banner/handlers (which owner/repo). Walks up
 * from `root` to the enclosing checkout — like git itself — so a package inside a monorepo finds the
 * repo's remote, and follows a `.git` FILE (`gitdir:` → `commondir`) for linked worktrees and
 * submodules. Returns undefined for a non-git dir or a git dir with no GitHub remote.
 */

import { statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { readText } from "../../../detectors/fs.js";
import { githubRemoteFromConfig, type GithubRemote } from "./engine/remote.js";

export type { GithubRemote } from "./engine/remote.js";

/** The `config` file of the git repository enclosing `root`, or undefined outside one. */
export function gitConfigPath(root: string): string | undefined {
  let dir = resolve(root);
  for (;;) {
    const dotGit = join(dir, ".git");
    let isDir = false;
    let isFile = false;
    try {
      const st = statSync(dotGit);
      isDir = st.isDirectory();
      isFile = st.isFile();
    } catch {
      /* no .git here — keep walking up */
    }
    if (isDir) return join(dotGit, "config");
    if (isFile) {
      const m = readText(dotGit)?.match(/^gitdir:\s*(.+?)\s*$/m);
      if (!m) return undefined;
      const gitDir = resolve(dir, m[1]!);
      // A linked worktree's own gitdir holds no remotes; `commondir` points at the shared one.
      const common = readText(join(gitDir, "commondir"))?.trim();
      return join(common ? resolve(gitDir, common) : gitDir, "config");
    }
    const parent = dirname(dir);
    if (parent === dir) return undefined;
    dir = parent;
  }
}

export function loadGithubRepo(root: string): GithubRemote | undefined {
  const cfg = gitConfigPath(root);
  const text = cfg ? readText(cfg) : undefined;
  if (!text) return undefined;
  return githubRemoteFromConfig(text);
}
