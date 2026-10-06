import { useEffect, useState } from "react";
import { useGameSocket } from "./hooks/useGameSocket";
import { AudioTurnView } from "./views/AudioTurnView";
import { GameOverView } from "./views/GameOverView";
import { GuessTurnView } from "./views/GuessTurnView";
import { HomeView } from "./views/HomeView";
import { LobbyView } from "./views/LobbyView";
import { PromptInputView } from "./views/PromptInputView";
import { ShowcaseView } from "./views/ShowcaseView";
import { SupportView } from "./views/SupportView";

function useHashPath(): string {
  const [hash, setHash] = useState(() => window.location.hash);

  useEffect(() => {
    const onHashChange = () => setHash(window.location.hash);
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  return hash;
}

export default function App() {
  const hash = useHashPath();
  const game = useGameSocket();
  const { room, selfId, turn, showcase, gameOverBooks } = game;

  if (hash === "#/support") {
    return <SupportView />;
  }

  if (gameOverBooks || room?.state === "GAME_OVER") {
    return <GameOverView books={gameOverBooks} onHome={game.resetToHome} />;
  }

  if (!room) {
    return (
      <HomeView
        connected={game.connected}
        error={game.error}
        onCreate={game.createRoom}
        onJoin={game.joinRoom}
      />
    );
  }

  if (room.state === "LOBBY") {
    return (
      <LobbyView
        room={room}
        selfId={selfId}
        error={game.error}
        onStart={game.startGame}
      />
    );
  }

  if (room.state === "SHOWCASE") {
    return (
      <ShowcaseView
        room={room}
        selfId={selfId}
        showcase={showcase}
        reactions={game.reactions}
        error={game.error}
        onNext={game.showcaseNext}
        onReact={game.reactToShowcase}
      />
    );
  }

  if (!turn) {
    return <Waiting message="Getting the next round ready…" />;
  }

  if (room.state === "INITIAL_PROMPT") {
    return (
      <PromptInputView
        key={`${turn.bookId}-${turn.stepIndex}`}
        room={room}
        selfId={selfId}
        turn={turn}
        error={game.error}
        onSubmit={async (text) =>
          game.submitStep({
            bookId: turn.bookId,
            type: "TEXT",
            content: text,
          })
        }
      />
    );
  }

  if (room.state === "AUDIO_STEP") {
    return (
      <AudioTurnView
        key={`${turn.bookId}-${turn.stepIndex}`}
        room={room}
        selfId={selfId}
        turn={turn}
        error={game.error}
        onSubmit={async (audioData, mimeType) =>
          game.submitStep({
            bookId: turn.bookId,
            type: "AUDIO",
            content: audioData,
            mimeType,
          })
        }
      />
    );
  }

  if (room.state === "TEXT_STEP") {
    return (
      <GuessTurnView
        key={`${turn.bookId}-${turn.stepIndex}`}
        room={room}
        selfId={selfId}
        turn={turn}
        error={game.error}
        onSubmit={async (text) =>
          game.submitStep({
            bookId: turn.bookId,
            type: "TEXT",
            content: text,
          })
        }
      />
    );
  }

  return <Waiting message="Loading the game…" />;
}

function Waiting({ message }: { message: string }) {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center gap-3 px-6 text-center">
      <p className="font-display text-3xl font-extrabold">Hang on</p>
      <p className="text-lg text-muted" role="status">
        {message}
      </p>
    </div>
  );
}
