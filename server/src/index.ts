import { timingSafeEqual } from "node:crypto";
import cors from "cors";
import express, { type Request } from "express";
import { existsSync } from "node:fs";
import { createServer } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Server } from "socket.io";
import { config } from "./config.js";
import { connectDb } from "./db/connect.js";
import { RoomManager } from "./game/RoomManager.js";
import { renderStatusPage } from "./monitor/page.js";
import { registerSocketHandlers } from "./socket/handlers.js";

function presentedToken(req: Request): string {
  const header = req.get("authorization");
  if (header?.toLowerCase().startsWith("bearer ")) return header.slice(7).trim();
  const query = req.query.token;
  return typeof query === "string" ? query : "";
}

function tokenMatches(given: string): boolean {
  const expected = config.statusToken;
  if (!expected || !given) return false;
  const provided = Buffer.from(given);
  const secret = Buffer.from(expected);
  if (provided.length !== secret.length) return false;
  return timingSafeEqual(provided, secret);
}

const clientDist = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../client/dist",
);

async function main(): Promise<void> {
  if (config.enableMongo) {
    try {
      await connectDb();
    } catch (err) {
      console.warn(
        "[db] ENABLE_MONGO=true but Mongo unavailable — continuing without it",
        err instanceof Error ? err.message : err,
      );
    }
  }

  const app = express();
  app.use(cors({ origin: config.clientOrigin }));

  const httpServer = createServer(app);
  const io = new Server(httpServer, {
    cors: { origin: config.clientOrigin },
    maxHttpBufferSize: config.maxPayloadBytes,
  });
  const roomManager = new RoomManager(io);
  registerSocketHandlers(io, roomManager);

  app.get("/health", (_req, res) => {
    res.json({ ok: true, service: "foley-royale" });
  });

  app.get("/status", (req, res) => {
    if (!tokenMatches(presentedToken(req))) {
      res.status(404).type("text/plain").send("Not found");
      return;
    }
    const monitor = roomManager.monitor();
    if (req.accepts(["html", "json"]) === "json") {
      res.json(monitor);
      return;
    }
    res.type("html").send(renderStatusPage(monitor));
  });

  if (existsSync(path.join(clientDist, "index.html"))) {
    app.use(
      express.static(clientDist, {
        index: false,
        setHeaders(res, filePath) {
          if (filePath.endsWith(".html")) {
            res.setHeader("Cache-Control", "no-cache");
            return;
          }
          res.setHeader("Cache-Control", "public, max-age=86400");
        },
      }),
    );
    app.use((req, res, next) => {
      if (req.method !== "GET" && req.method !== "HEAD") {
        next();
        return;
      }
      if (
        req.path.startsWith("/socket.io") ||
        req.path === "/health" ||
        req.path === "/status"
      ) {
        next();
        return;
      }
      res.sendFile(path.join(clientDist, "index.html"), (err) => {
        if (err) next(err);
      });
    });
    console.log("[server] serving built client");
  }

  httpServer.listen(config.port, () => {
    console.log(`[server] Foley Royale listening on :${config.port}`);
  });
}

main().catch((err) => {
  console.error("[server] fatal", err);
  process.exit(1);
});
