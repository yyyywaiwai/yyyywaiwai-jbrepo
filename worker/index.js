function fullDownload(response) {
  if (response.status === 200) return true;
  // A bytes=0- request can return the entire file. Skip probes and resumed chunks.
  if (response.status !== 206) return false;
  const range = /^bytes 0-(\d+)\/(\d+)$/.exec(response.headers.get("Content-Range"));
  return range && Number(range[1]) + 1 === Number(range[2]);
}

async function count(db, path) {
  const match = /^\/debs\/([a-z0-9][a-z0-9+.-]+)\/\1_[^/]+\.deb$/.exec(decodeURIComponent(path));
  if (!match) return;
  await db.prepare(
    "INSERT INTO downloads (package, total) VALUES (?1, 1) " +
    "ON CONFLICT(package) DO UPDATE SET total = total + 1"
  ).bind(match[1]).run();
}

async function sileo(request, db, packageId) {
  // A Pages ETag only covers the static template, not the live count.
  const response = await fetch(request.url, { redirect: "manual" });
  if (response.status !== 200 || !response.headers.get("Content-Type")?.includes("application/json")) {
    return response;
  }
  const headers = { "Content-Type": "application/json", "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*" };
  let total;
  try {
    total = await db.prepare("SELECT total FROM downloads WHERE package = ?1")
      .bind(decodeURIComponent(packageId)).first("total") ?? 0;
  } catch (error) {
    console.error({ message: error.message });
    return new Response(response.body, { headers });
  }
  const depiction = await response.json();
  for (const tab of depiction.tabs) {
    for (const row of tab.views) {
      if (row.class === "DepictionTableTextView" && (row.title === "Downloads" || row.title === "ダウンロード数")) {
        row.text = total.toLocaleString("en-US");
      }
    }
  }
  return Response.json(depiction, { headers });
}

export default {
  async fetch(request, env, ctx) {
    const path = new URL(request.url).pathname;
    const depiction = /^\/debs\/([^/]+)\/sileo\.json$/.exec(path);
    if (depiction && request.method === "GET") return sileo(request, env.DB, depiction[1]);

    if (path === "/debs/downloads.json") {
      if (request.method !== "GET" && request.method !== "HEAD") {
        return new Response(null, { status: 405, headers: { Allow: "GET, HEAD" } });
      }
      const headers = { "Cache-Control": "no-store" };
      try {
        const rows = await env.DB.prepare("SELECT package, total FROM downloads").raw();
        return Response.json(Object.fromEntries(rows), { headers });
      } catch (error) {
        console.error({ message: error.message });
        return new Response(null, { status: 503, headers });
      }
    }

    // Range offsets must refer to the .deb, not a gzip representation from Pages.
    const headers = new Headers(request.headers);
    headers.set("Accept-Encoding", "identity");
    const response = await fetch(request, { headers });
    if (request.method === "GET" && fullDownload(response)) {
      ctx.waitUntil(count(env.DB, path).catch(error => console.error({ message: error.message })));
    }
    return response;
  },
};
