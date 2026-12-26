import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { Miniflare, convertV4MiniflareOptions } from "miniflare";

test("count full GETs and show the same total in Sileo and on the web", async t => {
  const mf = new Miniflare(convertV4MiniflareOptions({
    modules: true,
    scriptPath: "index.js",
    compatibilityDate: "2026-12-17",
    cf: false,
    d1Databases: ["DB"],
    outboundService(request) {
      if (request.url.endsWith("/sileo.json")) {
        if (request.headers.has("If-None-Match")) return new Response(null, { status: 304 });
        return Response.json({
          tabs: ["Downloads", "ダウンロード数"].map(title => ({ views: [
            { class: "DepictionTableTextView", title: "Version", text: "1.0" },
            { class: "DepictionTableTextView", title, text: "—" },
          ] })),
        });
      }
      const range = request.headers.get("Range");
      if (range) {
        assert.equal(request.headers.get("Accept-Encoding"), "identity");
        const [start, end] = range.slice(6).split("-").map(Number);
        return new Response("deb".slice(start, end + 1), {
          status: 206, headers: { "Content-Range": `bytes ${start}-${end}/3` },
        });
      }
      if (request.url.endsWith("missing.deb")) return new Response(null, { status: 404 });
      return new Response(request.method === "HEAD" ? null : "deb");
    },
  }));
  t.after(() => mf.dispose());
  const db = await mf.getD1Database("DB");
  await db.exec(readFileSync("schema.sql", "utf8"));
  const get = (path, options) => mf.dispatchFetch("https://example.com/debs/" + path, options);
  const file = "app/app_1.0_iphoneos-arm64.deb";
  const api = "downloads.json";
  async function checkSileo(expected) {
    const response = await get("app/sileo.json", { headers: { "If-None-Match": '"old"' } });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
    const { tabs } = await response.json();
    assert.deepEqual(tabs.map(tab => tab.views.map(row => row.text)), [["1.0", expected], ["1.0", expected]]);
  }
  await checkSileo("0");
  assert.equal((await get(api, { method: "POST" })).status, 405);
  assert.equal((await get(file, { method: "HEAD" })).status, 200);
  assert.equal((await get("app/app_missing.deb")).status, 404);
  await get("other/app_1.0_iphoneos-arm64.deb");
  for (const range of ["1-2", "0-0", "0-2"]) {
    const response = await get(file, { headers: { Range: "bytes=" + range } });
    assert.equal(response.status, 206);
    assert.equal(response.headers.get("Content-Range"), "bytes " + range + "/3");
  }
  await Promise.all(Array.from({ length: 4 }, async () => {
    assert.equal(await (await get(file)).text(), "deb");
  }));
  await get("app/app_2.0%7Ebeta_iphoneos-arm64e.deb?download=1");
  await get("other%2Bpkg/other%2Bpkg_1_iphoneos-arm.deb");
  await checkSileo("6");
  assert.deepEqual(await (await get(api)).json(), { app: 6, "other+pkg": 1 });
  await db.exec("UPDATE downloads SET total = 1234 WHERE package = 'app'");
  await checkSileo("1,234");

  await db.exec("DROP TABLE downloads");
  await checkSileo("—");
  assert.equal(await (await get(file)).text(), "deb");
  assert.equal((await get(api)).status, 503);
});
