import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "framer-motion";
import { ChevronRight, Mic, Play, SmilePlus, Type, Volume2 } from "lucide-react";
import {
  reactionEmojis,
  type ChainStep,
  type ReactionEmoji,
  type RoomState,
  type ShowcasePayload,
  type ShowcaseReaction,
} from "../lib/types";

interface ShowcaseViewProps {
  room: RoomState;
  selfId: string | null;
  showcase: ShowcasePayload | null;
  reactions: ShowcaseReaction[];
  error: string | null;
  onNext: () => Promise<boolean>;
  onReact: (bookIndex: number, stepIndex: number, emoji: ReactionEmoji) => Promise<boolean>;
}

function playStepAudio(
  step: ChainStep,
): Promise<{ el: HTMLAudioElement; url: string }> {
  return new Promise((resolve, reject) => {
    try {
      const binary = atob(step.content);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
      const blob = new Blob([bytes], { type: step.mimeType || "audio/webm" });
      const url = URL.createObjectURL(blob);
      const el = new Audio(url);
      el.onended = () => undefined;
      resolve({ el, url });
    } catch (err) {
      reject(err);
    }
  });
}

function EmojiBar({
  anchor,
  row,
  mine,
  onPick,
  onClose,
}: {
  anchor: HTMLButtonElement;
  row: HTMLElement;
  mine: ReactionEmoji | null;
  onPick: (emoji: ReactionEmoji) => void;
  onClose: () => void;
}) {
  const barRef = useRef<HTMLDivElement | null>(null);
  const rect = anchor.getBoundingClientRect();
  const width = reactionEmojis.length * 44 + 16;
  const left = Math.min(Math.max(8, rect.left), window.innerWidth - width - 8);
  const top = Math.max(8, rect.top - 58);

  useEffect(() => {
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (barRef.current?.contains(target) || row.contains(target)) return;
      onClose();
    };
    window.addEventListener("pointerdown", onPointerDown);
    return () => window.removeEventListener("pointerdown", onPointerDown);
  }, [onClose, row]);

  return createPortal(
    <div
      ref={barRef}
      style={{ top, left }}
      className="fixed z-50 flex items-center gap-0.5 rounded-full border border-white/10 bg-panel px-1.5 py-1 shadow-lg"
    >
      {reactionEmojis.map((emoji) => (
        <button
          key={emoji}
          type="button"
          aria-label={`React with ${emoji}`}
          aria-pressed={mine === emoji}
          onClick={() => onPick(emoji)}
          className={`flex h-11 w-11 items-center justify-center rounded-full text-2xl ${
            mine === emoji ? "bg-white/15" : ""
          }`}
        >
          {emoji}
        </button>
      ))}
    </div>,
    document.body,
  );
}

