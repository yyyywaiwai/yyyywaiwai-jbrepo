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

export default {
  async fetch(request, env, ctx) {
    const path = new URL(request.url).pathname;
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
