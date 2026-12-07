import assert from "node:assert/strict";
import test from "node:test";

globalThis.document ??= { getElementById: () => ({}) };

const { createLayout } = await import("../web/moss_common.js");
const {
  STORAGE_KEY,
  TEMPLATES_ROUTE,
  createTemplateBackend,
  mergeTemplates,
  normalizeTemplateList,
} = await import("../web/moss_templates.js");

function makeMemoryStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, val) => map.set(key, String(val)),
    removeItem: (key) => map.delete(key),
    _map: map,
  };
}

function makeResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

function sampleEntry(id, name) {
  return { id, name, layout: createLayout(1024, 1536) };
}

test("mergeTemplates keeps server entries on id collision and appends unique legacy items", () => {
  const server = [sampleEntry("user-1", "服务端版")];
  const legacy = [sampleEntry("user-1", "旧浏览器版"), sampleEntry("user-2", "浏览器独有")];
  const { merged, addedCount } = mergeTemplates(server, legacy);
  assert.equal(addedCount, 1);
  assert.deepEqual(merged.map((t) => [t.id, t.name]), [
    ["user-1", "服务端版"],
    ["user-2", "浏览器独有"],
  ]);
});

test("createTemplateBackend migrates legacy localStorage templates to ComfyUI user directory", async () => {
  const legacy = [sampleEntry("user-old-1", "旧模板")];
  const storage = makeMemoryStorage({ [STORAGE_KEY]: JSON.stringify(legacy) });
  let serverData = [];
  const calls = [];

  const fetchApi = async (route, init = {}) => {
    assert.equal(route, TEMPLATES_ROUTE);
    const method = init.method || "GET";
    calls.push(method);
    if (method === "GET") {
      return makeResponse(200, {
        templates: serverData,
        exists: serverData.length > 0,
        path: "user/default/moss-layout-ui/templates.json",
      });
    }
    if (method === "PUT") {
      const parsed = JSON.parse(init.body);
      serverData = normalizeTemplateList(parsed.templates);
      return makeResponse(200, {
        templates: serverData,
        exists: true,
        path: "user/default/moss-layout-ui/templates.json",
      });
    }
    if (method === "DELETE") {
      serverData = [];
      return makeResponse(200, {
        templates: [],
        exists: false,
        path: "user/default/moss-layout-ui/templates.json",
      });
    }
    throw new Error(`Unexpected method ${method}`);
  };

  const backend = createTemplateBackend({ storage, fetchApi, useBackend: true });
  const loaded = await backend.load();

  assert.equal(loaded.mode, "server");
  assert.equal(loaded.migratedCount, 1);
  assert.equal(loaded.templates.length, 1);
  assert.equal(loaded.templates[0].name, "旧模板");
  assert.equal(storage.getItem(STORAGE_KEY), null);
  assert.deepEqual(calls, ["GET", "PUT"]);

  const saved = await backend.save([...loaded.templates, sampleEntry("user-new-2", "新模板")]);
  assert.equal(saved.templates.length, 2);
  assert.equal(serverData.length, 2);

  await backend.reset();
  assert.equal(serverData.length, 0);
});

test("createTemplateBackend keeps healthy server templates when legacy localStorage is corrupted", async () => {
  const storage = makeMemoryStorage({ [STORAGE_KEY]: "{broken" });
  const serverEntry = sampleEntry("user-ok", "服务端模板");
  const fetchApi = async () => makeResponse(200, {
    templates: [serverEntry],
    exists: true,
    path: "user/default/moss-layout-ui/templates.json",
  });

  const backend = createTemplateBackend({ storage, fetchApi, useBackend: true });
  const loaded = await backend.load();
  assert.equal(loaded.mode, "server");
  assert.equal(loaded.templates.length, 1);
  assert.ok(loaded.migrationWarning.includes("未能自动迁移"));
  assert.equal(storage.getItem(STORAGE_KEY), "{broken");
});

test("createTemplateBackend surfaces 422 corruption without falling back or overwriting", async () => {
  const storage = makeMemoryStorage();
  const fetchApi = async () => makeResponse(422, {
    error: "模板库 JSON 格式损坏",
    path: "user/default/moss-layout-ui/templates.json",
  });

  const backend = createTemplateBackend({ storage, fetchApi, useBackend: true });
  await assert.rejects(() => backend.load(), /JSON 格式损坏/);
  assert.equal(backend.getMode(), "server");
  assert.equal(backend.getPath(), "user/default/moss-layout-ui/templates.json");
});

test("createTemplateBackend falls back to localStorage on 404 (pre-restart ComfyUI)", async () => {
  const legacy = [sampleEntry("user-local", "回退模板")];
  const storage = makeMemoryStorage({ [STORAGE_KEY]: JSON.stringify(legacy) });
  const fetchApi = async () => makeResponse(404, {});

  const backend = createTemplateBackend({ storage, fetchApi, useBackend: true });
  const loaded = await backend.load();
  assert.equal(loaded.mode, "local");
  assert.equal(loaded.fallbackNotice, true);
  assert.equal(loaded.templates[0].name, "回退模板");

  const next = [...loaded.templates, sampleEntry("user-local-2", "浏览器保存")];
  await backend.save(next);
  assert.equal(JSON.parse(storage.getItem(STORAGE_KEY)).length, 2);
});
