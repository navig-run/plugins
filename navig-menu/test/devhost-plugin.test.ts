import { describe, it, expect } from "vitest";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { devhost, ensureNavig, guessDomain, projectPorts, matchDomain } from "../src/plugins/builtin/devhost.js";
import { scanProject, buildMenuModel, loadDefinition } from "../src/builder/build.js";
import type { PluginActionContext, PluginContext } from "../src/plugins/types.js";

/** Build the full menu model for a project root — the real BUILTIN_PLUGINS path. */
function modelFor(root: string) {
  return buildMenuModel(scanProject(root), loadDefinition(root));
}

/** A minimal PluginContext for the pure detect/contribute paths. */
function ctx(opts: { root?: string; endpoints?: { url: string }[]; pkg?: boolean } = {}): PluginContext {
  const { root = "/tmp/my-app", endpoints = [], pkg = false } = opts;
  return {
    root,
    manifest: { endpoints },
    scripts: {},
    hasFile: (rel: string) => (pkg ? rel === "package.json" : false),
    hasDep: () => false,
    settings: {},
    cacheDir: "/tmp/cache",
    readCache: () => undefined,
  } as unknown as PluginContext;
}

describe("devhost plugin · pure helpers", () => {
  it("guessDomain slugifies the project folder → <slug>.test", () => {
    expect(guessDomain({ root: "/x/My Cool App" })).toBe("my-cool-app.test");
    expect(guessDomain({ root: "/x/web_pocket" })).toBe("web-pocket.test");
    expect(guessDomain({ root: "" })).toBe("app.test");
  });

  it("projectPorts parses ports from endpoint urls, deduped", () => {
    expect(
      projectPorts({ manifest: { endpoints: [{ url: "http://localhost:3000/" }, { url: "http://127.0.0.1:3000" }, { url: "http://localhost:8080" }] } }),
    ).toEqual([3000, 8080]);
    expect(projectPorts({ manifest: { endpoints: [] } })).toEqual([]);
    expect(projectPorts({})).toEqual([]);
  });

  it("matchDomain: the registry entry named for this project wins; otherwise a guess (configured:false)", () => {
    const reg = { domains: { "app.test": { target_port: 3000 } } };
    expect(matchDomain({ root: "/x/app", manifest: { endpoints: [{ url: "http://localhost:3000" }] } }, reg)).toEqual({
      domain: "app.test",
      target_port: 3000,
      configured: true,
    });
    expect(matchDomain({ root: "/x/My App", manifest: { endpoints: [{ url: "http://localhost:9999" }] } }, reg)).toEqual({
      domain: "my-app.test",
      target_port: 9999,
      configured: false,
    });
    expect(matchDomain({ root: "/x/solo", manifest: { endpoints: [] } }, null)).toEqual({
      domain: "solo.test",
      target_port: undefined,
      configured: false,
    });
  });
  it("matchDomain: another project's domain on the same port is NOT this project's", () => {
    // Two web projects on the default :3000 — the registry records no project, so a port
    // match alone would hand the second project the first one's banner and domain.
    const reg = { domains: { "other.test": { target_port: 3000 } } };
    expect(matchDomain({ root: "/x/mine", manifest: { endpoints: [{ url: "http://localhost:3000" }] } }, reg)).toEqual({
      domain: "mine.test",
      target_port: 3000,
      configured: false,
    });
  });
});

describe("devhost plugin · surface", () => {
  it("has the expected identity and tier", () => {
    expect(devhost.id).toBe("devhost");
    expect(devhost.tier).toBe("programmatic");
  });

  it("detects web projects (a served port OR a package.json), else stays off", () => {
    expect(devhost.detect?.(ctx({ endpoints: [{ url: "http://localhost:3000" }] }))).toBe(true);
    expect(devhost.detect?.(ctx({ pkg: true }))).toBe(true);
    expect(devhost.detect?.(ctx({ endpoints: [], pkg: false }))).toBe(false);
  });

  it("contribute yields the Dev Host section with the five actions", () => {
    const c = devhost.contribute(ctx({ root: "/x/my-app", endpoints: [{ url: "http://localhost:3000" }] }));
    const section = c.sections?.find((s) => s.group === "Dev Host");
    expect(section).toBeDefined();
    expect(section!.actions.map((a) => a.internal)).toEqual(["setup", "up", "open", "status", "remove"]);
  });
});