function ChatBubble({
  step,
  isLatest,
  reactions,
  selfId,
  pickerOpen,
  onTogglePicker,
  onClosePicker,
  onReact,
  onReplay,
}: {
  step: ChainStep;
  isLatest: boolean;
  reactions: ShowcaseReaction[];
  selfId: string | null;
  pickerOpen: boolean;
  onTogglePicker: () => void;
  onClosePicker: () => void;
  onReact: (emoji: ReactionEmoji) => void;
  onReplay: (step: ChainStep) => void;
}) {
  const isText = step.type === "TEXT";
  const rowRef = useRef<HTMLDivElement | null>(null);
  const reactButtonRef = useRef<HTMLButtonElement | null>(null);
  const mine = reactions.find((reaction) => reaction.playerId === selfId)?.emoji ?? null;
  const grouped = reactionEmojis.flatMap((emoji) => {
    const people = reactions.filter((reaction) => reaction.emoji === emoji);
    if (people.length === 0) return [];
    return [{ emoji, people }];
  });

  return (
    <motion.div
      initial={{ opacity: 0, y: 16, scale: 0.98 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      transition={{ duration: 0.35 }}
      className={`flex gap-3 ${isLatest ? "" : "opacity-90"}`}
      ref={rowRef}
    >
      <img
        src={step.authorAvatar}
        alt=""
        className="mt-1 h-10 w-10 shrink-0 rounded-full bg-studio"
      />
      <div className="min-w-0 flex-1">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <span className="text-sm font-semibold">{step.authorName}</span>
          <span className="inline-flex items-center gap-1 text-xs font-semibold text-muted">
            {isText ? <Type size={12} aria-hidden /> : <Mic size={12} aria-hidden />}
            {step.isPlaceholder ? "Skipped this turn" : isText ? "Wrote" : "Made a sound"}
          </span>
          <button
            ref={reactButtonRef}
            type="button"
            aria-label="Add a reaction"
            aria-expanded={pickerOpen}
            onClick={onTogglePicker}
            className={`ml-auto inline-flex h-8 w-8 items-center justify-center rounded-full ${
              pickerOpen ? "bg-studio text-ink" : "text-muted"
            }`}
          >
            <SmilePlus size={16} aria-hidden />
          </button>
        </div>

        <div onClick={onTogglePicker} className="cursor-pointer text-left">
          {isText ? (
            <div
              className={`rounded-2xl rounded-tl-md px-4 py-3 text-lg leading-snug font-semibold ${
                isLatest
                  ? "bg-wave/15 text-wave ring-1 ring-wave/30"
                  : "bg-studio/80 text-ink"
              }`}
            >
              {step.content || "—"}
            </div>
          ) : (
            <div
              className={`flex flex-wrap items-center gap-3 rounded-2xl rounded-tl-md px-4 py-3 ${
                isLatest
                  ? "bg-rec/15 ring-1 ring-rec/30"
                  : "bg-studio/80"
              }`}
            >
              {step.content ? (
                <button
                  type="button"
                  onClick={(event) => {
                    event.stopPropagation();
                    onReplay(step);
                  }}
                  className="inline-flex min-h-11 items-center gap-2 rounded-full bg-rec px-4 py-2 text-base font-extrabold text-white"
                >
                  <Play size={16} fill="currentColor" aria-hidden />
                  Play sound
                </button>
              ) : (
                <span className="text-base text-muted">No sound was recorded</span>
              )}
              {isLatest && step.content ? (
                <span className="text-sm font-semibold text-muted">Playing now</span>
              ) : null}
              {step.soundRule ? (
                <span className="text-sm font-bold text-amber">Rule: {step.soundRule}</span>
              ) : null}
            </div>
          )}
        </div>

        {grouped.length > 0 ? (
          <div className="-mt-2 ml-3 flex flex-wrap gap-1.5">
            {grouped.map(({ emoji, people }) => (
              <button
                key={emoji}
                type="button"
                aria-pressed={mine === emoji}
                aria-label={`${emoji} from ${people.map((person) => person.username).join(", ")}`}
                onClick={() => onReact(emoji)}
                className={`inline-flex min-h-8 items-center gap-1 rounded-full px-2 py-0.5 text-sm font-bold ${
                  mine === emoji ? "bg-wave/25 ring-1 ring-wave" : "bg-studio"
                }`}
              >
                <span className="text-base leading-none">{emoji}</span>
                <span>{people.length}</span>
              </button>
            ))}
          </div>
        ) : null}

        {pickerOpen && reactButtonRef.current && rowRef.current ? (
          <EmojiBar
            anchor={reactButtonRef.current}
            row={rowRef.current}
            mine={mine}
            onPick={onReact}
            onClose={onClosePicker}
          />
        ) : null}
      </div>
    </motion.div>
  );
}

export function ShowcaseView({
  room,
  selfId,
  showcase,
  reactions,
  error,
  onNext,
  onReact,
}: ShowcaseViewProps) {
  const isHost = selfId === room.hostId;
  const book = showcase?.book ?? null;
  const stepIndex = showcase?.stepIndex ?? 0;
  const bookIndex = showcase?.bookIndex ?? 0;
  const revealed = book?.steps.slice(0, stepIndex + 1) ?? [];
  const latest = revealed[revealed.length - 1] ?? null;

  const [openStep, setOpenStep] = useState<number | null>(null);
  const [needsGesture, setNeedsGesture] = useState(false);
  const [pendingAudio, setPendingAudio] = useState<ChainStep | null>(null);
  const feedRef = useRef<HTMLDivElement | null>(null);
  const audioElRef = useRef<HTMLAudioElement | null>(null);
  const objectUrlRef = useRef<string | null>(null);

  const stopAudio = () => {
    audioElRef.current?.pause();
    audioElRef.current = null;
    if (objectUrlRef.current) {
      URL.revokeObjectURL(objectUrlRef.current);
      objectUrlRef.current = null;
    }
  };

  const startAudio = async (step: ChainStep) => {
    stopAudio();
    if (!step.content) return;
    try {
      const { el, url } = await playStepAudio(step);
      objectUrlRef.current = url;
      audioElRef.current = el;
      await el.play();
      setNeedsGesture(false);
      setPendingAudio(null);
    } catch {
      setNeedsGesture(true);
      setPendingAudio(step);
    }
  };

  useEffect(() => {
    setOpenStep(null);
  }, [bookIndex, stepIndex]);

  useEffect(() => {
    feedRef.current?.scrollTo({
      top: feedRef.current.scrollHeight,
      behavior: "smooth",
    });
  }, [showcase?.bookIndex, stepIndex, revealed.length]);

  useEffect(() => {
    if (!latest || latest.type !== "AUDIO" || !latest.content) {
      stopAudio();
      setNeedsGesture(false);
      setPendingAudio(null);
      return;
    }

    void startAudio(latest);

    return () => {
      stopAudio();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showcase?.bookIndex, stepIndex, latest?.authorId, latest?.type, latest?.content]);

  const replay = (step: ChainStep) => {
    void startAudio(step);
  };

  const playWithGesture = async () => {
    if (pendingAudio) await startAudio(pendingAudio);
  };

  const isLastStepOfBook =
    book != null && stepIndex >= book.steps.length - 1;
  const isLastBook =
    (showcase?.bookIndex ?? 0) >= (showcase?.totalBooks ?? 1) - 1;

  const nextLabel =
    isLastStepOfBook && isLastBook
      ? "Finish"
      : isLastStepOfBook
        ? "Next story"
        : "Show the next part";

  return (
    <div className="mx-auto flex min-h-screen max-w-2xl flex-col px-4 py-8 sm:px-6">
      <header className="shrink-0">
        <p className="text-sm font-bold text-wave">The big reveal</p>
        <h1 className="mt-2 font-display text-3xl font-extrabold sm:text-4xl">
          {book ? `${book.creatorName}'s story` : "Let's see what happened"}
        </h1>
        <p className="mt-2 text-base text-muted">
          Story {(showcase?.bookIndex ?? 0) + 1} of{" "}
          {showcase?.totalBooks ?? room.books.length}
          {book ? ` · part ${revealed.length} of ${book.steps.length}` : ""}
        </p>
      </header>

      <div
        ref={feedRef}
        className="mt-6 flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto rounded-3xl border border-white/10 bg-panel/50 p-4 sm:p-5"
      >
        {revealed.length === 0 ? (
          <p className="py-12 text-center text-lg text-muted">Waiting for the host…</p>
        ) : (
          <AnimatePresence initial={false}>
            {revealed.map((step, i) => (
              <ChatBubble
                key={`${showcase?.bookIndex}-${step.stepIndex}-${step.authorId}`}
                step={step}
                isLatest={i === revealed.length - 1}
                reactions={reactions.filter(
                  (reaction) =>
                    reaction.bookIndex === bookIndex && reaction.stepIndex === step.stepIndex,
                )}
                selfId={selfId}
                pickerOpen={openStep === step.stepIndex}
                onTogglePicker={() =>
                  setOpenStep((current) => (current === step.stepIndex ? null : step.stepIndex))
                }
                onClosePicker={() => setOpenStep(null)}
                onReact={(emoji) => {
                  setOpenStep(null);
                  void onReact(bookIndex, step.stepIndex, emoji);
                }}
                onReplay={replay}
              />
            ))}
          </AnimatePresence>
        )}
      </div>

      {needsGesture ? (
        <button
          type="button"
          onClick={() => void playWithGesture()}
          className="mt-4 inline-flex min-h-12 items-center justify-center gap-2 rounded-2xl bg-wave px-4 py-3 text-base font-extrabold text-studio"
        >
          <Volume2 size={18} aria-hidden />
          Tap to hear it
        </button>
      ) : null}

      {isHost ? (
        <button
          type="button"
          onClick={() => void onNext()}
          className="mt-4 inline-flex min-h-12 items-center justify-center gap-2 rounded-2xl bg-rec px-6 py-3 text-base font-extrabold text-white"
        >
          {nextLabel} <ChevronRight size={18} aria-hidden />
        </button>
      ) : (
        <p className="mt-4 text-center text-base text-muted" role="status">
          Tap any message to react. The host will show the next part.
        </p>
      )}
      {error ? (
        <p role="alert" className="mt-3 text-center text-sm font-semibold text-ink">
          {error}
        </p>
      ) : null}
    </div>
  );
}
