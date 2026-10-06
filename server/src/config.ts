import "dotenv/config";

const clientOriginEnv = process.env.CLIENT_ORIGIN ?? "*";

export const config = {
  port: Number(process.env.PORT ?? 3001),
  mongoUri: process.env.MONGODB_URI ?? "mongodb://127.0.0.1:27017/foley-royale",
  /** Gameplay is in-memory; Mongo is opt-in for future telemetry/suggestions. */
  enableMongo: process.env.ENABLE_MONGO === "true",
  /** Use "*" to allow tunnel / LAN shares (reflects request Origin). */
  clientOrigin: clientOriginEnv === "*" ? true : clientOriginEnv,
  /** Decoded clip size. A 20s browser recording is often a few hundred KB. */
  maxAudioBytes: 1024 * 1024,
  /** Socket message cap. Must fit that clip as base64, which is about 4/3 larger. */
  maxPayloadBytes: 2 * 1024 * 1024,
  initialPromptSeconds: 35,
  audioStepSeconds: 20,
  textStepSeconds: 20,
  audioRecordMaxMs: 20000,
  inactiveRoomMs: 15 * 60 * 1000,
  /** Unlocks GET /status. Empty means the page stays hidden. */
  statusToken: process.env.STATUS_TOKEN ?? "",
} as const;
