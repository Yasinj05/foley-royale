import cors from "cors";
import express from "express";
import { existsSync } from "node:fs";
import { createServer } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Server } from "socket.io";
import { config } from "./config.js";
import { connectDb } from "./db/connect.js";
import { RoomManager } from "./game/RoomManager.js";
import { registerSocketHandlers } from "./socket/handlers.js";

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
  app.get("/health", (_req, res) => {
    res.json({ ok: true, service: "foley-royale" });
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
      if (req.path.startsWith("/socket.io") || req.path === "/health") {
        next();
        return;
      }
      res.sendFile(path.join(clientDist, "index.html"), (err) => {
        if (err) next(err);
      });
    });
    console.log("[server] serving built client");
  }

  const httpServer = createServer(app);
  const io = new Server(httpServer, {
    cors: { origin: config.clientOrigin },
    maxHttpBufferSize: config.maxPayloadBytes,
  });

  const roomManager = new RoomManager(io);
  registerSocketHandlers(io, roomManager);

  httpServer.listen(config.port, () => {
    console.log(`[server] Foley Royale listening on :${config.port}`);
  });
}

main().catch((err) => {
  console.error("[server] fatal", err);
  process.exit(1);
});