describe("devhost plugin · menu-model integration (proves it is wired into BUILTIN_PLUGINS)", () => {
  it("auto-activates for a web project and contributes the Dev Host section", () => {
    const root = mkdtempSync(join(tmpdir(), "navig-devhost-"));
    try {
      writeFileSync(join(root, "package.json"), JSON.stringify({ name: "app", scripts: { dev: "vite" } }), "utf8");
      const model = modelFor(root);
      const dh = model.loadedPlugins?.find((p) => p.id === "devhost");
      expect(dh?.active).toBe(true);
      expect(dh?.auto).toBe(true); // activated by detect(), not an explicit enable
      expect(model.groups.some((g) => g.group === "Dev Host")).toBe(true);
      // the five handler actions are appended as internal plugin actions
      expect(model.allScripts.some((a) => a.source.startsWith("plugin:internal:devhost:"))).toBe(true);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("stays inactive for a non-web project (no package.json, no served port)", () => {
    const root = mkdtempSync(join(tmpdir(), "navig-nodevhost-"));
    try {
      const model = modelFor(root);
      expect(model.loadedPlugins?.find((p) => p.id === "devhost")?.active).toBe(false);
      expect(model.groups.some((g) => g.group === "Dev Host")).toBe(false);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});

/** A scripted PluginActionContext for the handlers: `capture` answers by argv. */
function actx(opts: { root: string; answer: (argv: string[]) => { stdout?: string; exitCode: number } }) {
  const notes: string[] = [];
  const runs: string[][] = [];
  const selects: string[] = [];
  const a = {
    ...ctx({ root: opts.root, endpoints: [{ url: "http://localhost:3000" }] }),
    theme: undefined,
    notify: (m: string) => notes.push(m),
    run: async (_l: string, argv: string[]) => (runs.push(argv), 0),
    capture: async (_l: string, argv: string[]) => ({ stdout: "", ...opts.answer(argv) }),
    select: async (o: { message: string }) => (selects.push(o.message), undefined),
    input: async () => undefined,
    confirm: async () => false,
    writeCache: () => {},
  } as unknown as PluginActionContext;
  return { a, notes, runs, selects };
}

describe("devhost plugin · handlers", () => {
  it("a shared port does not auto-pick another project's domain to serve", async () => {
    const list = JSON.stringify({
      domains: [
        { domain: "other.test", url: "https://other.test", target: "http://127.0.0.1:3000" },
        { domain: "third.test", url: "https://third.test", target: "http://127.0.0.1:4000" },
      ],
    });
    const { a, runs, selects } = actx({
      root: "/x/mine",
      answer: (argv) => (argv[1] === "list" ? { stdout: list, exitCode: 0 } : { exitCode: 0 }),
    });
    await devhost.handlers!.up!(a);
    expect(selects).toEqual(["Serve which domain?"]); // asked, not assumed
    expect(runs).toEqual([]);
  });

  it("ensureNavig is false — with an install hint — when core is present but navig-devhost is not", async () => {
    const { a, notes } = actx({
      root: "/x/mine",
      answer: (argv) => ({ exitCode: argv[0] === "--version" ? 0 : 2 }),
    });
    expect(await ensureNavig(a)).toBe(false);
    expect(notes).toEqual(["navig-devhost plugin not installed — install it to use Dev Host"]);
  });

  it("ensureNavig still says the CLI is missing when navig itself is not on PATH", async () => {
    const { a, notes } = actx({ root: "/x/mine", answer: () => ({ exitCode: 1 }) });
    expect(await ensureNavig(a)).toBe(false);
    expect(notes[0]).toMatch(/navig CLI not found/);
  });
});
