// Runs the real unsubscribe-page/worker.js on this computer, with a real SQLite database in memory.
// Only for tests. Started by tests/fake_page.py.
import { readFileSync } from "node:fs";
import http from "node:http";
import { DatabaseSync } from "node:sqlite";

const source = readFileSync(process.argv[2]);
const worker = (await import(`data:text/javascript;base64,${source.toString("base64")}`)).default;
const sqlite = new DatabaseSync(":memory:");

// The part of Cloudflare's D1 that the page uses.
const DB = {
  prepare(sql) {
    const statement = () => sqlite.prepare(sql.replace(/\?\d/g, "?"));
    const bound = (values) => ({
      bind: (...more) => bound(more),
      run: async () => statement().run(...values),
      all: async () => ({ results: statement().all(...values) }),
    });
    return bound([]);
  },
};
const env = { SENDER_NAME: process.env.SENDER_NAME, READ_KEY: process.env.READ_KEY, DB: process.env.NO_DB ? undefined : DB };

const server = http.createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = ["GET", "HEAD"].includes(req.method) ? undefined : Buffer.concat(chunks);
  const answer = await worker.fetch(new Request(`http://${req.headers.host}${req.url}`, { method: req.method, headers: req.headers, body }), env);
  res.writeHead(answer.status, Object.fromEntries(answer.headers));
  res.end(Buffer.from(await answer.arrayBuffer()));
});
server.listen(0, "127.0.0.1", () => console.log(server.address().port));
